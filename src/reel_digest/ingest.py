"""Ingest: reel link or video file -> job folder (meta.json, transcript.md, hint.txt, frames/).

The job folder is what the filing agent reads. Video and audio are deleted at the end of
ingest; nothing but frames and text is kept, and the whole folder is removed after filing.
"""

from __future__ import annotations

import hashlib
import json
import logging
import shutil
import time
from collections.abc import Callable
from dataclasses import dataclass
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

from . import media
from .config import Config
from .links import ReelLink, find_reel_links
from .transcribe import (
    Transcriber,
    Transcript,
    TranscriptionError,
    format_transcript,
    make_transcriber,
    parse_subtitles,
)

log = logging.getLogger(__name__)

SUBTITLE_EXTS = {".vtt", ".srt", ".ass", ".ttml", ".json3", ".srv1", ".srv2", ".srv3"}


class IngestError(Exception):
    """Ingest could not produce a job. `str(err)` is safe to show the user."""


class DownloadFailed(IngestError):
    pass


class TooLong(IngestError):
    pass


@dataclass
class Downloaded:
    video: Path
    info: dict[str, Any]
    subtitles: Path | None = None


@dataclass
class Job:
    id: str
    dir: Path
    meta: dict[str, Any]

    @property
    def frames(self) -> list[Path]:
        return sorted((self.dir / "frames").glob("*.jpg"))


Downloader = Callable[[ReelLink, Path, Config], Downloaded]


# --------------------------------------------------------------------- download


def ytdlp_download(link: ReelLink, work: Path, config: Config) -> Downloaded:
    import yt_dlp

    opts: dict[str, Any] = {
        "format": "bv*[height<=720]+ba/b[height<=720]/bv*+ba/b",
        "outtmpl": str(work / "video.%(ext)s"),
        "merge_output_format": "mp4",
        "writesubtitles": True,
        "writeautomaticsub": True,
        "subtitleslangs": ["all", "-live_chat"],
        "subtitlesformat": "vtt/srt/best",
        "playlist_items": "1",  # carousels: first video only
        "quiet": True,
        "no_warnings": True,
        "noprogress": True,
        "socket_timeout": 30,
        "retries": 3,
    }
    if config.ytdlp_cookies_file:
        opts["cookiefile"] = str(config.ytdlp_cookies_file)

    try:
        with yt_dlp.YoutubeDL(opts) as ydl:
            info = ydl.extract_info(link.url, download=False)
            if info.get("_type") == "playlist":
                entries = [e for e in (info.get("entries") or []) if e]
                if not entries:
                    raise DownloadFailed("that post has no video in it")
                info = entries[0]
            duration = info.get("duration")
            if duration and duration > config.max_duration_s:
                raise TooLong(
                    f"That reel is {int(duration)} s long; the limit is "
                    f"{config.max_duration_s} s (MAX_DURATION_S)."
                )
            info = ydl.process_ie_result(info, download=True)
    except yt_dlp.utils.DownloadError as exc:
        reason = str(exc).replace("ERROR: ", "").splitlines()[0][:200]
        raise DownloadFailed(
            f"Couldn't download that reel ({reason}). Try sending the video file instead."
        ) from exc

    video: Path | None = None
    for d in info.get("requested_downloads") or []:
        if d.get("filepath") and Path(d["filepath"]).exists():
            video = Path(d["filepath"])
    if video is None:
        video = next(
            (p for p in sorted(work.glob("video.*")) if p.suffix.lower() not in SUBTITLE_EXTS),
            None,
        )
    if video is None:
        raise DownloadFailed("Download finished but no video file appeared. Try sending the video.")

    subs: Path | None = None
    for sub in (info.get("requested_subtitles") or {}).values():
        path = sub.get("filepath")
        if path and Path(path).exists() and Path(path).suffix.lower() in {".vtt", ".srt"}:
            subs = Path(path)
            break
    return Downloaded(video=video, info=info, subtitles=subs)


# ---------------------------------------------------------------------- helpers


def _creator(info: dict[str, Any]) -> str | None:
    handle = info.get("channel") or info.get("uploader_id") or info.get("uploader")
    if not handle:
        return None
    handle = str(handle)
    return handle if handle.startswith("@") or " " in handle else f"@{handle}"


def _date(raw: str | None) -> str | None:
    if raw and len(raw) == 8 and raw.isdigit():
        return f"{raw[:4]}-{raw[4:6]}-{raw[6:]}"
    return None


def file_id(path: Path) -> str:
    h = hashlib.sha256()
    with path.open("rb") as fh:
        for chunk in iter(lambda: fh.read(1 << 20), b""):
            h.update(chunk)
    return "vid-" + h.hexdigest()[:12]


def _fresh_dir(path: Path) -> Path:
    if path.exists():
        shutil.rmtree(path)
    path.mkdir(parents=True)
    return path


def load_job(job_dir: Path) -> Job:
    meta = json.loads((job_dir / "meta.json").read_text(encoding="utf-8"))
    return Job(id=meta["id"], dir=job_dir, meta=meta)


def cleanup_job(job: Job) -> None:
    shutil.rmtree(job.dir, ignore_errors=True)


# ----------------------------------------------------------------------- ingest


def ingest(
    source: str,
    config: Config,
    hint: str = "",
    *,
    transcriber: Transcriber | None = None,
    downloader: Downloader = ytdlp_download,
    keep_media: bool = False,
) -> Job:
    """Turn a reel URL or a local video path into a job folder under JOBS_DIR."""
    media.require_ffmpeg()
    started = time.monotonic()

    local = Path(source).expanduser()
    if local.is_file():
        job_id = file_id(local)
        link = None
    else:
        links = find_reel_links(source)
        if not links:
            raise IngestError("That isn't an Instagram reel link or a video file.")
        link = links[0]
        job_id = link.shortcode

    job_dir = _fresh_dir(config.jobs_dir / job_id)
    work = job_dir / "work"
    work.mkdir()

    try:
        subtitles: Path | None = None
        if link is None:
            video = work / ("video" + (local.suffix or ".mp4"))
            shutil.copyfile(local, video)
            info: dict[str, Any] = {}
        else:
            dl = downloader(link, work, config)
            video, info, subtitles = dl.video, dl.info, dl.subtitles

        probe = media.probe(video)
        duration = float(info.get("duration") or probe.duration_s)
        if duration > config.max_duration_s:
            raise TooLong(
                f"That video is {int(duration)} s long; the limit is "
                f"{config.max_duration_s} s (MAX_DURATION_S)."
            )
        if not probe.has_video:
            raise IngestError("That file has no video stream.")

        frames = media.extract_frames(video, job_dir / "frames", duration, config.max_frames)

        caption = info.get("description") or (hint if link is None else "")
        transcript, transcript_source = _transcribe(
            video, work, probe, duration, subtitles, config, transcriber
        )
        if transcript is not None:
            (job_dir / "transcript.md").write_text(format_transcript(transcript), encoding="utf-8")
        else:
            (job_dir / "transcript.md").write_text(transcript_source + "\n", encoding="utf-8")

        meta = {
            "id": job_id,
            "source": "video" if link is None else "instagram",
            "url": link.url if link else None,
            "shortcode": job_id,
            "creator": _creator(info),
            "date": _date(info.get("upload_date")),
            "duration": round(duration, 1),
            "caption": caption or "",
            "title": info.get("title") or None,
            "transcript": transcript_source,
            "frames": [f.name for f in frames],
            "ingested_at": datetime.now(UTC).isoformat(timespec="seconds"),
        }
        (job_dir / "meta.json").write_text(
            json.dumps(meta, indent=2, ensure_ascii=False) + "\n", encoding="utf-8"
        )
        (job_dir / "hint.txt").write_text(
            hint.strip() + ("\n" if hint.strip() else ""), encoding="utf-8"
        )
    except Exception:
        shutil.rmtree(job_dir, ignore_errors=True)
        raise
    finally:
        if not keep_media:
            shutil.rmtree(work, ignore_errors=True)

    log.info(
        "ingest id=%s transcript=%s frames=%d duration=%.0fs took=%.1fs",
        job_id,
        transcript_source,
        len(frames),
        duration,
        time.monotonic() - started,
    )
    return Job(id=job_id, dir=job_dir, meta=meta)


def _transcribe(
    video: Path,
    work: Path,
    probe: media.ProbeInfo,
    duration: float,
    subtitles: Path | None,
    config: Config,
    transcriber: Transcriber | None,
) -> tuple[Transcript | None, str]:
    """Instagram captions first, then the provider. Never raises: failure means no transcript."""
    if subtitles is not None:
        segments = parse_subtitles(subtitles.read_text(encoding="utf-8", errors="replace"))
        if segments:
            return Transcript(source="captions", segments=segments), "captions"

    if not probe.has_audio:
        return None, "none: no audio track"

    try:
        audio = media.extract_audio(video, work / "audio.mp3")
        transcriber = transcriber or make_transcriber(config)
        transcript = transcriber.transcribe(audio, duration)
        return transcript, transcript.source
    except (TranscriptionError, media.MediaError) as exc:
        reason = config.redact(str(exc))
        log.warning("transcription skipped: %s", reason)
        return None, f"none: {reason}"
