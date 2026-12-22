"""Ingest: link or video file -> job folder (meta.json, transcript.md, hint.txt, frames/).

The job folder is what the filing agent reads. Video and audio are deleted at the end of
ingest; nothing but frames and text is kept, and the whole folder is removed after filing.
"""

from __future__ import annotations

import hashlib
import json
import logging
import re
import shutil
import time
from collections.abc import Callable
from dataclasses import dataclass, field
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

from . import media, posts
from .config import Config
from .links import LinkError, ReelLink, find_reel_links, resolve_link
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
    video: Path | None  # None for a post with only photos
    info: dict[str, Any]
    subtitles: Path | None = None
    slides: list[Path] = field(default_factory=list)  # every slide of a photo post or carousel
    slide_count: int = 0
    video_slide: int | None = None  # which slide `video` is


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


def pick_subtitles(info: dict[str, Any]) -> str | None:
    """The caption track in the video's own language, or None to transcribe the audio instead.

    Platforms also offer machine translations into dozens of languages; those are never used.
    """
    manual = [k for k in (info.get("subtitles") or {}) if k != "live_chat"]
    auto = list(info.get("automatic_captions") or {})
    language = str(info.get("language") or "").lower()

    def matching(tracks: list[str]) -> str | None:
        same = [t for t in tracks if t.lower() == language]
        base = language.split("-")[0]
        return next(iter(same + [t for t in tracks if t.lower().split("-")[0] == base]), None)

    if language and (track := matching(manual)):
        return track
    if original := next((t for t in auto if t.endswith("-orig")), None):
        return original
    if language and (track := matching(auto)):
        return track
    # One track and no stated language: it's the video's own captions (Instagram).
    return manual[0] if len(manual) == 1 and not language else None


def _tiktok_photos(link: ReelLink, work: Path) -> Downloaded:
    try:
        info, slides = posts.tiktok_photo_post(link.url)
        saved = posts.save_slides(slides, work / "slides")
    except posts.PostError as exc:
        raise DownloadFailed(f"Couldn't read that TikTok photo post: {exc}.") from exc
    return Downloaded(video=None, info=info, slides=saved, slide_count=len(slides))


def download(link: ReelLink, work: Path, config: Config) -> Downloaded:
    if link.source == "tiktok" and "/photo/" in link.url:
        return _tiktok_photos(link, work)
    return ytdlp_download(link, work, config)


def ytdlp_download(link: ReelLink, work: Path, config: Config) -> Downloaded:
    import yt_dlp

    opts: dict[str, Any] = {
        "format": "bv*[height<=720]+ba/b[height<=720]/bv*+ba/b",
        "outtmpl": str(work / "video.%(ext)s"),
        "merge_output_format": "mp4",
        "writesubtitles": True,
        "writeautomaticsub": True,
        "subtitleslangs": [],  # chosen below, once the available tracks are known
        "subtitlesformat": "vtt/srt/best",
        # Photos have no video formats: get their details instead of an error.
        "ignore_no_formats_error": link.source == "instagram",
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
            post = ydl.extract_info(link.url, download=False)
            if post.get("_type") == "playlist":
                entries = [e for e in (post.get("entries") or []) if e]
                if not entries:
                    raise DownloadFailed("That post has no photos or videos I can read.")
            else:
                entries = [post]
            formats = post.get("formats") or []
            if link.source == "tiktok" and formats and not _has_picture(formats):
                return _tiktok_photos(link, work)  # a photo post shared under a /video/ address
            info = next((e for e in entries if not posts.is_photo(e)), None)
            carousel = _slides(link, post, entries, work) if link.source == "instagram" else {}
            if info is None:
                return Downloaded(video=None, info=post, **carousel)
            if carousel:
                carousel["video_slide"] = entries.index(info) + 1
                info = {**info, "description": post.get("description") or info.get("description")}
            if info.get("live_status") in ("is_live", "is_upcoming") or info.get("is_live"):
                raise DownloadFailed("That's a live stream. Send it again once it has ended.")
            duration = info.get("duration")
            if duration and duration > config.max_duration_s:
                raise TooLong(
                    f"That video is {int(duration)} s long; the limit is "
                    f"{config.max_duration_s} s (MAX_DURATION_S)."
                )
            track = pick_subtitles(info)
            ydl.params["subtitleslangs"] = [re.escape(track)] if track else []
            try:
                info = ydl.process_ie_result(info, download=True)
            except yt_dlp.utils.DownloadError as exc:
                if track is None or "subtitle" not in str(exc).lower():
                    raise
                # Captions are often rate-limited when the video isn't: transcribe instead.
                log.warning("captions for %s failed; downloading without them", link.shortcode)
                ydl.params["subtitleslangs"] = []
                info = ydl.process_ie_result(info, download=True)
    except yt_dlp.utils.DownloadError as exc:
        reason = str(exc).replace("ERROR: ", "").splitlines()[0][:200]
        raise DownloadFailed(
            f"Couldn't download that video ({reason}). Try sending the video file instead."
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
    return Downloaded(video=video, info=info, subtitles=subs, **carousel)


def _has_picture(formats: list[dict[str, Any]]) -> bool:
    return any(f.get("vcodec") != "none" for f in formats)


def _slides(
    link: ReelLink, post: dict[str, Any], entries: list[dict[str, Any]], work: Path
) -> dict[str, Any]:
    """The slides of an Instagram photo post or carousel; nothing for a post that's one video."""
    if len(entries) == 1 and not posts.is_photo(entries[0]):
        return {}
    if "/p/" not in link.url and len(entries) == 1:
        # A reel is always a video, so its cover alone must not be filed as if it were a photo.
        raise DownloadFailed("Couldn't get that reel's video. Try sending the video file instead.")
    try:
        saved = posts.save_slides([posts.cover_urls(e) for e in entries], work / "slides")
    except posts.PostError as exc:
        raise DownloadFailed(f"Couldn't read that post's photos: {exc}.") from exc
    return {"slides": saved, "slide_count": len(entries)}


# ---------------------------------------------------------------------- helpers


# Which yt-dlp field holds the @handle differs by platform.
_HANDLE_FIELDS = {
    "youtube": ("uploader_id", "channel", "uploader"),
    "tiktok": ("uploader", "channel"),
}


def _creator(info: dict[str, Any], source: str = "instagram") -> str | None:
    fields = _HANDLE_FIELDS.get(source, ("channel", "uploader_id", "uploader"))
    handle = next((info[f] for f in fields if info.get(f)), None)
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


def _made(path: Path) -> Path:
    path.mkdir(parents=True, exist_ok=True)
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
    downloader: Downloader = download,
    keep_media: bool = False,
) -> Job:
    """Turn a video URL or a local video path into a job folder under JOBS_DIR."""
    media.require_ffmpeg()
    started = time.monotonic()

    local = Path(source).expanduser()
    if local.is_file():
        job_id = file_id(local)
        link = None
    else:
        links = find_reel_links(source)
        if not links:
            raise IngestError("That isn't an Instagram, YouTube or TikTok post, or a video file.")
        try:
            link = resolve_link(links[0])
        except LinkError as exc:
            raise DownloadFailed(str(exc)) from exc
        job_id = link.shortcode

    job_dir = _fresh_dir(config.jobs_dir / job_id)
    work = job_dir / "work"
    work.mkdir()

    try:
        if link is None:
            video = work / ("video" + (local.suffix or ".mp4"))
            shutil.copyfile(local, video)
            dl = Downloaded(video=video, info={})
        else:
            dl = downloader(link, work, config)
        info = dl.info

        frames = [
            Path(shutil.move(slide, _made(job_dir / "frames") / slide.name)) for slide in dl.slides
        ]
        duration: float | None = None
        transcript, transcript_source = None, "none: photo post"
        if dl.video is not None:
            probe = media.probe(dl.video)
            duration = float(info.get("duration") or probe.duration_s)
            if duration > config.max_duration_s:
                raise TooLong(
                    f"That video is {int(duration)} s long; the limit is "
                    f"{config.max_duration_s} s (MAX_DURATION_S)."
                )
            if not probe.has_video:
                raise IngestError("That file has no video stream.")
            frames += media.extract_frames(
                dl.video, job_dir / "frames", duration, config.max_frames
            )
            transcript, transcript_source = _transcribe(
                dl.video, work, probe, duration, dl.subtitles, config, transcriber
            )

        caption = info.get("description") or (hint if link is None else "")
        if transcript is not None:
            (job_dir / "transcript.md").write_text(format_transcript(transcript), encoding="utf-8")
        else:
            (job_dir / "transcript.md").write_text(transcript_source + "\n", encoding="utf-8")

        meta = {
            "id": job_id,
            "source": link.source if link else "video",
            "url": link.url if link else None,
            "shortcode": job_id,
            "creator": _creator(info, link.source if link else "video"),
            "date": _date(info.get("upload_date")),
            "duration": round(duration, 1) if duration is not None else None,
            "slides": dl.slide_count,
            "video_slide": dl.video_slide,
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
        "ingest id=%s transcript=%s frames=%d slides=%d duration=%.0fs took=%.1fs",
        job_id,
        transcript_source,
        len(frames),
        dl.slide_count,
        duration or 0,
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
    """Platform captions first, then the provider. Never raises: failure means no transcript."""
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
