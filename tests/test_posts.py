"""Photo posts and carousels. No network: pages and images are made up."""

from __future__ import annotations

import json
import subprocess
from pathlib import Path

import pytest

from reel_digest import posts
from reel_digest.ingest import DownloadFailed, _slides
from reel_digest.links import ReelLink

from .conftest import needs_ffmpeg


def tiktok_page(detail: dict) -> bytes:
    data = json.dumps({"__DEFAULT_SCOPE__": {"webapp.video-detail": detail}})
    tag = '<script id="__UNIVERSAL_DATA_FOR_REHYDRATION__" type="application/json">'
    return f"<html>{tag}{data}</script></html>".encode()


def test_tiktok_photo_post():
    asked = []
    images = [{"imageURL": {"urlList": [f"https://cdn.example/{n}.jpeg"]}} for n in (1, 2)]
    post = {
        "desc": "two tips",
        "createTime": "1797889188",
        "author": {"uniqueId": "someone"},
        "imagePost": {"images": images},
    }

    def get(url, max_bytes):
        asked.append(url)
        return tiktok_page({"statusCode": 0, "itemInfo": {"itemStruct": post}})

    info, slides = posts.tiktok_photo_post("https://www.tiktok.com/@a/photo/7123", get=get)
    assert asked == ["https://www.tiktok.com/@a/video/7123"]
    assert info == {"uploader": "someone", "description": "two tips", "upload_date": "20261221"}
    assert slides == [["https://cdn.example/1.jpeg"], ["https://cdn.example/2.jpeg"]]


@pytest.mark.parametrize(
    ("page", "message"),
    [
        (tiktok_page({"statusCode": 10204}), "private, removed"),
        (tiktok_page({}), "didn't give the post's details"),
        (b"<html>please solve this puzzle</html>", "didn't give the post's details"),
    ],
)
def test_unreadable_tiktok_post(page, message):
    with pytest.raises(posts.PostError, match=message):
        posts.tiktok_photo_post("https://www.tiktok.com/@a/photo/7123", get=lambda u, n: page)


def picture(path: Path, size: str) -> bytes:
    cmd = ["ffmpeg", "-loglevel", "error", "-y", "-f", "lavfi", "-i", f"color=red:s={size}"]
    subprocess.run([*cmd, "-frames:v", "1", str(path)], check=True)
    return path.read_bytes()


@needs_ffmpeg
def test_slides_are_saved_in_order_and_shrunk(tmp_path):
    from reel_digest.media import SLIDE_SIZE

    big = picture(tmp_path / "big.png", "1200x3136")

    def get(url, max_bytes):
        if "bad" in url:
            raise posts.PostError("the platform answered with an error (403)")
        return b"not an image" if "junk" in url else big

    slides = [["https://x/bad", "https://x/ok"], ["https://x/junk"], ["https://x/ok"]]
    saved = posts.save_slides(slides, tmp_path / "out", get=get)
    assert [p.name for p in saved] == ["slide-01.jpg", "slide-03.jpg"], "the gap shows"
    assert sorted(p.name for p in (tmp_path / "out").iterdir()) == ["slide-01.jpg", "slide-03.jpg"]
    probe = ["ffprobe", "-v", "error", "-show_entries", "stream=width,height", "-of", "csv=p=0"]
    size = subprocess.run([*probe, str(saved[0])], capture_output=True, text=True, check=True)
    assert size.stdout.strip() == f"600,{SLIDE_SIZE}"

    with pytest.raises(posts.PostError, match="403"):
        posts.save_slides([["https://x/bad"]], tmp_path / "none", get=get)


def test_only_https_is_fetched():
    with pytest.raises(posts.PostError, match="https"):
        posts.fetch("http://192.168.1.1/", 10)


def test_a_reel_without_its_video_is_not_filed_as_a_photo(tmp_path):
    cover_only = {"formats": [], "thumbnails": [{"url": "https://x/cover"}]}
    reel = ReelLink("AAAAA1", "https://www.instagram.com/reel/AAAAA1/")
    with pytest.raises(DownloadFailed, match="reel's video"):
        _slides(reel, cover_only, [cover_only], tmp_path)
    video = {"formats": [{"url": "https://x/v"}]}
    assert _slides(reel, video, [video], tmp_path) == {}, "a plain video has no slides"
