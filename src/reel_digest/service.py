"""Chat-platform-neutral service: hint windows, dedupe, commands, and reply text.

An adapter (bot.py for Telegram) checks the allowlist, turns platform events into calls on
`Service`, and gives it a thread-safe `send(chat_id, text)` and, for questions with buttons,
`send_buttons(chat_id, text, [(label, data), ...])`. A tapped button comes back as
`on_choice(chat_id, data)`. Nothing here imports Telegram.
"""

from __future__ import annotations

import asyncio
import json
import logging
import re
import time
from collections.abc import Callable
from dataclasses import dataclass, field
from pathlib import Path

from . import ideas
from .ask import Asker
from .config import Config
from .file import AgentFailed, FilingResult, UsageLimited, _today, file_job, move_note
from .idea_agent import NEW, IdeaQuestion, IdeaResult, save_idea
from .ideas import Part
from .ingest import DownloadFailed, IngestError, cleanup_job, ingest
from .jobs import DONE, WAITING, AwaitingChoice, JobStore, Op, Paused, ReelJob, Worker
from .links import LinkError, ReelLink, find_reel_links, resolve_link, strip_links
from .media import MediaError
from .repo import ContextRepo, RepoError
from .transcribe import TranscriptionError

log = logging.getLogger(__name__)

HELP = """I keep your notes: reels you send me, and your own project ideas.

Reels: send an Instagram, YouTube or TikTok link, or a video. I file it into your notes.
Ideas: /idea <your idea>, or /idea alone to talk it through in several messages or voice notes.
Questions: any other message is a question about your reels and ideas.

/recent [n] - last filed reels
/categories - categories with counts
/summary <category> - a category's action list
/ideas [name] - your ideas, or one idea in detail
/undo - undo the last change I made
/status - queue, usage, notes sync
/help reels, /help ideas, /help notes - more detail"""

HELP_TOPICS = {
    "reels": """Reels

Send an Instagram, YouTube or TikTok link, or a video file. Photo posts and carousels work
too: I read every slide. I transcribe videos, check the claims and file
a note with action items for your projects.

Anything you send in the next minute is a hint for that reel, e.g. "book rec" or "for the
homelab". Sending another reel starts a new minute for the new one. Several links in one
message are filed one by one; text in that message is a hint for the last one.

If a reel fits one of your ideas, I link them both ways and say so in my reply.""",
    "ideas": """Ideas

/idea a recipe app that builds a shopping list from reels
  saves it to the idea it's about, or starts a new one
/idea recipe-app: add pantry tracking
  goes straight to that idea
/idea
  idea mode: everything you send for the next {idea_window} (text or voice notes) is
  added to one idea, then saved together
/idea recipe-app:
  idea mode for that idea

A voice note outside idea mode gets two buttons: Save as idea, or Ask.
If I can't tell which idea you mean, I ask with buttons.

/ideas - all ideas with status and pitch
/ideas recipe-app - pitch, open questions, related reels, latest messages
/idea status recipe-app building - raw, exploring, building, shelved or done

Each idea is a page in ideas/ in your notes. Your messages are kept word for word, and the
reels that help an idea are linked on its page.""",
    "notes": """Your notes

Ask anything in plain words: "what was that reel about a scanner for skills?", "what should
I do first for security?", "what have I got for my recipe app?"

/recent [n] - last filed reels (default 5)
/categories - categories with note counts
/summary <category> - that category's ranked action list
/move <shortcode> <category> - move a reel to another category
/undo - undo my last filing, move or idea change
/status - queue, usage limits, notes sync, last error
/whoami - your numeric user ID""",
}

# Telegram's / menu: (command, description).
COMMANDS = [
    ("idea", "Save a project idea, or /idea alone to talk it through"),
    ("ideas", "Your ideas, or one idea in detail"),
    ("recent", "Last filed reels"),
    ("categories", "Categories with note counts"),
    ("summary", "A category's action list"),
    ("move", "Move a reel to another category"),
    ("undo", "Undo the last change"),
    ("status", "Queue, usage and notes sync"),
    ("help", "What I can do"),
]

IDEA_STATUS_USAGE = f"Usage: /idea status <idea> <{'|'.join(ideas.STATUSES)}>"
TARGET_RE = re.compile(r"^([^:\n]{1,60}):(.*)$", re.S)


@dataclass
class Window:
    """The most recent reel in a chat, collecting hints until the next reel or the timer."""

    item: ReelLink | Path
    hints: list[str] = field(default_factory=list)
    handle: asyncio.TimerHandle | None = None


@dataclass
class IdeaWindow:
    """Idea mode: messages collected for one idea until the user goes quiet."""

    target: str | None
    parts: list[dict] = field(default_factory=list)  # {"text": ...} or {"voice": path}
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
    if result.ideas:
        lines.append(f"Fits your ideas: {', '.join(result.ideas)}")
    return "\n".join(line for line in lines if line)


def format_idea_reply(result: IdeaResult) -> str:
    if result.unsorted_reason:
        return (
            f"Couldn't add that to an idea ({result.unsorted_reason}). Your words are saved in "
            f"{result.path}; send it again with /idea to retry."
        )
    head = f"New idea: {result.slug}" if result.new_idea else f"Added to {result.slug}"
    lines = [f"{head}: {result.summary}" if result.summary else head]
    if result.related:
        lines.append(f"Related reels: {result.related} (/ideas {result.slug})")
    return "\n".join(lines)


def transcribe_voice(path: Path, config: Config) -> str:
    """Speech-to-text for a voice note, with the same provider and daily budget as reels."""
    from . import media
    from .transcribe import make_transcriber

    info = media.probe(path)
    audio = media.extract_audio(path, path.with_suffix(".mp3"))
    transcriber = make_transcriber(config)
    try:
        transcript = transcriber.transcribe(audio, info.duration_s)
    finally:
        audio.unlink(missing_ok=True)
        tracker = getattr(transcriber, "tracker", None)
        if tracker is not None:
            tracker.close()
    text = " ".join(s.text.strip() for s in transcript.segments).strip()
    if not text:
        raise TranscriptionError("no speech detected")
    return text


class Service:
    def __init__(
        self,
        config: Config,
        send: Callable[[int, str], None],
        *,
        send_buttons: Callable[[int, str, list[tuple[str, str]]], None] | None = None,
        file_fn=file_job,
        ingest_fn=ingest,
        move_fn=move_note,
        idea_fn=save_idea,
        transcribe_fn=transcribe_voice,
        resolve_fn=resolve_link,
        asker: Asker | None = None,
    ):
        self.config = config
        self.send = send
        # Without buttons (another adapter), the question goes out as plain text.
        self.send_buttons = send_buttons or (lambda chat, text, buttons: send(chat, text))
        self.idea_fn = idea_fn
        self.transcribe_fn = transcribe_fn
        self.resolve_fn = resolve_fn
        self.file_fn = file_fn
        self.ingest_fn = ingest_fn
        self.move_fn = move_fn
        self.asker = asker or Asker(config)
        self.repo = ContextRepo.from_config(config)
        self.store = JobStore(config.state_dir / "state.db", tz=config.tz)
        self.worker = Worker(self.store, self.process_reel, send, config.daily_reel_cap)
        self.windows: dict[int, Window] = {}
        self.idea_windows: dict[int, IdeaWindow] = {}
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
            self.close_idea_window(chat_id)  # a reel ends idea mode
            # Several links in one message: all but the last are filed without a hint,
            # and any text in the message is the last link's hint.
            for link in links:
                self._open(chat_id, link)
            rest = strip_links(text)
            if rest:
                self.windows[chat_id].hints.append(rest)
            self._maybe_close_now(chat_id)
        elif chat_id in self.idea_windows:
            self._add_to_idea_window(chat_id, {"text": text.strip()})
        elif chat_id in self.windows:
            self.windows[chat_id].hints.append(text.strip())
        else:
            self.ask(chat_id, text)

    def on_video(self, chat_id: int, path: Path, caption: str = "") -> None:
        self.close_idea_window(chat_id)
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
        if not hint and (known := self.repo.filed_path(link.shortcode)):
            self.send(chat_id, f"Already filed: {known}")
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
        if job.kind == "idea":
            return self.process_idea(job)
        started = time.monotonic()
        src = Path(job.source)
        source = job.source
        if job.kind == "link" and (links := find_reel_links(source)) and links[0].short:
            # A share link is new every time: find the real one before downloading it again.
            try:
                link = self.resolve_fn(links[0])
            except LinkError as exc:
                return str(exc), None
            source = link.url
            if not job.hint and (known := self.repo.filed_path(link.shortcode)):
                return f"Already filed: {known}", known
        keep_source = False
        try:
            try:
                ingested = self.ingest_fn(source, self.config, hint=job.hint)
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

    # ---------------------------------------------------------------- ideas
    def cmd_idea(self, chat_id: int, rest: str) -> str:
        """/idea with the rest of the message, newlines kept."""
        rest = rest.strip()
        words = rest.split()
        if words and words[0].lower() == "status":
            return self.cmd_idea_status(chat_id, words[1:])
        target, text = self._split_target(rest)
        if chat_id in self.idea_windows:
            window = self.idea_windows[chat_id]
            window.target = window.target or target
            if text:
                self._add_to_idea_window(chat_id, {"text": text})
                return "Added."
            self._touch_idea_window(chat_id)
            return "Still listening."
        if not text:
            return self._open_idea_window(chat_id, target)
        self._enqueue_idea(chat_id, [{"text": text}], target)
        return "Saving your idea."

    def _split_target(self, rest: str) -> tuple[str | None, str]:
        """`recipe-app: text` names an existing idea; anything else is all text."""
        m = TARGET_RE.match(rest)
        if m:
            found = ideas.find_ideas(self.repo, m.group(1).strip())
            if len(found) == 1:
                return found[0].slug, m.group(2).strip()
        return None, rest

    def _enqueue_idea(self, chat_id: int, parts: list[dict], target: str | None) -> None:
        source = json.dumps({"parts": parts, "target": target})
        self.store.add("idea", chat_id, source, None, "")
        self.worker.wake()

    def _open_idea_window(self, chat_id: int, target: str | None) -> str:
        self.close_window(chat_id)  # a reel's hint window ends; its reel is queued
        self.idea_windows[chat_id] = IdeaWindow(target)
        self._touch_idea_window(chat_id)
        about = f" for {target}" if target else ""
        return (
            f"Idea mode{about}: send text or voice notes. I'll save them together once you've "
            f"been quiet for {_duration(self.config.idea_window_s)}."
        )

    def _touch_idea_window(self, chat_id: int) -> None:
        window = self.idea_windows[chat_id]
        if window.handle:
            window.handle.cancel()
        loop = asyncio.get_running_loop()
        window.handle = loop.call_later(self.config.idea_window_s, self.close_idea_window, chat_id)

    def _add_to_idea_window(self, chat_id: int, part: dict) -> None:
        self.idea_windows[chat_id].parts.append(part)
        self._touch_idea_window(chat_id)

    def close_idea_window(self, chat_id: int) -> None:
        window = self.idea_windows.pop(chat_id, None)
        if window is None:
            return
        if window.handle:
            window.handle.cancel()
        if not window.parts:
            self.send(chat_id, "Idea mode ended; nothing to save.")
            return
        n = len(window.parts)
        self._enqueue_idea(chat_id, window.parts, window.target)
        self.send(chat_id, f"Saving your idea ({n} message{'s' if n > 1 else ''}).")

    def on_voice(self, chat_id: int, path: Path) -> None:
        if chat_id in self.idea_windows:
            self._add_to_idea_window(chat_id, {"voice": str(path)})
            return
        job_id = self.store.add("voice", chat_id, json.dumps({"voice": str(path)}), None, "")
        self.store.mark(job_id, WAITING)
        self.send_buttons(
            chat_id,
            "Voice note: save it as an idea, or is it a question?",
            [("Save as idea", f"v:{job_id}:idea"), ("Ask", f"v:{job_id}:ask")],
        )

    def on_choice(self, chat_id: int, data: str) -> str:
        """A tapped button. Returns the text that replaces the question."""
        kind, _, rest = data.partition(":")
        raw_id, _, choice = rest.partition(":")
        job = self.store.get(int(raw_id)) if raw_id.isdigit() else None
        if job is None or job.chat_id != chat_id or job.status != WAITING:
            return "That choice has already been made or has expired."
        if kind == "v" and job.kind == "voice":
            voice = json.loads(job.source)["voice"]
            if choice == "idea":
                source = json.dumps({"parts": [{"voice": voice}], "target": None})
                self.store.requeue_as(job.id, "idea", source)
                self.worker.wake()
                return "Voice note: saving it as an idea."
            if choice == "ask":
                self.store.mark(job.id, DONE)
                self._ask_voice(chat_id, Path(voice))
                return "Voice note: answering it as a question."
        if kind == "i" and job.kind == "idea":
            source = json.loads(job.source)
            source["target"] = choice
            self.store.requeue_as(job.id, "idea", json.dumps(source))
            self.worker.wake()
            return "Saving it as a new idea." if choice == NEW else f"Adding it to {choice}."
        return "I didn't understand that choice."

    def _ask_voice(self, chat_id: int, path: Path) -> None:
        def run() -> str:
            try:
                question = self.transcribe_fn(path, self.config)
            except (TranscriptionError, MediaError) as exc:
                return f"Couldn't transcribe that voice note: {self.config.redact(str(exc))}"
            finally:
                path.unlink(missing_ok=True)
            try:
                answer = self.asker.answer(chat_id, question)
            except UsageLimited as exc:
                raise Paused(pause_until(exc), "Claude usage limit reached.") from exc
            except TimeoutError:
                answer = "That question took too long to answer. Try a narrower one."
            return f'Heard: "{question}"\n\n{answer}'

        self.worker.submit(Op(chat_id, "answering your voice note", run))

    def _transcribe_parts(self, job: ReelJob, raw: list[dict]) -> tuple[list[dict], list[str]]:
        """Turn voice parts into text once, and remember the text so a retry needn't redo it."""
        out, failures, changed = [], [], False
        for part in raw:
            if "voice" not in part:
                out.append(part)
                continue
            changed = True
            path = Path(part["voice"])
            try:
                out.append({"voice_text": self.transcribe_fn(path, self.config)})
            except (TranscriptionError, MediaError, OSError) as exc:
                failures.append(self.config.redact(str(exc)))
            finally:
                path.unlink(missing_ok=True)
        if changed:
            source = json.loads(job.source)
            source["parts"] = out
            self.store.set_source(job.id, json.dumps(source))
        return out, failures

    def process_idea(self, job: ReelJob) -> tuple[str, str | None]:
        """Runs in the worker thread: transcribe voice notes, then run the idea agent."""
        source = json.loads(job.source)
        raw, failures = self._transcribe_parts(job, source.get("parts") or [])
        parts = [
            Part("voice", p["voice_text"]) if "voice_text" in p else Part("text", p["text"])
            for p in raw
            if (p.get("voice_text") or p.get("text") or "").strip()
        ]
        if not parts:
            reason = failures[0] if failures else "it was empty"
            return f"Couldn't save that idea: {reason}.", None
        try:
            result = self.idea_fn(parts, source.get("target"), self.config)
        except UsageLimited as exc:
            raise Paused(pause_until(exc), "Claude usage limit reached.") from exc
        except IdeaQuestion as q:
            buttons = [(slug, f"i:{job.id}:{slug}") for slug in q.candidates]
            buttons.append(("New idea", f"i:{job.id}:{NEW}"))
            self.send_buttons(job.chat_id, q.question, buttons)
            raise AwaitingChoice() from q
        reply = format_idea_reply(result)
        if failures:
            reply += f"\n(A voice note couldn't be transcribed: {failures[0]})"
        return reply, result.path

    def cmd_ideas(self, args: list[str]) -> str:
        if args:
            found = ideas.find_ideas(self.repo, " ".join(args))
            if len(found) == 1:
                return ideas.describe(found[0])
            if found:
                return "Which one? " + ", ".join(i.slug for i in found)
            return f"No idea matches {' '.join(args)!r}. /ideas lists them."
        rows = ideas.list_ideas(self.repo)
        if not rows:
            return "No ideas yet. Send /idea <your idea> to start one."
        return "\n".join(
            f"- {i.slug} [{i.status}] {i.pitch[:120] or '(no pitch yet)'}" for i in rows
        )

    def cmd_idea_status(self, chat_id: int, args: list[str]) -> str:
        if len(args) != 2:
            return IDEA_STATUS_USAGE
        name, status = args[0], args[1].lower()
        if status not in ideas.STATUSES:
            return IDEA_STATUS_USAGE
        found = ideas.find_ideas(self.repo, name)
        if len(found) != 1:
            names = ", ".join(i.slug for i in found)
            return f"Which one? {names}" if found else f"No idea matches {name!r}."
        slug = found[0].slug

        def run() -> str:
            try:
                ideas.set_status(self.repo, slug, status, _today(self.config))
            except RepoError as exc:
                return str(exc)
            return f"{slug} is now {status}."

        self.worker.submit(Op(chat_id, "the status change", run))
        return f"Setting {slug} to {status}."

    def cmd_help(self, args: list[str]) -> str:
        topic = args[0].lower().lstrip("/") if args else ""
        aliases = {"reel": "reels", "idea": "ideas", "note": "notes", "questions": "notes"}
        text = HELP_TOPICS.get(aliases.get(topic, topic))
        if text is None:
            return HELP
        return text.format(idea_window=_duration(self.config.idea_window_s))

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


def _duration(seconds: int) -> str:
    if seconds % 60 == 0:
        minutes = seconds // 60
        return f"{minutes} minute{'s' if minutes > 1 else ''}"
    return f"{seconds} s"
