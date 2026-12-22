"""ffmpeg/ffprobe helpers: probe, audio extraction, scene-change frames."""

from __future__ import annotations

import hashlib
import json
import math
import re
import shutil
import subprocess
from dataclasses import dataclass
from pathlib import Path

SCENE_THRESHOLD = 0.3
MIN_FRAME_GAP_S = 1.0
FRAME_WIDTH = 512
SLIDE_SIZE = 1568  # longest side; slides often carry small text, and Claude reads up to this
# Fill sparse videos to about one frame per this many seconds (overlays often appear without a cut).
UNIFORM_EVERY_S = 8.0


class MediaError(Exception):
    pass


@dataclass(frozen=True)
class ProbeInfo:
    duration_s: float
    has_audio: bool
    has_video: bool


def require_ffmpeg() -> None:
    missing = [b for b in ("ffmpeg", "ffprobe") if shutil.which(b) is None]
    if missing:
        raise MediaError(f"{' and '.join(missing)} not found on PATH; install ffmpeg")


def _run(cmd: list[str], timeout: int = 300) -> subprocess.CompletedProcess[str]:
    try:
        proc = subprocess.run(
            cmd, capture_output=True, text=True, timeout=timeout, encoding="utf-8", errors="replace"
        )
    except subprocess.TimeoutExpired as exc:
        raise MediaError(f"{cmd[0]} timed out") from exc
    if proc.returncode != 0:
        tail = proc.stderr.strip().splitlines()[-1:] or ["no output"]
        raise MediaError(f"{cmd[0]} failed: {tail[0]}")
    return proc


def probe(path: Path) -> ProbeInfo:
    proc = _run(
        [
            "ffprobe",
            "-v",
            "error",
            "-print_format",
            "json",
            "-show_format",
            "-show_streams",
            str(path),
        ]
    )
    data = json.loads(proc.stdout or "{}")
    streams = data.get("streams", [])
    kinds = {s.get("codec_type") for s in streams}
    duration = float(data.get("format", {}).get("duration") or 0.0)
    if not duration:
        duration = max((float(s.get("duration") or 0) for s in streams), default=0.0)
    return ProbeInfo(duration_s=duration, has_audio="audio" in kinds, has_video="video" in kinds)


def extract_audio(video: Path, out: Path) -> Path:
    """Mono 16 kHz MP3 at 48 kbps: about 0.4 MB per minute."""
    _run(
        [
            "ffmpeg",
            "-hide_banner",
            "-nostdin",
            "-y",
            "-i",
            str(video),
            "-vn",
            "-ac",
            "1",
            "-ar",
            "16000",
            "-b:a",
            "48k",
            "-f",
            "mp3",
            str(out),
        ]
    )
    return out


def save_image(src: Path, dest: Path) -> Path:
    """Any still image as a JPEG, shrunk to SLIDE_SIZE if larger."""
    size = (
        f"scale='min({SLIDE_SIZE},iw)':'min({SLIDE_SIZE},ih)':force_original_aspect_ratio=decrease"
    )
    cmd = ["ffmpeg", "-hide_banner", "-nostdin", "-y", "-i", str(src)]
    _run([*cmd, "-frames:v", "1", "-vf", size, "-q:v", "3", str(dest)], timeout=60)
    return dest


def frame_name(t: float) -> str:
    return f"{t:06.1f}s.jpg"


def _scene_frames(video: Path, tmp: Path) -> list[tuple[float, Path]]:
    vf = f"select='eq(n\\,0)+gt(scene\\,{SCENE_THRESHOLD})',showinfo,scale={FRAME_WIDTH}:-2"
    proc = _run(
        [
            "ffmpeg",
            "-hide_banner",
            "-nostdin",
            "-y",
            "-i",
            str(video),
            "-vf",
            vf,
            "-fps_mode",
            "vfr",
            "-q:v",
            "4",
            str(tmp / "scene_%04d.jpg"),
        ]
    )
    times = [float(t) for t in re.findall(r"pts_time:\s*([\d.]+)", proc.stderr)]
    files = sorted(tmp.glob("scene_*.jpg"))
    return list(zip(times, files, strict=False))


def _uniform_frames(video: Path, tmp: Path, duration: float, n: int) -> list[tuple[float, Path]]:
    out: list[tuple[float, Path]] = []
    for k in range(n):
        t = duration * (k + 0.5) / n
        dest = tmp / f"uniform_{k:04d}.jpg"
        try:
            _run(
                [
                    "ffmpeg",
                    "-hide_banner",
                    "-nostdin",
                    "-y",
                    "-ss",
                    f"{t:.2f}",
                    "-i",
                    str(video),
                    "-frames:v",
                    "1",
                    "-vf",
                    f"scale={FRAME_WIDTH}:-2",
                    "-q:v",
                    "4",
                    str(dest),
                ]
            )
        except MediaError:
            continue
        if dest.exists():
            out.append((t, dest))
    return out


def _spread(items: list, k: int) -> list:
    """`k` items spread evenly across `items`, keeping the first."""
    if len(items) <= k:
        return items
    step = (len(items) - 1) / (k - 1) if k > 1 else 0
    return [items[round(j * step)] for j in range(k)]


def extract_frames(video: Path, out_dir: Path, duration: float, max_frames: int) -> list[Path]:
    """Scene-change frames, deduplicated and capped, named by timestamp (e.g. 0012.4s.jpg).

    Videos with few cuts (a talking head with pop-in overlays, a screen recording) get evenly
    spaced frames added, about one per UNIFORM_EVERY_S seconds, so the whole reel is covered.
    """
    out_dir.mkdir(parents=True, exist_ok=True)
    tmp = out_dir / ".tmp"
    tmp.mkdir(exist_ok=True)
    try:
        candidates = _scene_frames(video, tmp)
        wanted = min(max_frames, max(4, math.ceil(duration / UNIFORM_EVERY_S)))
        if len(candidates) < wanted and duration > 0:
            candidates += _uniform_frames(video, tmp, duration, wanted)
        candidates.sort(key=lambda c: c[0])

        kept: list[tuple[float, Path]] = []
        hashes: set[str] = set()
        for t, path in candidates:
            digest = hashlib.sha256(path.read_bytes()).hexdigest()
            if digest in hashes or (kept and t - kept[-1][0] < MIN_FRAME_GAP_S):
                continue
            hashes.add(digest)
            kept.append((t, path))

        result: list[Path] = []
        for t, path in _spread(kept, max_frames):
            dest = out_dir / frame_name(t)
            path.replace(dest)
            result.append(dest)
        return result
    finally:
        shutil.rmtree(tmp, ignore_errors=True)
