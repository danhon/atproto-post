"""Text helpers for posts: length in graphemes, and facets.

Pure functions, no network, so the sync and async clients share them.

A facet's `index` is a range of **UTF-8 bytes**, not characters: an em dash is
three bytes, an accented letter two. Every helper here takes character
positions from Python and converts them, so callers never count bytes.
"""

from __future__ import annotations

import re

import regex

# Bluesky's limit on a post's text, in graphemes (what a reader sees as one
# character: a flag or an emoji with a skin tone is one, however many code
# points it takes).
MAX_GRAPHEMES = 300

LINK_FEATURE = "app.bsky.richtext.facet#link"
MENTION_FEATURE = "app.bsky.richtext.facet#mention"
TAG_FEATURE = "app.bsky.richtext.facet#tag"

_GRAPHEME = regex.compile(r"\X")

# A URL in running text. Trailing punctuation that ends the sentence is
# trimmed afterwards, and a closing bracket only kept if it has a partner
# inside the URL (Wikipedia's `..._(disambiguation)`).
_URL = re.compile(r"https?://[^\s<>\"'`]+")
_TRAILING = ".,;:!?'\""


def graphemes(text: str) -> int:
    """How many graphemes `text` has: what Bluesky counts against the limit.

    `len()` counts code points, which overcounts emoji and combined accents,
    so a post that fits can look too long, and a check written with `len()`
    is only an upper bound."""
    return len(_GRAPHEME.findall(text))


def fits(text: str, limit: int = MAX_GRAPHEMES) -> bool:
    """Whether `text` is within `limit` graphemes (default: a post's 300)."""
    return graphemes(text) <= limit


def byte_index(text: str, start: int, end: int) -> dict:
    """A facet `index` for characters `start:end` of `text`, in UTF-8 bytes."""
    if not 0 <= start < end <= len(text):
        raise ValueError(f"range {start}:{end} is not inside the text")
    return {"byteStart": len(text[:start].encode("utf-8")),
            "byteEnd": len(text[:end].encode("utf-8"))}


def _facet(text: str, start: int, end: int, feature: dict) -> dict:
    return {"index": byte_index(text, start, end), "features": [feature]}


def link(text: str, needle: str, uri: str, *, after: int = 0) -> dict:
    """A link facet over the first `needle` in `text` at or after character
    `after`, pointing at `uri`. The text shows `needle`, not the URL: a
    footer's "About me", or a vessel's name.

    Raises `ValueError` when the needle isn't there: a bug in the caller, not
    something to post around."""
    if not needle:
        raise ValueError("a link needs some text to sit on")
    start = text.find(needle, after)
    if start < 0:
        raise ValueError(f"{needle!r} is not in the text")
    return _facet(text, start, start + len(needle), {"$type": LINK_FEATURE, "uri": uri})


def _trim_url(url: str) -> str:
    while url:
        if url[-1] in _TRAILING:
            url = url[:-1]
        elif url[-1] == ")" and url.count(")") > url.count("("):
            url = url[:-1]
        elif url[-1] == "]" and url.count("]") > url.count("["):
            url = url[:-1]
        else:
            break
    return url


def links_in(text: str, targets: dict[str, str] | None = None) -> list[dict]:
    """A link facet for each `http(s)://` URL written in `text`, in order.

    Bluesky doesn't link a URL in the text by itself: without a facet it is
    plain text in most clients. `targets` maps a URL as written to the one
    the facet points at, so tracking parameters can live in the facet and
    stay out of the text."""
    targets = targets or {}
    facets = []
    for match in _URL.finditer(text):
        url = _trim_url(match.group())
        if "://" not in url or url.endswith("://"):
            continue
        start = match.start()
        facets.append(_facet(text, start, start + len(url),
                             {"$type": LINK_FEATURE, "uri": targets.get(url, url)}))
    return facets


def _token(text: str, needle: str, after: int = 0) -> int:
    """Where `needle` (an `@mention` or `#tag`) stands as a whole token.

    Not inside a longer word (`@pipe` isn't found in `@pipeline`), and a dot
    after it ends a sentence only if no word follows (`@a.bsky.social` is
    one handle)."""
    pattern = regex.compile(rf"(?<![\w@#]){regex.escape(needle)}(?![\w-]|\.\w)")
    match = pattern.search(text, after)
    if match is None:
        raise ValueError(f"{needle!r} is not in the text as a whole word")
    return match.start()


def tag(text: str, name: str) -> dict:
    """A hashtag facet over `#name` in `text`. `name` may carry the `#`."""
    name = name.lstrip("#")
    if not name or any(c.isspace() for c in name):
        raise ValueError(f"{name!r} is not a hashtag")
    start = _token(text, f"#{name}")
    return _facet(text, start, start + 1 + len(name), {"$type": TAG_FEATURE, "tag": name})


def mention_facet(text: str, token: str, did: str, *, after: int = 0) -> dict:
    """A mention facet over the first `@token` in `text` at or after
    character `after`, carrying `did`.

    The DID is what makes it a mention; the token is only what readers see.
    Use `BlueskyClient.mention` to resolve the DID."""
    needle = token if token.startswith("@") else f"@{token}"
    start = _token(text, needle, after)
    return _facet(text, start, start + len(needle), {"$type": MENTION_FEATURE, "did": did})


def post_url(uri: str, handle: str | None = None) -> str:
    """The bsky.app address of the post at `uri` (`at://did/app.bsky.feed.post/rkey`).

    With `handle`, the URL reads better but breaks if the handle changes;
    without, it uses the DID and lasts."""
    prefix = "at://"
    parts = uri[len(prefix):].split("/") if uri.startswith(prefix) else []
    if len(parts) != 3 or parts[1] != "app.bsky.feed.post" or not all(parts):
        raise ValueError(f"{uri!r} is not a post's at-uri")
    return f"https://bsky.app/profile/{handle or parts[0]}/post/{parts[2]}"
