"""Job queue: SQLite state for reels and ideas, plus one worker thread that does one thing at a
time.

Reels and ideas are persisted, so a restart picks up where it left off. A job that needs the
user to choose something (which idea a message belongs to) waits until they answer.

Quick operations (questions, /move, /undo) are kept in memory and run before the next job,
still one at a time, because they share the context repo and the Claude usage budget.
"""

from __future__ import annotations

import logging
import sqlite3
import threading
import time
from collections import deque
from collections.abc import Callable
from dataclasses import dataclass
from datetime import datetime, timedelta
from pathlib import Path
from zoneinfo import ZoneInfo

log = logging.getLogger(__name__)

QUEUED, RUNNING, DONE, FAILED = "queued", "running", "done", "failed"
WAITING = "waiting"  # parked until the user answers a question about it
# Jobs that count against DAILY_REEL_CAP. Ideas and voice notes are the user's own words.
REEL_KINDS = ("link", "video")


@dataclass
class ReelJob:
    id: int
    kind: str  # link | video | idea | voice
    chat_id: int
    source: str  # URL, local video path, or JSON for idea and voice jobs
    shortcode: str | None
    hint: str
    status: str
    not_before: float
    note_path: str | None
    error: str | None


class JobStore:
    def __init__(self, db_path: Path, tz: str = "UTC", clock: Callable[[], float] = time.time):
        db_path.parent.mkdir(parents=True, exist_ok=True)
        self._db = sqlite3.connect(db_path, check_same_thread=False)
        self._lock = threading.Lock()
        self._tz = ZoneInfo(tz)
        self._clock = clock
        with self._lock:
            self._db.execute(
                """CREATE TABLE IF NOT EXISTS jobs (
                    id INTEGER PRIMARY KEY AUTOINCREMENT,
                    kind TEXT NOT NULL,
                    chat_id INTEGER NOT NULL,
                    source TEXT NOT NULL,
                    shortcode TEXT,
                    hint TEXT NOT NULL DEFAULT '',
                    status TEXT NOT NULL,
                    not_before REAL NOT NULL DEFAULT 0,
                    note_path TEXT,
                    error TEXT,
                    created_at REAL NOT NULL,
                    finished_at REAL
                )"""
            )
            self._db.commit()

    def _row(self, row) -> ReelJob:
        return ReelJob(*row)

    _COLS = "id, kind, chat_id, source, shortcode, hint, status, not_before, note_path, error"

    def add(self, kind: str, chat_id: int, source: str, shortcode: str | None, hint: str) -> int:
        with self._lock:
            cur = self._db.execute(
                "INSERT INTO jobs (kind, chat_id, source, shortcode, hint, status, created_at)"
                " VALUES (?, ?, ?, ?, ?, ?, ?)",
                (kind, chat_id, source, shortcode, hint, QUEUED, self._clock()),
            )
            self._db.commit()
            return int(cur.lastrowid or 0)

    def get(self, job_id: int) -> ReelJob | None:
        with self._lock:
            row = self._db.execute(
                f"SELECT {self._COLS} FROM jobs WHERE id = ?", (job_id,)
            ).fetchone()
        return self._row(row) if row else None

    def find_active(self, shortcode: str) -> ReelJob | None:
        with self._lock:
            row = self._db.execute(
                f"SELECT {self._COLS} FROM jobs WHERE shortcode = ? AND status IN (?, ?)"
                " ORDER BY id LIMIT 1",
                (shortcode, QUEUED, RUNNING),
            ).fetchone()
        return self._row(row) if row else None

    def requeue_as(self, job_id: int, kind: str, source: str) -> None:
        """Turn a waiting job back into a queued one, possibly of another kind."""
        with self._lock:
            self._db.execute(
                "UPDATE jobs SET kind = ?, source = ?, status = ?, error = NULL WHERE id = ?",
                (kind, source, QUEUED, job_id),
            )
            self._db.commit()

    def set_source(self, job_id: int, source: str) -> None:
        with self._lock:
            self._db.execute("UPDATE jobs SET source = ? WHERE id = ?", (source, job_id))
            self._db.commit()

    def set_hint(self, job_id: int, hint: str) -> None:
        with self._lock:
            self._db.execute("UPDATE jobs SET hint = ? WHERE id = ?", (hint, job_id))
            self._db.commit()

    def next_ready(self) -> ReelJob | None:
        with self._lock:
            row = self._db.execute(
                f"SELECT {self._COLS} FROM jobs WHERE status = ? AND not_before <= ?"
                " ORDER BY id LIMIT 1",
                (QUEUED, self._clock()),
            ).fetchone()
        return self._row(row) if row else None

    def earliest_deferred(self) -> float | None:
        with self._lock:
            row = self._db.execute(
                "SELECT MIN(not_before) FROM jobs WHERE status = ?", (QUEUED,)
            ).fetchone()
        return float(row[0]) if row and row[0] is not None else None

    def mark(
        self,
        job_id: int,
        status: str,
        *,
        note_path: str | None = None,
        error: str | None = None,
        not_before: float | None = None,
    ) -> None:
        finished = self._clock() if status in (DONE, FAILED) else None
        with self._lock:
            self._db.execute(
                "UPDATE jobs SET status = ?, note_path = COALESCE(?, note_path), error = ?,"
                " not_before = COALESCE(?, not_before), finished_at = COALESCE(?, finished_at)"
                " WHERE id = ?",
                (status, note_path, error, not_before, finished, job_id),
            )
            self._db.commit()

    def requeue_interrupted(self) -> int:
        """After a crash or restart, jobs left running go back in the queue."""
        with self._lock:
            cur = self._db.execute("UPDATE jobs SET status = ? WHERE status = ?", (QUEUED, RUNNING))
            self._db.commit()
            return cur.rowcount

    def queued_count(self) -> int:
        with self._lock:
            row = self._db.execute(
                "SELECT COUNT(*) FROM jobs WHERE status IN (?, ?)", (QUEUED, RUNNING)
            ).fetchone()
        return int(row[0])

    def _midnight(self) -> tuple[float, float]:
        now = datetime.fromtimestamp(self._clock(), self._tz)
        start = now.replace(hour=0, minute=0, second=0, microsecond=0)
        return start.timestamp(), (start + timedelta(days=1)).timestamp()

    def filed_today(self) -> int:
        start, _ = self._midnight()
        with self._lock:
            row = self._db.execute(
                "SELECT COUNT(*) FROM jobs WHERE status = ? AND finished_at >= ?"
                f" AND kind IN ({', '.join('?' for _ in REEL_KINDS)})",
                (DONE, start, *REEL_KINDS),
            ).fetchone()
        return int(row[0])

    def next_midnight(self) -> float:
        return self._midnight()[1]


class Paused(Exception):
    """Raised by a task to pause the whole queue (usage limit) until `until`."""

    def __init__(self, until: float, message: str):
        super().__init__(message)
        self.until = until


class AwaitingChoice(Exception):
    """Raised by a task that has asked the user a question; the job waits for the answer."""


@dataclass
class Op:
    chat_id: int
    label: str
    run: Callable[[], str]


class Worker(threading.Thread):
    """Runs queued operations and reels one at a time, in its own thread.

    `process_reel` handles one queued job (a reel or an idea) and returns the reply text and
    the note it wrote; it may raise `Paused`, or `AwaitingChoice` after asking the user something.
    `send` delivers a message to a chat and must be thread-safe.
    """

    def __init__(
        self,
        store: JobStore,
        process_reel: Callable[[ReelJob], tuple[str, str | None]],
        send: Callable[[int, str], None],
        daily_cap: int,
        clock: Callable[[], float] = time.time,
    ):
        super().__init__(name="reel-digest-worker", daemon=True)
        self.store = store
        self.process_reel = process_reel
        self.send = send
        self.daily_cap = daily_cap
        self.clock = clock
        self.ops: deque[Op] = deque()
        self.cond = threading.Condition()
        self.paused_until = 0.0
        self.last_error: str | None = None
        self.busy_with: str | None = None
        self._stop = False
        self._cap_notified_for = 0.0

    # ---------------------------------------------------------------- control
    def submit(self, op: Op) -> int:
        with self.cond:
            self.ops.append(op)
            self.cond.notify()
            return len(self.ops)

    def wake(self) -> None:
        with self.cond:
            self.cond.notify()

    def stop(self) -> None:
        with self.cond:
            self._stop = True
            self.cond.notify()

    def queue_length(self) -> int:
        return len(self.ops) + self.store.queued_count()

    # ------------------------------------------------------------------- loop
    def _next(self) -> Op | ReelJob | None:
        if self.ops:
            return self.ops.popleft()
        if self.clock() < self.paused_until:
            return None
        return self.store.next_ready()

    def _wait_seconds(self) -> float:
        deadlines = [d for d in (self.store.earliest_deferred(), self.paused_until) if d]
        future = [d - self.clock() for d in deadlines if d > self.clock()]
        return max(1.0, min(future)) if future else 60.0

    def run(self) -> None:
        while True:
            with self.cond:
                task = None
                while not self._stop:
                    task = self._next()
                    if task is not None:
                        break
                    self.cond.wait(timeout=self._wait_seconds())
                if self._stop:
                    return
            if isinstance(task, Op):
                self._run_op(task)
            elif task is not None:
                self._run_reel(task)

    def _run_op(self, op: Op) -> None:
        self.busy_with = op.label
        try:
            reply = op.run()
        except Paused as exc:
            self._pause(exc, op.chat_id)
            reply = f"{exc} Try again after {_clock_time(exc.until)}."
        except Exception as exc:  # report, never kill the worker
            log.exception("%s failed", op.label)
            self.last_error = f"{op.label}: {type(exc).__name__}: {exc}"[:300]
            reply = f"Sorry, {op.label} failed: {exc}"
        finally:
            self.busy_with = None
        self.send(op.chat_id, reply)

    def _run_reel(self, job: ReelJob) -> None:
        if job.kind in REEL_KINDS and self.store.filed_today() >= self.daily_cap:
            midnight = self.store.next_midnight()
            self.store.mark(job.id, QUEUED, not_before=midnight)
            if self._cap_notified_for != midnight:
                self._cap_notified_for = midnight
                self.send(
                    job.chat_id,
                    f"Daily limit of {self.daily_cap} reels reached (DAILY_REEL_CAP). "
                    "I'll file the rest after midnight.",
                )
            return
        self.store.mark(job.id, RUNNING)
        self.busy_with = job.shortcode or ("an idea" if job.kind == "idea" else job.source)
        try:
            reply, note_path = self.process_reel(job)
        except Paused as exc:
            self.store.mark(job.id, QUEUED)
            self._pause(exc, job.chat_id)
            return
        except AwaitingChoice:
            self.store.mark(job.id, WAITING)
            return
        except Exception as exc:
            log.exception("job %s failed", job.id)
            what = "saving the idea" if job.kind == "idea" else "filing"
            self.last_error = f"{job.shortcode or job.kind}: {type(exc).__name__}: {exc}"[:300]
            self.store.mark(job.id, FAILED, error=str(exc)[:500])
            self.send(job.chat_id, f"Sorry, {what} failed: {exc}")
            return
        finally:
            self.busy_with = None
        self.store.mark(job.id, DONE if note_path else FAILED, note_path=note_path, error=None)
        if reply:
            self.send(job.chat_id, reply)

    def _pause(self, exc: Paused, chat_id: int) -> None:
        first = self.clock() >= self.paused_until
        self.paused_until = max(self.paused_until, exc.until)
        self.last_error = str(exc)
        if first:
            self.send(
                chat_id,
                f"{exc} Pausing the queue until {_clock_time(self.paused_until)}; "
                "nothing is lost, queued reels will be filed then.",
            )


def _clock_time(ts: float) -> str:
    return datetime.fromtimestamp(ts).strftime("%H:%M")
