"""Transcription usage tracking, so we stop calling a provider before its limits."""

from __future__ import annotations

import sqlite3
import time
from dataclasses import dataclass
from pathlib import Path

MINUTE, HOUR, DAY = 60, 3600, 86400


@dataclass(frozen=True)
class Limits:
    requests_per_min: int
    requests_per_day: int
    audio_s_per_hour: int
    audio_s_per_day: int


class UsageTracker:
    """Rolling-window counters in SQLite (one row per provider call)."""

    def __init__(self, db_path: Path, limits: Limits, clock=time.time):
        db_path.parent.mkdir(parents=True, exist_ok=True)
        self._db = sqlite3.connect(db_path)
        self._db.execute(
            "CREATE TABLE IF NOT EXISTS transcribe_calls (ts REAL NOT NULL, audio_s REAL NOT NULL)"
        )
        self._db.commit()
        self.limits = limits
        self._clock = clock

    def close(self) -> None:
        self._db.close()

    def _window(self, seconds: int) -> tuple[int, float]:
        since = self._clock() - seconds
        count, total = self._db.execute(
            "SELECT COUNT(*), COALESCE(SUM(audio_s), 0) FROM transcribe_calls WHERE ts >= ?",
            (since,),
        ).fetchone()
        return int(count), float(total)

    def audio_seconds_today(self) -> float:
        return self._window(DAY)[1]

    def refusal(self, audio_s: float) -> str | None:
        """Why a call of `audio_s` seconds would exceed a limit, or None if it fits."""
        lim = self.limits
        n_min, _ = self._window(MINUTE)
        n_day, s_day = self._window(DAY)
        _, s_hour = self._window(HOUR)
        if n_min + 1 > lim.requests_per_min:
            return f"rate limit: {lim.requests_per_min} requests/min reached"
        if n_day + 1 > lim.requests_per_day:
            return f"daily limit: {lim.requests_per_day} requests/day reached"
        if s_hour + audio_s > lim.audio_s_per_hour:
            return f"hourly audio limit: {lim.audio_s_per_hour} s/hour would be exceeded"
        if s_day + audio_s > lim.audio_s_per_day:
            return f"daily audio limit: {lim.audio_s_per_day} s/day would be exceeded"
        return None

    def record(self, audio_s: float) -> None:
        now = self._clock()
        self._db.execute("INSERT INTO transcribe_calls (ts, audio_s) VALUES (?, ?)", (now, audio_s))
        self._db.execute("DELETE FROM transcribe_calls WHERE ts < ?", (now - 2 * DAY,))
        self._db.commit()
