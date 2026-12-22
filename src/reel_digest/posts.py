"""Photo posts and carousels: find a post's slides and save them as images.

Instagram's slides come from yt-dlp. TikTok's come from the post's own web page, because yt-dlp
reads only the background music of a TikTok photo post. Neither needs a login.
"""

from __future__ import annotations

import json
import logging
import re
from collections.abc import Callable
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

from . import media

log = logging.getLogger(__name__)

MAX_SLIDES = 35  # TikTok's own limit; Instagram allows 20
MAX_IMAGE_BYTES = 20 * 1024 * 1024
MAX_PAGE_BYTES = 10 * 1024 * 1024
TIMEOUT_S = 30
_PAGE_DATA = re.compile(
    r'<script[^>]*id="__UNIVERSAL_DATA_FOR_REHYDRATION__"[^>]*>(.*?)</script>', re.S
)

Fetch = Callable[[str, int], bytes]


class PostError(Exception):
    """A post that can't be read. `str(err)` is safe to show the user."""


def fetch(url: str, max_bytes: int) -> bytes:
    """GET a public https URL the way a browser would, refusing anything too large."""
    from curl_cffi import requests

    if not url.startswith("https://"):
        raise PostError("the platform gave an address that isn't https")
    try:
        with (
            requests.Session(impersonate="chrome", timeout=TIMEOUT_S) as session,
            session.stream("GET", url) as response,
        ):
            if response.status_code != 200:
                raise PostError(f"the platform answered with an error ({response.status_code})")
            body = bytearray()
            for chunk in response.iter_content():
                body += chunk
                if len(body) > max_bytes:
                    raise PostError("the file is too large")
            return bytes(body)
    except requests.exceptions.RequestException as exc:
        raise PostError(f"the connection failed ({type(exc).__name__})") from exc


# ------------------------------------------------------------------- Instagram


def is_photo(entry: dict[str, Any]) -> bool:
    return not entry.get("formats") and not entry.get("url")


def cover_urls(entry: dict[str, Any]) -> list[str]:
    """Addresses of an Instagram slide's image, the largest first."""
    urls = [t["url"] for t in entry.get("thumbnails") or [] if t.get("url")]
    return urls[::-1]


# ---------------------------------------------------------------------- TikTok


def tiktok_photo_post(url: str, *, get: Fetch = fetch) -> tuple[dict[str, Any], list[list[str]]]:
    """A TikTok photo post's details (named as yt-dlp names them) and each slide's addresses."""
    # The page holds the post's data only under its /video/ address.
    page = get(url.replace("/photo/", "/video/"), MAX_PAGE_BYTES).decode("utf-8", "replace")
    m = _PAGE_DATA.search(page)
    try:
        scope = json.loads(m.group(1))["__DEFAULT_SCOPE__"] if m else {}
        detail = scope["webapp.video-detail"]
        if detail.get("statusCode"):
            raise PostError("it's private, removed or needs a login")
        post = detail["itemInfo"]["itemStruct"]
        images = (post.get("imagePost") or {}).get("images") or []
        slides = [[u for u in image["imageURL"]["urlList"] if u] for image in images]
        author = (post.get("author") or {}).get("uniqueId")
        created = int(post.get("createTime") or 0)
    except (KeyError, TypeError, ValueError, AttributeError) as exc:
        raise PostError("TikTok didn't give the post's details") from exc
    info = {
        "uploader": author,
        "description": post.get("desc") or "",
        "upload_date": datetime.fromtimestamp(created, UTC).strftime("%Y%m%d") if created else None,
    }
    return info, slides


# ---------------------------------------------------------------------- slides


def slide_name(n: int) -> str:
    return f"slide-{n:02d}.jpg"


def save_slides(slides: list[list[str]], out: Path, *, get: Fetch = fetch) -> list[Path]:
    """Save each slide as `slide-NN.jpg`, trying its addresses in turn.

    A slide that can't be read leaves a gap in the numbering; if none can, PostError is raised.
    """
    out.mkdir(parents=True, exist_ok=True)
    saved: list[Path] = []
    problem = "it has no photos"
    for n, urls in enumerate(slides[:MAX_SLIDES], 1):
        for url in urls[:3]:
            raw = out / f"raw-{n:02d}"
            try:
                raw.write_bytes(get(url, MAX_IMAGE_BYTES))
                saved.append(media.save_image(raw, out / slide_name(n)))
                break
            except (PostError, media.MediaError) as exc:
                problem = str(exc)
                log.warning("slide %d: %s", n, exc)
            finally:
                raw.unlink(missing_ok=True)
    if not saved:
        raise PostError(problem)
    return saved
