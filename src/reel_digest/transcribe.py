"""Pluggable transcription: groq (default), any OpenAI-compatible endpoint, or local faster-whisper.

Every provider returns a `Transcript` or raises `TranscriptionError` with a short reason. Ingest
treats any error as "carry on without a transcript", never as a failed reel.
"""

from __future__ import annotations

import html
import re
from dataclasses import dataclass, field
from pathlib import Path
from typing import Protocol

import httpx

from .config import Config
from .usage import Limits, UsageTracker

# Segments whisper is likely hallucinating over music or silence.
NO_SPEECH_PROB = 0.6
_NON_SPEECH_RE = re.compile(r"^[\s\W♪♫]*$")


@dataclass
class Segment:
    start: float
    end: float
    text: str


@dataclass
class Transcript:
    source: str  # captions | groq | openai | local
    segments: list[Segment] = field(default_factory=list)
    language: str | None = None


class TranscriptionError(Exception):
    """`str(err)` is a short reason fit for `transcript: none: <reason>`."""


class Transcriber(Protocol):
    name: str

    def transcribe(self, audio: Path, duration_s: float) -> Transcript: ...


def _speech_segments(raw: list[dict]) -> list[Segment]:
    out: list[Segment] = []
    for seg in raw:
        text = str(seg.get("text", "")).strip()
        if not text or _NON_SPEECH_RE.match(text):
            continue
        if float(seg.get("no_speech_prob", 0.0) or 0.0) > NO_SPEECH_PROB:
            continue
        out.append(Segment(float(seg.get("start", 0)), float(seg.get("end", 0)), text))
    return out


class OpenAICompatibleTranscriber:
    """POSTs to `<base_url>/audio/transcriptions`. Groq is this with Groq's URL and model."""

    def __init__(
        self,
        name: str,
        base_url: str,
        api_key: str,
        model: str,
        max_file_mb: int,
        tracker: UsageTracker | None = None,
        client: httpx.Client | None = None,
    ):
        self.name = name
        self.url = base_url.rstrip("/") + "/audio/transcriptions"
        self.api_key = api_key
        self.model = model
        self.max_bytes = max_file_mb * 1024 * 1024
        self.tracker = tracker
        self.client = client or httpx.Client(timeout=httpx.Timeout(120.0, connect=15.0))

    def transcribe(self, audio: Path, duration_s: float) -> Transcript:
        size = audio.stat().st_size
        if size > self.max_bytes:
            raise TranscriptionError(f"audio is {size / 1e6:.1f} MB, over the provider limit")
        if self.tracker:
            refusal = self.tracker.refusal(duration_s)
            if refusal:
                raise TranscriptionError(refusal)
        data = {
            "model": self.model,
            "response_format": "verbose_json",
            "timestamp_granularities[]": "segment",
        }
        with audio.open("rb") as fh:
            try:
                resp = self.client.post(
                    self.url,
                    headers={"Authorization": f"Bearer {self.api_key}"},
                    data=data,
                    files={"file": (audio.name, fh, "audio/mpeg")},
                )
            except httpx.HTTPError as exc:
                raise TranscriptionError(
                    f"{self.name} request failed: {type(exc).__name__}"
                ) from exc
        if self.tracker:
            # Count the attempt either way: providers count rejected requests too.
            self.tracker.record(duration_s)
        if resp.status_code == 429:
            raise TranscriptionError(f"{self.name} rate-limited the request")
        if resp.status_code >= 400:
            raise TranscriptionError(f"{self.name} returned HTTP {resp.status_code}")
        try:
            body = resp.json()
        except ValueError as exc:
            raise TranscriptionError(f"{self.name} returned a non-JSON response") from exc

        raw_segments = body.get("segments")
        if raw_segments is None:  # endpoint ignored verbose_json; one segment for the lot
            raw_segments = [{"start": 0.0, "end": duration_s, "text": body.get("text", "")}]
        segments = _speech_segments(raw_segments)
        if not segments:
            raise TranscriptionError("no speech detected")
        return Transcript(source=self.name, segments=segments, language=body.get("language"))


class LocalTranscriber:
    """faster-whisper on this machine. Install with `uv sync --extra local`."""

    name = "local"

    def __init__(self, model: str, device: str, compute_type: str):
        self.model_name = model
        self.device = device
        self.compute_type = compute_type
        self._model = None

    def _load(self):
        if self._model is None:
            try:
                from faster_whisper import WhisperModel
            except ImportError as exc:
                raise TranscriptionError(
                    "faster-whisper not installed (uv sync --extra local)"
                ) from exc
            self._model = WhisperModel(
                self.model_name, device=self.device, compute_type=self.compute_type
            )
        return self._model

    def transcribe(self, audio: Path, duration_s: float) -> Transcript:
        model = self._load()
        try:
            segs, info = model.transcribe(str(audio), vad_filter=True)
            raw = [
                {"start": s.start, "end": s.end, "text": s.text, "no_speech_prob": s.no_speech_prob}
                for s in segs
            ]
        except Exception as exc:  # faster-whisper raises assorted runtime errors
            raise TranscriptionError(f"local transcription failed: {type(exc).__name__}") from exc
        segments = _speech_segments(raw)
        if not segments:
            raise TranscriptionError("no speech detected")
        return Transcript(source="local", segments=segments, language=info.language)


def make_tracker(config: Config) -> UsageTracker:
    return UsageTracker(
        config.state_dir / "state.db",
        Limits(
            requests_per_min=config.max_requests_per_min,
            requests_per_day=config.max_requests_per_day,
            audio_s_per_hour=config.max_audio_s_per_hour,
            audio_s_per_day=config.max_audio_s_per_day,
        ),
    )


def make_transcriber(config: Config) -> Transcriber:
    if config.transcribe_provider == "local":
        return LocalTranscriber(
            config.local_whisper_model,
            config.local_whisper_device,
            config.local_whisper_compute_type,
        )
    tracker = make_tracker(config)
    return OpenAICompatibleTranscriber(
        name=config.transcribe_provider,
        base_url=config.transcribe_base_url,
        api_key=config.transcribe_api_key,
        model=config.transcribe_model,
        max_file_mb=config.max_file_mb,
        tracker=tracker,
    )


# ------------------------------------------------------------------ subtitle files


_TS_RE = re.compile(r"(?:(\d+):)?(\d{1,2}):(\d{2})[.,](\d{1,3})")


def _ts(text: str) -> float:
    m = _TS_RE.search(text)
    if not m:
        return 0.0
    h, mnt, s, frac = m.groups()
    return int(h or 0) * 3600 + int(mnt) * 60 + int(s) + int(frac.ljust(3, "0")) / 1000


def parse_subtitles(text: str) -> list[Segment]:
    """Parse WebVTT or SRT into segments, dropping cue numbers, markup and repeats."""
    segments: list[Segment] = []
    shown: list[str] = []  # the previous cue's lines
    blocks = re.split(r"\r?\n\s*\r?\n", text.replace("﻿", ""))
    for block in blocks:
        lines = [ln.strip() for ln in block.strip().splitlines() if ln.strip()]
        timing_idx = next((k for k, ln in enumerate(lines) if "-->" in ln), None)
        if timing_idx is None:
            continue
        start_s, _, end_s = lines[timing_idx].partition("-->")
        cue = [re.sub(r"<[^>]+>", "", ln).strip() for ln in lines[timing_idx + 1 :]]
        cue = [html.unescape(ln) for ln in cue if ln]
        if not cue:
            continue
        # Rolling auto-captions (YouTube) show each line again above the next one.
        body = " ".join(ln for ln in cue if ln not in shown)
        shown = cue
        if not body:
            segments[-1].end = _ts(end_s)
            continue
        segments.append(Segment(_ts(start_s), _ts(end_s), body))
    return segments


def format_transcript(t: Transcript) -> str:
    lines = [f"# Transcript (source: {t.source})", ""]
    for seg in t.segments:
        mins, secs = divmod(seg.start, 60)
        lines.append(f"[{int(mins):02d}:{secs:04.1f}] {seg.text}")
    return "\n".join(lines) + "\n"
