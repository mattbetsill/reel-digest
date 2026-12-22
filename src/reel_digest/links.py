"""Find video links (Instagram, YouTube, TikTok) in free text and normalise them.

Each link gets an ID that is unique across platforms and stored in the note as `shortcode`:
Instagram's shortcode as it is, `yt-<id>` for YouTube and `tt-<id>` for TikTok.
"""

from __future__ import annotations

import re
from dataclasses import dataclass
from urllib.parse import urljoin, urlsplit

_INSTAGRAM_RE = re.compile(
    r"https?://(?:www\.|m\.)?(?:instagram\.com|instagr\.am)"
    r"/(?:[A-Za-z0-9_.]+/)?"  # optional /<username>/ prefix
    r"(?P<kind>reels?|p|tv)/(?P<code>[A-Za-z0-9_-]{5,})",
    re.IGNORECASE,
)
_YOUTUBE_RE = re.compile(
    r"https?://(?:(?:www\.|m\.|music\.)?youtube\.com/"
    r"(?:(?P<kind>shorts|live|embed)/|watch/?\?(?:[^\s#]*&)?v=)|youtu\.be/)"
    r"(?P<code>[A-Za-z0-9_-]{11})(?![A-Za-z0-9_-])",
    re.IGNORECASE,
)
_TIKTOK_RE = re.compile(
    r"https?://(?:www\.|m\.)?tiktok\.com/@(?P<user>[\w.-]*)/(?P<kind>video|photo)/(?P<code>\d+)",
    re.IGNORECASE,
)
# What TikTok's share button gives: a new code every time, which redirects to the real link.
_TIKTOK_SHORT_RE = re.compile(
    r"https?://(?:(?P<host>vm|vt)\.tiktok\.com|(?:www\.)?tiktok\.com/t)/(?P<code>[A-Za-z0-9]+)",
    re.IGNORECASE,
)
_TOKEN_RE = re.compile(
    r"\S*(?:instagram\.com|instagr\.am|youtube\.com|youtu\.be|tiktok\.com)/\S*", re.IGNORECASE
)
MAX_REDIRECTS = 5


class LinkError(Exception):
    """A link that can't be followed. `str(err)` is safe to show the user."""


@dataclass(frozen=True)
class ReelLink:
    shortcode: str
    url: str  # canonical, tracking parameters dropped
    source: str = "instagram"
    short: bool = False  # a share link: resolve_link() finds the real one


def _instagram(m: re.Match[str]) -> ReelLink:
    kind = m.group("kind").lower()
    kind = "reel" if kind == "reels" else kind
    code = m.group("code")
    return ReelLink(code, f"https://www.instagram.com/{kind}/{code}/")


def _youtube(m: re.Match[str]) -> ReelLink:
    code = m.group("code")
    if (m.group("kind") or "").lower() == "shorts":
        url = f"https://www.youtube.com/shorts/{code}"
    else:
        url = f"https://www.youtube.com/watch?v={code}"
    return ReelLink(f"yt-{code}", url, "youtube")


def _tiktok(m: re.Match[str]) -> ReelLink:
    user, kind, code = m.group("user"), m.group("kind").lower(), m.group("code")
    return ReelLink(f"tt-{code}", f"https://www.tiktok.com/@{user}/{kind}/{code}", "tiktok")


def _tiktok_short(m: re.Match[str]) -> ReelLink:
    code = m.group("code")
    host = m.group("host")
    url = (
        f"https://{host.lower()}.tiktok.com/{code}/"
        if host
        else f"https://www.tiktok.com/t/{code}/"
    )
    return ReelLink(f"tt-{code}", url, "tiktok", short=True)


_PARSERS = (
    (_INSTAGRAM_RE, _instagram),
    (_YOUTUBE_RE, _youtube),
    (_TIKTOK_RE, _tiktok),
    (_TIKTOK_SHORT_RE, _tiktok_short),
)


def find_reel_links(text: str) -> list[ReelLink]:
    """Every distinct video link in `text`, in order of appearance."""
    found = [(m.start(), build(m)) for regex, build in _PARSERS for m in regex.finditer(text or "")]
    links: dict[str, ReelLink] = {}
    for _, link in sorted(found, key=lambda pair: pair[0]):
        links.setdefault(link.shortcode, link)
    return list(links.values())


def strip_links(text: str) -> str:
    """The text with video links removed, for use as a hint."""
    # Remove the whole URL token (including its ?igsh=... tail), then tidy whitespace.
    return re.sub(r"\s+", " ", _TOKEN_RE.sub(" ", text or "")).strip()


def _is_tiktok(url: str) -> bool:
    parts = urlsplit(url)
    host = (parts.hostname or "").lower()
    return parts.scheme == "https" and (host == "tiktok.com" or host.endswith(".tiktok.com"))


def resolve_link(link: ReelLink, *, transport=None) -> ReelLink:
    """The real link behind a share link; any other link is returned unchanged.

    Only TikTok's own hosts are ever contacted: a redirect to anywhere else is refused.
    """
    if not link.short:
        return link
    import httpx

    url = link.url
    try:
        with httpx.Client(timeout=15, follow_redirects=False, transport=transport) as client:
            for _ in range(MAX_REDIRECTS):
                with client.stream("GET", url) as response:
                    target = response.headers.get("location")
                if not target:
                    break
                url = urljoin(url, target)
                real = next((x for x in find_reel_links(url) if not x.short), None)
                if real is not None and real.source == "tiktok":
                    return real
                if not _is_tiktok(url):
                    break
    except httpx.HTTPError as exc:
        raise LinkError(f"Couldn't open that TikTok link ({type(exc).__name__}).") from exc
    raise LinkError(
        "That TikTok link doesn't lead to a video. It may have been removed; "
        "try sending the video file instead."
    )
