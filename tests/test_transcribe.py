from pathlib import Path

import httpx
import pytest

from reel_digest.transcribe import (
    OpenAICompatibleTranscriber,
    TranscriptionError,
    format_transcript,
    parse_subtitles,
)
from reel_digest.usage import Limits, UsageTracker


def _transcriber(handler, tmp_path: Path, tracker=None, max_mb=25):
    client = httpx.Client(transport=httpx.MockTransport(handler))
    return OpenAICompatibleTranscriber(
        "groq",
        "https://api.example.test/v1",
        "fake-key",
        "whisper-large-v3",
        max_mb,
        tracker,
        client,
    )


@pytest.fixture
def audio(tmp_path: Path) -> Path:
    p = tmp_path / "audio.mp3"
    p.write_bytes(b"\x00" * 1000)
    return p


def test_segments_parsed_and_music_filtered(tmp_path, audio):
    seen = {}

    def handler(request: httpx.Request) -> httpx.Response:
        seen["url"] = str(request.url)
        seen["auth"] = request.headers["authorization"]
        return httpx.Response(
            200,
            json={
                "language": "en",
                "segments": [
                    {"start": 0.0, "end": 3.0, "text": " Hello there.", "no_speech_prob": 0.01},
                    {"start": 3.0, "end": 9.0, "text": " ♪♪", "no_speech_prob": 0.1},
                    {"start": 9.0, "end": 12.0, "text": " Thank you.", "no_speech_prob": 0.9},
                    {"start": 12.5, "end": 14.0, "text": " Use CSP.", "no_speech_prob": 0.05},
                ],
            },
        )

    t = _transcriber(handler, tmp_path).transcribe(audio, 14.0)
    assert seen["url"] == "https://api.example.test/v1/audio/transcriptions"
    assert seen["auth"] == "Bearer fake-key"
    assert [s.text for s in t.segments] == ["Hello there.", "Use CSP."]
    assert format_transcript(t).splitlines()[2] == "[00:00.0] Hello there."
    assert format_transcript(t).splitlines()[3] == "[00:12.5] Use CSP."


def test_music_only_raises_no_speech(tmp_path, audio):
    def handler(request):
        return httpx.Response(
            200,
            json={"segments": [{"start": 0, "end": 30, "text": " Music", "no_speech_prob": 0.95}]},
        )

    with pytest.raises(TranscriptionError, match="no speech detected"):
        _transcriber(handler, tmp_path).transcribe(audio, 30)


def test_rate_limited(tmp_path, audio):
    with pytest.raises(TranscriptionError, match="rate-limited"):
        _transcriber(lambda r: httpx.Response(429), tmp_path).transcribe(audio, 10)


def test_file_too_big_skips_request(tmp_path, audio):
    def handler(request):
        raise AssertionError("should not be called")

    t = _transcriber(handler, tmp_path, max_mb=1)
    audio.write_bytes(b"\x00" * (2 * 1024 * 1024))
    with pytest.raises(TranscriptionError, match="over the provider limit"):
        t.transcribe(audio, 10)


def test_tracker_stops_before_daily_limit(tmp_path, audio):
    now = [1_000_000.0]
    tracker = UsageTracker(tmp_path / "s.db", Limits(100, 100, 10_000, 100), clock=lambda: now[0])
    calls = []

    def handler(request):
        calls.append(1)
        return httpx.Response(200, json={"segments": [{"start": 0, "end": 1, "text": "hi"}]})

    t = _transcriber(handler, tmp_path, tracker)
    t.transcribe(audio, 60)
    with pytest.raises(TranscriptionError, match="daily audio limit"):
        t.transcribe(audio, 60)
    assert len(calls) == 1
    now[0] += 86_401
    t.transcribe(audio, 60)
    assert len(calls) == 2


def test_tracker_requests_per_minute(tmp_path):
    tracker = UsageTracker(tmp_path / "s.db", Limits(2, 100, 10_000, 10_000))
    tracker.record(1)
    tracker.record(1)
    assert "requests/min" in (tracker.refusal(1) or "")


def test_parse_vtt_dedupes_rolling_lines():
    vtt = """WEBVTT

00:00:00.000 --> 00:00:02.500
<c>Three headers</c> you need

00:00:02.500 --> 00:00:04.000
Three headers you need

2
00:00:04.000 --> 00:00:06,000
First, CSP.
"""
    segs = parse_subtitles(vtt)
    assert [(s.start, s.end, s.text) for s in segs] == [
        (0.0, 4.0, "Three headers you need"),
        (4.0, 6.0, "First, CSP."),
    ]


def test_parse_srt():
    srt = "1\n00:00:01,200 --> 00:00:03,000\nHello\n\n2\n01:00:00,000 --> 01:00:01,000\nLater\n"
    segs = parse_subtitles(srt)
    assert [(s.start, s.text) for s in segs] == [(1.2, "Hello"), (3600.0, "Later")]
