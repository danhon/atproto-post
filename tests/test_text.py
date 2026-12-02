"""Text helpers: grapheme counts and facets. Pure functions, no network."""

from __future__ import annotations

import pytest

from atproto_post import (MAX_GRAPHEMES, byte_index, fits, graphemes, link, links_in,
                          mention_facet, post_url, tag)


def _covered(text: str, facet: dict) -> str:
    """The text a facet covers, read back through its byte offsets."""
    i = facet["index"]
    return text.encode("utf-8")[i["byteStart"]:i["byteEnd"]].decode("utf-8")


# --- graphemes ------------------------------------------------------------------

@pytest.mark.parametrize("text,count", [
    ("", 0),
    ("hello", 5),
    ("café", 4),                       # precomposed é
    ("café", 4),                 # e + combining acute: two code points, one grapheme
    ("👍🏽", 1),                         # thumbs up + skin tone
    ("🇺🇸🇬🇧", 2),                       # two flags, four code points
    ("👨‍👩‍👧", 1),                         # a family joined by ZWJs
    ("a — b", 5),
])
def test_graphemes_count_what_a_reader_sees(text, count):
    assert graphemes(text) == count


def test_len_overcounts_where_graphemes_does_not():
    text = "🇺🇸" * 150                     # 150 graphemes, 300 code points
    assert len(text) == 300 and graphemes(text) == 150
    assert fits(text + "x" * 150)
    assert not fits(text + "x" * 151)


def test_fits_defaults_to_a_posts_limit():
    assert MAX_GRAPHEMES == 300
    assert fits("x" * 300) and not fits("x" * 301)
    assert fits("abc", limit=3) and not fits("abcd", limit=3)


# --- byte offsets ---------------------------------------------------------------

def test_byte_index_counts_utf8_bytes():
    text = "— café"
    assert byte_index(text, 2, 6) == {"byteStart": 4, "byteEnd": 9}


@pytest.mark.parametrize("start,end", [(-1, 2), (2, 2), (3, 2), (0, 99)])
def test_byte_index_refuses_a_range_outside_the_text(start, end):
    with pytest.raises(ValueError):
        byte_index("hello", start, end)


# --- link -----------------------------------------------------------------------

def test_link_sits_on_the_needle_after_multibyte_text():
    text = "Pool 74.2 ft — spill 40% · About me · The numbers"
    facet = link(text, "The numbers", "https://example.org/data?x=1")
    assert _covered(text, facet) == "The numbers"
    assert facet["features"] == [{"$type": "app.bsky.richtext.facet#link",
                                  "uri": "https://example.org/data?x=1"}]


def test_link_after_skips_an_earlier_occurrence():
    text = "About me said About me"
    first = link(text, "About me", "u")
    second = link(text, "About me", "u", after=1)
    assert first["index"]["byteStart"] == 0
    assert second["index"]["byteStart"] == len("About me said ")


@pytest.mark.parametrize("needle", ["missing", ""])
def test_link_refuses_text_that_is_not_there(needle):
    with pytest.raises(ValueError):
        link("hello", needle, "u")


# --- links_in -------------------------------------------------------------------

def test_links_in_finds_each_url_and_trims_sentence_punctuation():
    text = "See https://a.example/x. Or (https://b.example/y), then https://c.example/z!"
    facets = links_in(text)
    assert [_covered(text, f) for f in facets] == [
        "https://a.example/x", "https://b.example/y", "https://c.example/z"]
    assert [f["features"][0]["uri"] for f in facets] == [
        "https://a.example/x", "https://b.example/y", "https://c.example/z"]


def test_links_in_keeps_a_bracket_that_belongs_to_the_url():
    text = "— https://en.wikipedia.org/wiki/Mercury_(planet) is"
    (facet,) = links_in(text)
    assert _covered(text, facet) == "https://en.wikipedia.org/wiki/Mercury_(planet)"


def test_links_in_points_a_displayed_url_at_its_target():
    text = "Listen: https://hpw.example/ep/12"
    (facet,) = links_in(text, {"https://hpw.example/ep/12":
                               "https://hpw.example/ep/12?utm_source=bluesky"})
    assert _covered(text, facet) == "https://hpw.example/ep/12"
    assert facet["features"][0]["uri"] == "https://hpw.example/ep/12?utm_source=bluesky"


def test_links_in_with_no_urls_is_empty():
    assert links_in("nothing here, not even http:// alone") == []


# --- tag ------------------------------------------------------------------------

def test_tag_facet_covers_the_hash_and_name():
    text = "Spill is up — #BonnevilleDam today"
    facet = tag(text, "#BonnevilleDam")
    assert _covered(text, facet) == "#BonnevilleDam"
    assert facet["features"] == [{"$type": "app.bsky.richtext.facet#tag",
                                  "tag": "BonnevilleDam"}]


def test_tag_matches_a_whole_word_only():
    text = "#dams and #dam."
    assert _covered(text, tag(text, "dam")) == "#dam"


@pytest.mark.parametrize("name", ["", "#", "two words"])
def test_tag_refuses_a_name_that_is_not_a_hashtag(name):
    with pytest.raises(ValueError):
        tag("#x", name)


# --- mention_facet --------------------------------------------------------------

def test_mention_facet_carries_the_did_over_the_token():
    text = "oooh — go get her, @bnsf51."
    facet = mention_facet(text, "bnsf51", "did:plc:xyz")
    assert _covered(text, facet) == "@bnsf51"
    assert facet["features"] == [{"$type": "app.bsky.richtext.facet#mention",
                                  "did": "did:plc:xyz"}]


def test_mention_facet_keeps_a_dotted_handle_whole():
    text = "hi @pipe.bsky.social and @pipe"
    facet = mention_facet(text, "@pipe", "did:plc:x")
    assert facet["index"]["byteStart"] == len("hi @pipe.bsky.social and ")
    assert _covered(text, mention_facet(text, "pipe.bsky.social", "d")) == "@pipe.bsky.social"


def test_mention_facet_is_not_found_inside_a_longer_handle():
    with pytest.raises(ValueError):
        mention_facet("hello @pipeline", "pipe", "did:plc:x")


# --- post_url -------------------------------------------------------------------

def test_post_url_uses_the_did_or_a_handle():
    uri = "at://did:plc:abc/app.bsky.feed.post/3kx"
    assert post_url(uri) == "https://bsky.app/profile/did:plc:abc/post/3kx"
    assert post_url(uri, "pipe.test") == "https://bsky.app/profile/pipe.test/post/3kx"


@pytest.mark.parametrize("uri", [
    "https://bsky.app/x", "at://did:plc:abc/app.bsky.feed.like/3kx",
    "at://did:plc:abc/app.bsky.feed.post/", "at://did:plc:abc",
])
def test_post_url_refuses_what_is_not_a_post(uri):
    with pytest.raises(ValueError):
        post_url(uri)
