"""The call policy, one table for every call (atproto-post#7).

Each row is a call; each column is what one failure, answered once and then
followed by success, does to it. The table is written out here rather than
read from `_core`'s policies, so a change to a policy has to be made in both
places on purpose. Run against both clients (see conftest.py)."""

from __future__ import annotations

import httpx
import pytest

from atproto_post import AmbiguousWriteError, BlueskyError, RateLimitedError, RateLimiter
from atproto_post import client as client_module

from .conftest import make_client

pytestmark = pytest.mark.usefixtures("both_clients")

SESSION = {"accessJwt": "jwt-1", "did": "did:plc:abc", "handle": "pipe.test"}
BLOB = {"$type": "blob", "ref": {"$link": "bafk"}, "mimeType": "image/png", "size": 1}
FEED = {"feed": [], "cursor": None}

# What each endpoint answers when it succeeds.
OK = {
    "createSession": SESSION,
    "createRecord": {"uri": "at://did:plc:abc/app.bsky.feed.post/1", "cid": "c"},
    "uploadBlob": {"blob": BLOB},
    "getRecord": {"value": {"$type": "app.bsky.actor.profile"}, "cid": "c1"},
    "putRecord": {"uri": "at://x", "cid": "c2"},
    "resolveHandle": {"did": "did:plc:other"},
    "getTimeline": FEED,
    "getAuthorFeed": FEED,
}

# The call under test: the endpoint that answers the failure, and how to reach it.
CALLS = {
    "createSession": lambda c: c.login(),
    "createRecord": lambda c: c.post("hi"),
    "uploadBlob": lambda c: c.upload_blob(b"x", "image/png"),
    "getRecord": lambda c: c.update_profile(description="d"),
    "putRecord": lambda c: c.update_profile(description="d"),
    "resolveHandle": lambda c: c.resolve_handle("someone.test"),
    "getTimeline": lambda c: c.get_timeline(),
    "getAuthorFeed": lambda c: c.get_author_feed("someone.test"),
}

FAILURES = {
    "429 Retry-After": lambda: httpx.Response(429, headers={"retry-after": "3"}),
    "5xx": lambda: httpx.Response(503),
    "transport": lambda: httpx.ReadTimeout("slow"),
    "expired": lambda: httpx.Response(400, json={"error": "ExpiredToken"}),
}

# What each failure does: "retry" (asked again, succeeds), "relogin" (logs in
# again, asked again), or the exception it raises. The issue's table, as code.
R, L = "retry", "relogin"
TABLE = {
    #                 429 Retry-After    5xx                  transport            expired
    "createSession": (R,                 R,                   BlueskyError,        BlueskyError),
    "createRecord":  (R,                 AmbiguousWriteError, AmbiguousWriteError, L),
    "uploadBlob":    (R,                 R,                   BlueskyError,        L),
    "getRecord":     (R,                 BlueskyError,        BlueskyError,        L),
    "putRecord":     (R,                 BlueskyError,        BlueskyError,        L),
    "resolveHandle": (RateLimitedError,  BlueskyError,        BlueskyError,        BlueskyError),
    "getTimeline":   (R,                 R,                   R,                   L),
    "getAuthorFeed": (R,                 R,                   R,                   BlueskyError),
}

# Which calls send the session.
AUTHED = {"createRecord", "uploadBlob", "getRecord", "putRecord", "getTimeline"}

# Which calls wait at the read limiter, once per attempt.
LIMITED = {"getTimeline", "getAuthorFeed"}

# How each call names itself in an error.
NAMES = {"getRecord": "getRecord profile", "putRecord": "putRecord profile",
         "getTimeline": "app.bsky.feed.getTimeline",
         "getAuthorFeed": "app.bsky.feed.getAuthorFeed"}


class CountingLimiter(RateLimiter):
    def __init__(self):
        super().__init__(1000.0)
        self.reserved = 0

    def reserve(self) -> float:
        self.reserved += 1
        return 0.0


def _server(target: str, failure):
    """Every endpoint succeeds, except `target`, which first answers `failure`."""
    calls: list[str] = []
    pending = [failure]

    def handler(request: httpx.Request) -> httpx.Response:
        name = request.url.path.rsplit(".", 1)[-1]
        calls.append(name)
        if name == target and pending:
            answer = pending.pop()
            if isinstance(answer, Exception):
                raise answer
            return answer
        return httpx.Response(200, json=OK[name])

    return handler, calls


@pytest.fixture
def slept(monkeypatch):
    waits: list[float] = []
    monkeypatch.setattr(client_module.time, "sleep", waits.append)
    return waits


@pytest.mark.parametrize("failure", list(FAILURES))
@pytest.mark.parametrize("call", list(CALLS))
def test_the_policy_table(call, failure, slept):
    expected = TABLE[call][list(FAILURES).index(failure)]
    handler, calls = _server(call, FAILURES[failure]())
    limiter = CountingLimiter()
    client = make_client(handler, read_limiter=limiter)
    if call in AUTHED:
        client.login()      # so every createSession below is a re-login
        calls.clear()

    if isinstance(expected, type):
        with pytest.raises(expected) as info:
            CALLS[call](client)
        # Exactly the class: a plain BlueskyError is not an ambiguous one.
        assert type(info.value) is expected
        assert str(info.value).startswith(NAMES.get(call, call) + " ")
        assert calls.count(call) == 1, calls
    else:
        CALLS[call](client)
        assert calls.count(call) == 2, calls
        if call != "createSession":
            assert calls.count("createSession") == (expected == L), calls
        if failure == "429 Retry-After":
            assert 3.0 in slept
    assert limiter.reserved == (calls.count(call) if call in LIMITED else 0)
