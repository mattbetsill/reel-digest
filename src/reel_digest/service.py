"""Chat-platform-neutral service: hint windows, dedupe, commands, and reply text.

An adapter (bot.py for Telegram) checks the allowlist, turns platform events into calls on
`Service`, and gives it a thread-safe `send(chat_id, text)`. Nothing here imports Telegram.
"""

from __future__ import annotations

import asyncio
import logging
import time
from collections.abc import Callable
from dataclasses import dataclass, field
from pathlib import Path

from .ask import Asker
from .config import Config
from .file import AgentFailed, FilingResult, UsageLimited, file_job, move_note
from .ingest import DownloadFailed, IngestError, cleanup_job, ingest
from .jobs import JobStore, Op, Paused, ReelJob, Worker
from .links import ReelLink, find_reel_links, strip_links
from .media import MediaError
from .repo import ContextRepo, RepoError

log = logging.getLogger(__name__)

HELP = """Send me an Instagram reel link (or a video file) and I'll file it into your notes.
Anything you send in the next minute is a hint for that reel, e.g. "book rec" or
"for the homelab". Sending another reel starts a new minute for the new one.
Any other message is a question about what you've saved.

/recent [n] - last filed reels
/categories - categories with counts
/summary <category> - that category's action list
/move <shortcode> <category> - recategorise a note
/undo - revert the last filing or move
/status - queue, usage, last error
/whoami - your numeric user ID"""


@dataclass
class Window:
    """The most recent reel in a chat, collecting hints until the next reel or the timer."""

    item: ReelLink | Path
    hints: list[str] = field(default_factory=list)
    handle: asyncio.TimerHandle | None = None


def pause_until(exc: UsageLimited) -> float:
    return float(exc.resets_at) if exc.resets_at else time.time() + 3600


def format_reply(result: FilingResult, config: Config) -> str:
    if result.duplicate:
        return f"Already filed: {result.note_path}"
    if result.inbox_reason:
        return (
            f"Couldn't analyse this one ({result.inbox_reason}). Saved a placeholder at "
            f"{result.note_path}. Send the reel again to retry."
        )
    where = f"{result.category} -> {result.note_path}"
    if result.new_category:
        where += " (new category)"
    elif result.updated_existing:
        where += " (updated)"
    lines = [result.summary.strip(), where]
    lines += [f"- {a}" for a in result.actions[: config.reply_max_actions]]
    return "\n".join(line for line in lines if line)


class Service:
    def __init__(
        self,
        config: Config,
        send: Callable[[int, str], None],
        *,
        file_fn=file_job,
        ingest_fn=ingest,
        move_fn=move_note,
        asker: Asker | None = None,
    ):
        self.config = config
        self.send = send
        self.file_fn = file_fn
        self.ingest_fn = ingest_fn
        self.move_fn = move_fn
        self.asker = asker or Asker(config)
        self.repo = ContextRepo.from_config(config)
        self.store = JobStore(config.state_dir / "state.db", tz=config.tz)
        self.worker = Worker(self.store, self.process_reel, send, config.daily_reel_cap)
        self.windows: dict[int, Window] = {}
        self.incoming_dir = config.jobs_dir / "incoming"

    # ------------------------------------------------------------- lifecycle
    def start(self) -> None:
        self.repo.bootstrap()
        self.repo.check_categories_file()
        self.repo.prepare()  # catch up with the remote and push anything not yet pushed
        self.repo.push()
        resumed = self.store.requeue_interrupted()
        if resumed:
            log.info("re-queued %d interrupted job(s)", resumed)
        self.worker.start()

    def stop(self) -> None:
        self.worker.stop()

    def is_allowed(self, user_id: int | None) -> bool:
        return user_id is not None and user_id in self.config.allowed_user_ids

    # -------------------------------------------------------------- messages
    def on_text(self, chat_id: int, text: str) -> None:
        links = find_reel_links(text)
        if links:
            # Several links in one message: all but the last are filed without a hint,
            # and any text in the message is the last link's hint.
            for link in links:
                self._open(chat_id, link)
            rest = strip_links(text)
            if rest:
                self.windows[chat_id].hints.append(rest)
            self._maybe_close_now(chat_id)
        elif chat_id in self.windows:
            self.windows[chat_id].hints.append(text.strip())
        else:
            self.ask(chat_id, text)

    def on_video(self, chat_id: int, path: Path, caption: str = "") -> None:
        self._open(chat_id, path)
        if caption.strip():
            self.windows[chat_id].hints.append(caption.strip())
        self._maybe_close_now(chat_id)

    def _open(self, chat_id: int, item: ReelLink | Path) -> None:
        """Start a hint window for a new reel. A newer reel closes the previous one's window."""
        current = self.windows.get(chat_id)
        if current is not None and current.item == item:
            return
        self.close_window(chat_id)
        window = Window(item)
        self.windows[chat_id] = window
        if self.config.hint_window_s > 0:
            loop = asyncio.get_running_loop()
            window.handle = loop.call_later(self.config.hint_window_s, self.close_window, chat_id)
            self.send(
                chat_id,
                f"Got it, working on it. Anything you send in the next "
                f"{self.config.hint_window_s} s is a hint for this reel.",
            )
        else:
            self.send(chat_id, "Got it, working on it.")

    def _maybe_close_now(self, chat_id: int) -> None:
        if self.config.hint_window_s <= 0:
            self.close_window(chat_id)

    def close_window(self, chat_id: int) -> None:
        window = self.windows.pop(chat_id, None)
        if window is None:
            return
        if window.handle:
            window.handle.cancel()
        hint = "\n".join(h for h in window.hints if h)
        if isinstance(window.item, ReelLink):
            self.enqueue_link(chat_id, window.item, hint)
        else:
            self.store.add("video", chat_id, str(window.item), None, hint)
        self.worker.wake()

    def enqueue_link(self, chat_id: int, link: ReelLink, hint: str) -> None:
        if not hint:
            note = self.repo.find_note(link.shortcode)
            if note is not None and note.parent != self.repo.path / "inbox":
                self.send(chat_id, f"Already filed: {note.relative_to(self.repo.path).as_posix()}")
                return
        active = self.store.find_active(link.shortcode)
        if active is not None:
            if hint:
                merged = "\n".join(h for h in (active.hint, hint) if h)
                self.store.set_hint(active.id, merged)
                self.send(chat_id, f"{link.shortcode} is already queued; added your hint to it.")
            else:
                self.send(chat_id, f"{link.shortcode} is already queued.")
            return
        self.store.add("link", chat_id, link.url, link.shortcode, hint)

    # ------------------------------------------------------- worker: a reel
    def process_reel(self, job: ReelJob) -> tuple[str, str | None]:
        """Runs in the worker thread. Returns (reply, note path or None)."""
        started = time.monotonic()
        src = Path(job.source)
        keep_source = False
        try:
            try:
                ingested = self.ingest_fn(job.source, self.config, hint=job.hint)
            except DownloadFailed as exc:
                return str(exc), None
            except (IngestError, MediaError) as exc:
                return f"Couldn't process that: {exc}", None
            try:
                result = self.file_fn(ingested, self.config)
            except UsageLimited as exc:
                keep_source = True  # the job is re-queued and needs its video again
                raise Paused(pause_until(exc), "Claude usage limit reached.") from exc
            finally:
                cleanup_job(ingested)
        finally:
            if job.kind == "video" and src.parent == self.incoming_dir and not keep_source:
                src.unlink(missing_ok=True)
        log.info(
            "job id=%s shortcode=%s category=%s transcript=%s duration=%ss took=%.0fs ok",
            job.id,
            ingested.id,
            result.category,
            ingested.meta.get("transcript"),
            ingested.meta.get("duration"),
            time.monotonic() - started,
        )
        return format_reply(result, self.config), result.note_path

    # --------------------------------------------------------------- asking
    def ask(self, chat_id: int, question: str) -> None:
        def run() -> str:
            try:
                return self.asker.answer(chat_id, question)
            except UsageLimited as exc:
                raise Paused(pause_until(exc), "Claude usage limit reached.") from exc
            except TimeoutError:
                return "That question took too long to answer. Try a narrower one."

        self.worker.submit(Op(chat_id, "answering your question", run))

    # ------------------------------------------------------------- commands
    def cmd_recent(self, args: list[str]) -> str:
        n = int(args[0]) if args and args[0].isdigit() else 5
        rows = self.repo.recent(max(1, min(n, 30)))
        if not rows:
            return "Nothing filed yet."
        out = []
        for i, row in enumerate(rows, 1):
            parts = [p.strip() for p in row.split("|")]
            if len(parts) >= 5:
                date, _category, title, _creator, path = parts[:5]
                out.append(f"{i}. {date} {title}\n   {path}")
            else:
                out.append(f"{i}. {row}")
        return "\n".join(out)

    def cmd_categories(self) -> str:
        rows = self.repo.categories()
        return "\n".join(f"- {r}" for r in rows) if rows else "No categories yet."

    def cmd_summary(self, args: list[str]) -> str:
        if not args:
            return "Usage: /summary <category>"
        actions = self.repo.action_list(args[0].strip().lower())
        if actions is None:
            names = [r.split(":")[0] for r in self.repo.categories()]
            return f"No category {args[0]!r}. Categories: {', '.join(names) or 'none yet'}"
        return f"{args[0]} action list:\n{actions}"

    def cmd_move(self, chat_id: int, args: list[str]) -> str:
        if len(args) != 2:
            return "Usage: /move <shortcode> <category>"
        code, category = args[0].strip(), args[1].strip().lower()

        def run() -> str:
            try:
                result = self.move_fn(code, category, self.config)
            except RepoError as exc:
                return str(exc)
            except AgentFailed as exc:
                return f"Couldn't move it: {exc}"
            except UsageLimited as exc:
                raise Paused(pause_until(exc), "Claude usage limit reached.") from exc
            return f"Moved to {result.note_path}"

        pos = self.worker.submit(Op(chat_id, "the move", run))
        return "Moving it." if pos <= 1 else f"Moving it after {pos - 1} other request(s)."

    def cmd_undo(self, chat_id: int) -> str:
        def run() -> str:
            try:
                subject = self.repo.undo_last()
            except RepoError as exc:
                return str(exc)
            return f"Undone: {subject}"

        self.worker.submit(Op(chat_id, "undo", run))
        return "Undoing the last change."

    def cmd_status(self) -> str:
        w = self.worker
        lines = [
            f"Queue: {w.queue_length()}" + (f" (working on {w.busy_with})" if w.busy_with else "")
        ]
        if time.time() < w.paused_until:
            lines.append(f"Paused until {time.strftime('%H:%M', time.localtime(w.paused_until))}")
        lines.append(f"Filed today: {self.store.filed_today()} of {self.config.daily_reel_cap}")
        if self.config.transcribe_provider != "local":
            from .transcribe import make_tracker

            tracker = make_tracker(self.config)
            try:
                used = tracker.audio_seconds_today()
            finally:
                tracker.close()
            lines.append(
                f"Transcription audio, last 24 h: {used:.0f} s of {self.config.max_audio_s_per_day}"
            )
        if self.config.context_git_remote:
            from .repo import SYNC_STATE

            if SYNC_STATE["error"]:
                lines.append(f"Notes sync: FAILING ({SYNC_STATE['error']})")
            elif SYNC_STATE["ok_at"]:
                ok_at = time.strftime("%H:%M", time.localtime(float(SYNC_STATE["ok_at"])))
                lines.append(f"Notes sync: ok, last push {ok_at}")
            else:
                lines.append("Notes sync: no push yet")
        lines.append(f"Last error: {w.last_error or 'none'}")
        return "\n".join(lines)
