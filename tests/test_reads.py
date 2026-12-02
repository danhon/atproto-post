"""Reads: the process-wide limiter, the retry rules for reads, and the
methods. Run against both clients (see conftest.py)."""

from __future__ import annotations

import httpx
import pytest

from atproto_post import (AmbiguousWriteError, BlueskyError, RateLimitedError, RateLimiter,
                          shared_read_limiter)
from atproto_post import client as client_module

from .conftest import make_client

pytestmark = pytest.mark.usefixtures("both_clients")

SESSION = {"accessJwt": "jwt-1", "did": "did:plc:abc", "handle": "pipe.test"}
FEED = {"feed": [{"post": {"uri": "at://x/app.bsky.feed.post/1"}}], "cursor": "c2"}


class Clock:
    def __init__(self):
        self.now = 100.0

    def __call__(self) -> float:
        return self.now


@pytest.fixture
def slept(monkeypatch):
    waits: list[float] = []
    monkeypatch.setattr(client_module.time, "sleep", waits.append)
    return waits


def _client(handler, **kwargs):
    kwargs.setdefault("read_limiter", RateLimiter(1000.0))
    return make_client(handler, **kwargs)


class Server:
    def __init__(self, *answers):
        self.answers = list(answers)
        self.requests: list[httpx.Request] = []

    def __call__(self, request: httpx.Request) -> httpx.Response:
        if request.url.path.endswith("createSession"):
            return httpx.Response(200, json=SESSION)
        self.requests.append(request)
        answer = self.answers.pop(0) if len(self.answers) > 1 else self.answers[0]
        if isinstance(answer, Exception):
            raise answer
        return answer


# --- the limiter ----------------------------------------------------------------

def test_the_limiter_spaces_calls_at_its_rate():
    clock = Clock()
    limiter = RateLimiter(4.0, clock=clock)
    assert [limiter.reserve() for _ in range(3)] == [0.0, 0.25, 0.5]
    clock.now += 2.0                     # idle long enough: no wait, no burst credit
    assert limiter.reserve() == 0.0
    assert limiter.reserve() == 0.25


def test_the_limiter_refuses_a_rate_that_is_not_positive():
    with pytest.raises(ValueError):
        RateLimiter(0)


def test_every_client_shares_the_process_limiter_by_default():
    a = make_client(Server(httpx.Response(200)))
    b = make_client(Server(httpx.Response(200)))
    assert a.read_limiter is b.read_limiter is shared_read_limiter()


def test_each_read_waits_its_turn(slept):
    clock = Clock()
    server = Server(httpx.Response(200, json={"did": "did:plc:x", "handle": "x"}))
    client = _client(server, read_limiter=RateLimiter(2.0, clock=clock))
    for _ in range(3):
        client.get_profile("x.test")
    assert slept == [0.5, 1.0]


# --- where reads go, and with what --------------------------------------------------

def test_a_public_read_goes_to_the_appview_without_credentials():
    server = Server(httpx.Response(200, json={"did": "did:plc:x", "handle": "x.test"}))
    client = _client(server)
    assert client.get_profile("x.test")["did"] == "did:plc:x"
    (request,) = server.requests
    assert request.url.host == "public.api.bsky.app"
    assert request.url.path == "/xrpc/app.bsky.actor.getProfile"
    assert "authorization" not in request.headers


def test_the_timeline_goes_to_the_pds_with_the_session_and_pages():
    server = Server(httpx.Response(200, json=FEED))
    client = _client(server)
    page = client.get_timeline(limit=10, cursor="c1")
    assert page.items == FEED["feed"] and page.cursor == "c2"
    (request,) = server.requests
    assert request.url.host == "bsky.social"
    assert request.headers["authorization"] == "Bearer jwt-1"
    assert dict(request.url.params) == {"limit": "10", "cursor": "c1"}


def test_the_last_page_has_no_cursor():
    client = _client(Server(httpx.Response(200, json={"feed": []})))
    assert client.get_author_feed("x.test").cursor is None


def test_list_records_defaults_to_this_account_on_its_pds():
    server = Server(httpx.Response(200, json={"records": [{"uri": "u"}]}))
    client = _client(server)
    page = client.list_records("app.bsky.feed.post", limit=5)
    assert page.items == [{"uri": "u"}]
    (request,) = server.requests
    assert request.url.host == "bsky.social"
    assert request.url.params["repo"] == "did:plc:abc"
    assert "authorization" not in request.headers


def test_get_profiles_sends_each_actor_and_refuses_too_many():
    server = Server(httpx.Response(200, json={"profiles": [{"did": "a"}, {"did": "b"}]}))
    client = _client(server)
    assert [p["did"] for p in client.get_profiles(["a.test", "b.test"])] == ["a", "b"]
    assert server.requests[0].url.params.get_list("actors") == ["a.test", "b.test"]
    with pytest.raises(ValueError):
        client.get_profiles([f"{i}.test" for i in range(26)])
    with pytest.raises(ValueError):
        client.get_profiles([])


# --- failures ---------------------------------------------------------------------

@pytest.mark.parametrize("first", [
    httpx.Response(502), httpx.Response(503), httpx.ConnectError("down"),
    httpx.ReadTimeout("slow"),
])
def test_a_read_is_retried_after_a_5xx_or_transport_error(first, slept):
    server = Server(first, httpx.Response(200, json=FEED))
    assert _client(server).get_author_feed("x.test").cursor == "c2"
    assert len(server.requests) == 2


@pytest.mark.parametrize("answer,kind", [
    (httpx.Response(502), BlueskyError), (httpx.ConnectError("down"), BlueskyError),
])
def test_a_read_that_keeps_failing_raises_a_bluesky_error(answer, kind, slept):
    server = Server(answer)
    with pytest.raises(kind) as info:
        _client(server, max_retries=3).get_author_feed("x.test")
    assert not isinstance(info.value, AmbiguousWriteError)
    assert len(server.requests) == 3


def test_a_bare_429_on_a_read_is_retried_once_then_raised(slept):
    server = Server(httpx.Response(429, json={"error": "RateLimitExceeded"}))
    with pytest.raises(RateLimitedError) as info:
        _client(server).get_profile("x.test")
    assert info.value.retry_after is None
    assert len(server.requests) == 2


def test_a_429_with_retry_after_is_waited_out(slept):
    server = Server(httpx.Response(429, headers={"retry-after": "7"}),
                    httpx.Response(200, json={"did": "d"}))
    assert _client(server).get_profile("x.test") == {"did": "d"}
    assert 7.0 in slept


@pytest.mark.parametrize("expired", [
    httpx.Response(400, json={"error": "ExpiredToken"}), httpx.Response(401),
])
def test_an_expired_session_on_a_read_logs_in_again_once(expired):
    server = Server(expired, httpx.Response(200, json=FEED))
    assert _client(server).get_timeline().cursor == "c2"
    assert len(server.requests) == 2


def test_a_4xx_on_a_read_is_not_retried():
    server = Server(httpx.Response(400, json={"error": "InvalidRequest"}))
    with pytest.raises(BlueskyError) as info:
        _client(server).get_profile("nobody.test")
    assert info.value.status == 400 and info.value.error == "InvalidRequest"
    assert len(server.requests) == 1


@pytest.mark.parametrize("body", [{"nope": 1}, {"feed": "not a list"}])
def test_a_reply_without_its_list_is_a_bluesky_error(body):
    with pytest.raises(BlueskyError):
        _client(Server(httpx.Response(200, json=body))).get_author_feed("x.test")
