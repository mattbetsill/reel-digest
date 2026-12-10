from reel_digest.links import find_reel_links, strip_links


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
