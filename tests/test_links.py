import httpx
import pytest

from reel_digest.links import LinkError, find_reel_links, resolve_link, strip_links


def test_share_link_drops_tracking():
    links = find_reel_links("https://www.instagram.com/reel/C1aBcD-ef_2/?igsh=MWQ1ZGUxMzBkMA==")
    assert len(links) == 1
    assert links[0].shortcode == "C1aBcD-ef_2"
    assert links[0].url == "https://www.instagram.com/reel/C1aBcD-ef_2/"


def test_all_kinds_and_username_prefix():
    text = (
        "https://instagram.com/reels/AAAAA1/ "
        "http://m.instagram.com/p/BBBBB2 "
        "https://www.instagram.com/tv/CCCCC3/ "
        "https://www.instagram.com/someone/reel/DDDDD4/"
    )
    links = find_reel_links(text)
    assert [link.shortcode for link in links] == ["AAAAA1", "BBBBB2", "CCCCC3", "DDDDD4"]
    assert links[0].url == "https://www.instagram.com/reel/AAAAA1/"
    assert links[1].url == "https://www.instagram.com/p/BBBBB2/"


def test_duplicates_collapse_and_non_reels_ignored():
    text = (
        "https://www.instagram.com/reel/AAAAA1/ again https://www.instagram.com/reel/AAAAA1/?x=1 "
        "https://www.instagram.com/someone/ https://example.com/reel/ZZZZZ9/"
    )
    assert [link.shortcode for link in find_reel_links(text)] == ["AAAAA1"]


def test_strip_links_leaves_hint():
    text = "book rec https://www.instagram.com/reel/AAAAA1/?igsh=xyz for later"
    assert strip_links(text) == "book rec for later"


@pytest.mark.parametrize(
    ("url", "code", "canonical"),
    [
        (
            "https://www.youtube.com/shorts/abcDEF-_123?feature=share",
            "yt-abcDEF-_123",
            "https://www.youtube.com/shorts/abcDEF-_123",
        ),
        (
            "https://m.youtube.com/watch?app=desktop&v=abcDEF-_123&list=PL1&t=4s",
            "yt-abcDEF-_123",
            "https://www.youtube.com/watch?v=abcDEF-_123",
        ),
        (
            "https://youtu.be/abcDEF-_123?si=tracking",
            "yt-abcDEF-_123",
            "https://www.youtube.com/watch?v=abcDEF-_123",
        ),
        (
            "https://www.tiktok.com/@some.one/video/7123456789012345678?_r=1",
            "tt-7123456789012345678",
            "https://www.tiktok.com/@some.one/video/7123456789012345678",
        ),
    ],
)
def test_youtube_and_tiktok(url, code, canonical):
    [link] = find_reel_links(f"look at {url} please")
    assert (link.shortcode, link.url, link.short) == (code, canonical, False)
    assert strip_links(f"look at {url} please") == "look at please"


def test_channels_playlists_and_lookalikes_are_not_videos():
    for url in (
        "https://www.youtube.com/@channel",
        "https://www.youtube.com/playlist?list=PL123",
        "https://www.youtube.com/watch?v=short",
        "https://www.tiktok.com/@someone",
        "https://notyoutube.com/watch?v=abcDEF-_123",
        "https://tiktok.com.evil.example/@a/video/123",
    ):
        assert find_reel_links(url) == [], url


def test_mixed_platforms_keep_their_order():
    text = (
        "https://youtu.be/abcDEF-_123 https://www.instagram.com/reel/AAAAA1/ "
        "https://vm.tiktok.com/ZM1/"
    )
    assert [x.source for x in find_reel_links(text)] == ["youtube", "instagram", "tiktok"]


def redirecting(routes: dict[str, str], seen: list[str]):
    def handler(request):
        seen.append(str(request.url))
        target = routes.get(str(request.url))
        return httpx.Response(302, headers={"location": target}) if target else httpx.Response(200)

    return httpx.MockTransport(handler)


def test_tiktok_share_link_resolves():
    [short] = find_reel_links("https://vm.tiktok.com/ZMabc12/")
    assert short.short
    seen: list[str] = []
    routes = {
        "https://vm.tiktok.com/ZMabc12/": "https://www.tiktok.com/t/ZMabc12/",
        "https://www.tiktok.com/t/ZMabc12/": "https://www.tiktok.com/@a/video/7123?_r=1",
    }
    link = resolve_link(short, transport=redirecting(routes, seen))
    assert (link.shortcode, link.short) == ("tt-7123", False)
    assert len(seen) == 2, "the video page itself is not fetched"


@pytest.mark.parametrize(
    "target", ["http://192.168.1.1/admin", "https://example.com/", "http://www.tiktok.com/x"]
)
def test_share_link_never_leaves_tiktok(target):
    [short] = find_reel_links("https://vm.tiktok.com/ZMabc12/")
    seen: list[str] = []
    with pytest.raises(LinkError, match="doesn't lead to a video"):
        resolve_link(short, transport=redirecting({short.url: target}, seen))
    assert seen == [short.url]
