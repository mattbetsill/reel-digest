"""Find Instagram reel links in free text and normalise them."""

from __future__ import annotations

import re
from dataclasses import dataclass

_LINK_RE = re.compile(
    r"https?://(?:www\.|m\.)?(?:instagram\.com|instagr\.am)"
    r"/(?:[A-Za-z0-9_.]+/)?"  # optional /<username>/ prefix
    r"(?P<kind>reels?|p|tv)/(?P<code>[A-Za-z0-9_-]{5,})",
    re.IGNORECASE,
)


@dataclass(frozen=True)
class ReelLink:
    shortcode: str
    url: str  # canonical, tracking parameters dropped


def find_reel_links(text: str) -> list[ReelLink]:
    """Every distinct reel link in `text`, in order of appearance."""
    seen: set[str] = set()
    links: list[ReelLink] = []
    for m in _LINK_RE.finditer(text or ""):
        code = m.group("code")
        if code in seen:
            continue
        seen.add(code)
        kind = m.group("kind").lower()
        kind = "reel" if kind == "reels" else kind
        links.append(ReelLink(shortcode=code, url=f"https://www.instagram.com/{kind}/{code}/"))
    return links


def strip_links(text: str) -> str:
    """The text with Instagram links removed, for use as a hint."""
    # Remove the whole URL token (including its ?igsh=... tail), then tidy whitespace.
    without = re.sub(r"\S*(?:instagram\.com|instagr\.am)/\S*", " ", text or "", flags=re.I)
    return re.sub(r"\s+", " ", without).strip()
