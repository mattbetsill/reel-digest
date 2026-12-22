"""Ingest pipeline tests. No network: downloads and transcription are faked.

Tests that run ffmpeg build tiny synthetic videos with lavfi and skip if ffmpeg is missing.
"""

from __future__ import annotations

import json
import subprocess
from pathlib import Path

import pytest

from reel_digest.ingest import (
    Downloaded,
    IngestError,
    TooLong,
    ingest,
    load_job,
    pick_subtitles,
)
from reel_digest.transcribe import Segment, Transcript, TranscriptionError, parse_subtitles

from .conftest import needs_ffmpeg


class FakeTranscriber:
    name = "fake"

    def __init__(self, error: str | None = None):
        self.error = error
        self.calls = 0

    def transcribe(self, audio: Path, duration_s: float) -> Transcript:
        self.calls += 1
        assert audio.exists() and audio.suffix == ".mp3"
        if self.error:
            raise TranscriptionError(self.error)
        return Transcript(source="fake", segments=[Segment(0.0, 2.0, "Hello from the reel.")])


def make_video(path: Path, seconds: int = 6, audio: bool = True) -> Path:
    cmd = [
        "ffmpeg",
        "-hide_banner",
        "-loglevel",
        "error",
        "-y",
        "-f",
        "lavfi",
        "-i",
        f"testsrc2=size=640x360:rate=10:duration={seconds}",
    ]
    if audio:
        cmd += ["-f", "lavfi", "-i", f"sine=frequency=440:duration={seconds}"]
    cmd += ["-c:v", "libx264", "-pix_fmt", "yuv420p", "-shortest", str(path)]
    subprocess.run(cmd, check=True)
    return path


def test_recorded_job_fixture_loads(fake_job: Path):
    job = load_job(fake_job)
    assert job.id == "FAKE123abc"
    assert [f.name for f in job.frames] == job.meta["frames"]
    for key in ("url", "shortcode", "creator", "date", "duration", "caption", "transcript"):
        assert key in job.meta


@needs_ffmpeg
def test_local_video_file(tmp_path, config):
    video = make_video(tmp_path / "screen.mp4")
    fake = FakeTranscriber()
    job = ingest(str(video), config, hint="for the Grafana homelab", transcriber=fake)

    assert job.id.startswith("vid-") and job.dir == config.jobs_dir / job.id
    assert job.meta["source"] == "video" and job.meta["url"] is None
    assert job.meta["caption"] == "for the Grafana homelab"
    assert job.meta["transcript"] == "fake"
    assert (job.dir / "hint.txt").read_text() == "for the Grafana homelab\n"
    assert "[00:00.0] Hello from the reel." in (job.dir / "transcript.md").read_text()
    assert 1 <= len(job.frames) <= config.max_frames
    assert all(f.name.endswith("s.jpg") for f in job.frames)
    assert not (job.dir / "work").exists(), "video and audio must be deleted"
    assert json.loads((job.dir / "meta.json").read_text())["id"] == job.id

    # Same bytes -> same id.
    again = ingest(str(video), config, transcriber=fake)
    assert again.id == job.id


@needs_ffmpeg
def test_frames_capped(tmp_path, config):
    config.max_frames = 2
    video = make_video(tmp_path / "v.mp4", seconds=8)
    job = ingest(str(video), config, transcriber=FakeTranscriber())
    assert len(job.frames) <= 2


@needs_ffmpeg
def test_no_audio_track_still_files(tmp_path, config):
    fake = FakeTranscriber()
    job = ingest(str(make_video(tmp_path / "silent.mp4", audio=False)), config, transcriber=fake)
    assert job.meta["transcript"] == "none: no audio track"
    assert fake.calls == 0
    assert (job.dir / "transcript.md").read_text().startswith("none: no audio track")


@needs_ffmpeg
def test_music_only_reel_still_files(tmp_path, config):
    job = ingest(
        str(make_video(tmp_path / "m.mp4")),
        config,
        transcriber=FakeTranscriber(error="no speech detected"),
    )
    assert job.meta["transcript"] == "none: no speech detected"
    assert job.frames


@needs_ffmpeg
def test_instagram_link_with_captions(tmp_path, config):
    src = make_video(tmp_path / "src.mp4")

    def downloader(link, work, cfg):
        assert link.url == "https://www.instagram.com/reel/AbCdE12345/"
        video = work / "video.mp4"
        video.write_bytes(src.read_bytes())
        subs = work / "video.en.vtt"
        subs.write_text("WEBVTT\n\n00:00:00.500 --> 00:00:02.000\nCaptioned speech\n")
        info = {
            "channel": "creator_x",
            "upload_date": "20261201",
            "duration": 6.0,
            "description": "caption text #tag",
            "title": "Video by creator_x",
        }
        return Downloaded(video=video, info=info, subtitles=subs)

    fake = FakeTranscriber()
    job = ingest(
        "look https://www.instagram.com/reel/AbCdE12345/?igsh=abc",
        config,
        transcriber=fake,
        downloader=downloader,
    )
    assert job.id == "AbCdE12345"
    assert job.meta["transcript"] == "captions"
    assert fake.calls == 0, "captions win over the provider"
    assert job.meta["creator"] == "@creator_x"
    assert job.meta["date"] == "2026-12-01"
    assert job.meta["caption"] == "caption text #tag"
    assert "[00:00.5] Captioned speech" in (job.dir / "transcript.md").read_text()


@needs_ffmpeg
def test_too_long_rejected_and_cleaned_up(tmp_path, config):
    config.max_duration_s = 3
    with pytest.raises(TooLong, match="limit is 3 s"):
        ingest(
            str(make_video(tmp_path / "long.mp4", seconds=6)), config, transcriber=FakeTranscriber()
        )
    assert not any(config.jobs_dir.iterdir())


@needs_ffmpeg
def test_not_a_reel(config):
    with pytest.raises(IngestError, match="isn't an Instagram, YouTube or TikTok post"):
        ingest("https://example.com/video", config)


@needs_ffmpeg
def test_youtube_link(tmp_path, config):
    src = make_video(tmp_path / "src.mp4")

    def downloader(link, work, cfg):
        video = work / "video.mp4"
        video.write_bytes(src.read_bytes())
        info = {"channel": "Some Channel", "uploader_id": "@handle", "title": "A title"}
        return Downloaded(video=video, info=info)

    job = ingest(
        "https://youtu.be/abcDEF-_123",
        config,
        transcriber=FakeTranscriber(),
        downloader=downloader,
    )
    assert job.id == "yt-abcDEF-_123" and job.meta["source"] == "youtube"
    assert (job.meta["creator"], job.meta["title"]) == ("@handle", "A title")


def make_slides(folder: Path, n: int) -> list[Path]:
    folder.mkdir()
    out = [folder / f"slide-{k:02d}.jpg" for k in range(1, n + 1)]
    for path in out:
        path.write_bytes(b"jpeg")
    return out


@needs_ffmpeg
def test_photo_carousel_keeps_every_slide(tmp_path, config):
    config.max_frames = 2  # a limit for video frames, not slides

    def downloader(link, work, cfg):
        info = {"channel": "creator_x", "description": "five tips", "upload_date": "20261201"}
        slides = make_slides(work / "slides", 5)
        return Downloaded(video=None, info=info, slides=slides, slide_count=5)

    fake = FakeTranscriber()
    job = ingest(
        "https://www.instagram.com/p/AbCdE12345/", config, transcriber=fake, downloader=downloader
    )
    assert job.meta["frames"] == [f"slide-{k:02d}.jpg" for k in range(1, 6)]
    assert (job.meta["slides"], job.meta["video_slide"], job.meta["duration"]) == (5, None, None)
    assert job.meta["transcript"] == "none: photo post" and fake.calls == 0
    assert (job.meta["caption"], job.meta["creator"]) == ("five tips", "@creator_x")


@needs_ffmpeg
def test_mixed_carousel_has_slides_and_the_videos_transcript(tmp_path, config):
    src = make_video(tmp_path / "src.mp4")

    def downloader(link, work, cfg):
        slides = make_slides(work / "slides", 3)
        return Downloaded(video=src, info={}, slides=slides, slide_count=3, video_slide=2)

    job = ingest(
        "https://www.instagram.com/p/AbCdE12345/",
        config,
        transcriber=FakeTranscriber(),
        downloader=downloader,
    )
    names = job.meta["frames"]
    assert [n for n in names if n.startswith("slide-")] == [f"slide-0{k}.jpg" for k in (1, 2, 3)]
    assert any(n.endswith("s.jpg") for n in names), "the video's own frames are kept too"
    assert job.meta["video_slide"] == 2 and job.meta["transcript"] == "fake"


@pytest.mark.parametrize(
    ("info", "track"),
    [
        ({"subtitles": {"eng-US": []}}, "eng-US"),  # Instagram: one unlabelled track
        ({"subtitles": {"eng-US": [], "spa-ES": []}}, None),  # can't tell which is original
        ({"language": "en", "subtitles": {"de": [], "en-GB": []}}, "en-GB"),
        (
            {
                "language": "es",
                "subtitles": {"en": []},
                "automatic_captions": {"en": [], "es-orig": [], "es": []},
            },
            "es-orig",
        ),
        ({"language": "en", "subtitles": {"live_chat": []}}, None),
        ({}, None),
    ],
)
def test_captions_are_in_the_videos_own_language(info, track):
    assert pick_subtitles(info) == track


def test_rolling_captions_are_not_doubled():
    vtt = (
        "WEBVTT\n\n00:00:00.000 --> 00:00:02.000\n \nso<00:00:00.500><c> today</c>\n\n"
        "00:00:02.000 --> 00:00:02.010\nso today\n \n\n"
        "00:00:02.010 --> 00:00:04.000\nso today\nwe&#39;re<00:00:03.000><c> building</c>\n\n"
        "00:00:04.000 --> 00:00:04.010\nwe&#39;re building\n \n"
    )
    assert [s.text for s in parse_subtitles(vtt)] == ["so today", "we're building"]
