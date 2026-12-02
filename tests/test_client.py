"""Client tests. No network: every request is served by a fake transport."""

from __future__ import annotations

import json

import httpx
import pytest

from atproto_post import (AmbiguousWriteError, BlueskyClient, BlueskyError, PostRef,
                         PostResult, RateLimitedError, blob_cid)
from atproto_post import client as client_module

from .conftest import make_client

SESSION = {"accessJwt": "jwt-1", "refreshJwt": "r", "did": "did:plc:abc", "handle": "pipe.test"}
CREATED = {"uri": "at://did:plc:abc/app.bsky.feed.post/1", "cid": "cid1"}


@pytest.fixture(autouse=True)
def no_sleep(monkeypatch):
    monkeypatch.setattr(client_module.time, "sleep", lambda s: None)


pytestmark = pytest.mark.usefixtures("both_clients")


def _client(handler, **kwargs) -> BlueskyClient:
    return make_client(handler, **kwargs)


def _router(create_responses):
    calls = []
    responses = iter(create_responses)

    def handler(request: httpx.Request) -> httpx.Response:
        calls.append(request.url.path.rsplit(".", 1)[-1])
        if request.url.path.endswith("createSession"):
            return httpx.Response(200, json=SESSION)
        r = next(responses)
        if isinstance(r, Exception):
            raise r
        return r

    return handler, calls


def test_post_with_facets():
    seen = {}

    def handler(request):
        if request.url.path.endswith("createSession"):
            return httpx.Response(200, json=SESSION)
        seen.update(json.loads(request.content))
        return httpx.Response(200, json=CREATED)

    facets = [{"index": {"byteStart": 0, "byteEnd": 1}, "features": []}]
    result = _client(handler).post("hi", facets)
    assert result.uri == CREATED["uri"]
    assert seen["repo"] == "did:plc:abc"
    assert seen["record"]["facets"] == facets
    assert seen["record"]["langs"] == ["en-US"]


def test_429_is_retried():
    handler, calls = _router([httpx.Response(429, headers={"retry-after": "1"}),
                              httpx.Response(200, json=CREATED)])
    _client(handler).post("hi")
    assert calls.count("createRecord") == 2


def test_5xx_on_write_is_ambiguous_and_not_retried():
    handler, calls = _router([httpx.Response(502), httpx.Response(200, json=CREATED)])
    with pytest.raises(AmbiguousWriteError):
        _client(handler).post("hi")
    assert calls.count("createRecord") == 1


def test_transport_error_on_write_is_ambiguous():
    handler, _ = _router([httpx.ReadTimeout("slow")])
    with pytest.raises(AmbiguousWriteError):
        _client(handler).post("hi")


def test_2xx_without_uri_is_ambiguous():
    handler, _ = _router([httpx.Response(200, text="not json")])
    with pytest.raises(AmbiguousWriteError):
        _client(handler).post("hi")


def test_4xx_is_a_definite_failure():
    handler, _ = _router([httpx.Response(400, json={"error": "InvalidRequest"})])
    with pytest.raises(BlueskyError) as exc:
        _client(handler).post("hi")
    assert not isinstance(exc.value, AmbiguousWriteError)


@pytest.mark.parametrize("expired", [
    httpx.Response(400, json={"error": "ExpiredToken"}),
    httpx.Response(401, json={"error": "AuthRequired"}),
])
def test_expired_token_relogs_and_retries_once(expired):
    handler, calls = _router([expired, httpx.Response(200, json=CREATED)])
    _client(handler).post("hi")
    assert calls == ["createSession", "createRecord", "createSession", "createRecord"]


def test_login_5xx_is_retried():
    attempts = []

    def handler(request):
        attempts.append(1)
        if len(attempts) == 1:
            return httpx.Response(503)
        return httpx.Response(200, json=SESSION)

    client = _client(handler)
    client.login()
    assert client.did == "did:plc:abc"
    assert len(attempts) == 2


# --- from Profane Town Crier's tests -----------------------------------------


def test_a_write_is_still_retried_on_429():
    """429 means the request was rejected outright, so nothing was written."""
    handler, calls = _router([httpx.Response(429), httpx.Response(200, json=CREATED)])
    assert _client(handler, max_retries=4).post("hello").cid == "cid1"
    assert calls.count("createRecord") == 2


def test_bad_credentials_are_not_retried():
    attempts = []

    def handler(request):
        attempts.append(1)
        return httpx.Response(401, json={"error": "AuthenticationRequired"})

    with pytest.raises(BlueskyError, match="createSession"):
        _client(handler).login()
    # A dead app password will not fix itself by being asked four times.
    assert len(attempts) == 1


def test_post_logs_in_only_once_across_calls():
    handler, calls = _router([httpx.Response(200, json=CREATED), httpx.Response(200, json=CREATED)])
    client = _client(handler)
    client.post("one")
    client.post("two")
    assert calls.count("createSession") == 1


def test_401_on_write_is_treated_as_an_expired_session():
    handler, calls = _router([httpx.Response(401), httpx.Response(200, json=CREATED)])
    assert _client(handler).post("hi").uri == CREATED["uri"]
    assert calls.count("createSession") == 2


# --- new in the library -------------------------------------------------------


def test_langs_are_written_to_the_record():
    seen = {}

    def handler(request):
        if request.url.path.endswith("createSession"):
            return httpx.Response(200, json=SESSION)
        seen.update(json.loads(request.content))
        return httpx.Response(200, json=CREATED)

    _client(handler, langs=["en-GB"]).post("It's three o'clock.")
    assert seen["record"]["langs"] == ["en-GB"]
    assert seen["record"]["$type"] == "app.bsky.feed.post"
    assert seen["collection"] == "app.bsky.feed.post"


def test_langs_is_required():
    with pytest.raises(TypeError):
        BlueskyClient("https://bsky.social", "pipe.test", "app-pass")


def test_context_manager_closes_the_http_client():
    http = httpx.Client(transport=httpx.MockTransport(lambda r: httpx.Response(200)))
    with BlueskyClient("https://bsky.social", "u", "p", langs=["en"], client=http):
        assert not http.is_closed
    assert http.is_closed


# --- set_avatar (from bigpipebot's tests/test_avatar.py) ----------------------

BLOB = {"$type": "blob", "ref": {"$link": "bafk"}, "mimeType": "image/png", "size": 9}


def _profile_handler(get_response):
    seen = {}

    def handler(request):
        method = request.url.path.rsplit("/", 1)[-1]
        if method.endswith("createSession"):
            return httpx.Response(200, json=SESSION)
        if method.endswith("uploadBlob"):
            seen["upload_type"] = request.headers["content-type"]
            return httpx.Response(200, json={"blob": BLOB})
        if method.endswith("getRecord"):
            return get_response
        if method.endswith("putRecord"):
            seen["put"] = json.loads(request.content)
            return httpx.Response(200, json={"uri": "at://x", "cid": "c2"})
        raise AssertionError(method)

    return handler, seen


def test_set_avatar_keeps_the_rest_of_the_profile():
    existing = {"$type": "app.bsky.actor.profile", "displayName": "Big Pipe",
                "description": "bio", "avatar": {"old": True}}
    handler, seen = _profile_handler(httpx.Response(200, json={"value": existing, "cid": "c1"}))
    _client(handler).set_avatar(b"png")
    put = seen["put"]
    assert seen["upload_type"] == "image/png"
    assert put["rkey"] == "self" and put["swapRecord"] == "c1"
    assert put["record"]["displayName"] == "Big Pipe"
    assert put["record"]["description"] == "bio"
    assert put["record"]["avatar"] == BLOB


def test_set_avatar_creates_a_missing_profile():
    handler, seen = _profile_handler(httpx.Response(400, json={"error": "RecordNotFound"}))
    _client(handler).set_avatar(b"png")
    assert "swapRecord" not in seen["put"]
    assert seen["put"]["record"]["avatar"] == BLOB


def test_set_avatar_refusal_raises():
    handler, _ = _profile_handler(httpx.Response(500))
    with pytest.raises(BlueskyError):
        _client(handler).set_avatar(b"png")


# --- update_profile (v0.4.0, for the criers' third instance) -----------------

EXISTING_PROFILE = {"$type": "app.bsky.actor.profile", "displayName": "Old Name",
                    "description": "old bio", "avatar": {"old": True}}


def test_update_profile_changes_only_the_named_fields():
    handler, seen = _profile_handler(
        httpx.Response(200, json={"value": EXISTING_PROFILE, "cid": "c1"}))
    _client(handler).update_profile(display_name="New Name")
    put = seen["put"]
    assert put["swapRecord"] == "c1"
    assert put["record"]["displayName"] == "New Name"
    assert put["record"]["description"] == "old bio"
    assert put["record"]["avatar"] == {"old": True}
    assert "upload_type" not in seen, "a text change must not upload a picture"


def test_update_profile_creates_a_missing_profile():
    handler, seen = _profile_handler(
        httpx.Response(400, json={"error": "RecordNotFound"}))
    _client(handler).update_profile(display_name="The Crier", description="a bio")
    assert "swapRecord" not in seen["put"]
    assert seen["put"]["record"] == {"$type": "app.bsky.actor.profile",
                                     "displayName": "The Crier", "description": "a bio"}


def test_update_profile_clears_a_field_with_an_empty_string():
    handler, seen = _profile_handler(
        httpx.Response(200, json={"value": EXISTING_PROFILE, "cid": "c1"}))
    _client(handler).update_profile(description="")
    assert seen["put"]["record"]["description"] == ""
    assert seen["put"]["record"]["displayName"] == "Old Name"


def test_update_profile_with_an_avatar_keeps_the_bio():
    handler, seen = _profile_handler(
        httpx.Response(200, json={"value": EXISTING_PROFILE, "cid": "c1"}))
    _client(handler).update_profile(avatar=b"pngbytes")
    assert seen["upload_type"] == "image/png"
    assert seen["put"]["record"]["avatar"] == BLOB
    assert seen["put"]["record"]["description"] == "old bio"


def test_update_profile_refuses_a_profile_that_moved_underneath_it():
    """`swapRecord` turns a concurrent hand edit into a refusal, not a lost
    change: nothing is written and the caller can read the record afresh."""
    seen = {}

    def handler(request):
        method = request.url.path.rsplit("/", 1)[-1]
        if method.endswith("createSession"):
            return httpx.Response(200, json=SESSION)
        if method.endswith("getRecord"):
            return httpx.Response(200, json={"value": EXISTING_PROFILE, "cid": "c1"})
        if method.endswith("putRecord"):
            seen["swap"] = json.loads(request.content)["swapRecord"]
            return httpx.Response(400, json={"error": "InvalidSwap"})
        raise AssertionError(method)

    with pytest.raises(BlueskyError) as raised:
        _client(handler).update_profile(description="new bio")
    assert seen["swap"] == "c1"
    assert raised.value.status == 400


def test_update_profile_refuses_a_profile_it_cannot_read():
    handler, _ = _profile_handler(httpx.Response(200, json={"value": 42}))
    with pytest.raises(BlueskyError):
        _client(handler).update_profile(display_name="x")


def test_update_profile_needs_a_field_and_then_touches_nothing():
    def handler(request):
        raise AssertionError("no request expected")

    with pytest.raises(ValueError):
        _client(handler).update_profile()


# --- upload_blob and embeds (v0.2.0, for BlueBirdNET) -------------------------


def _blob_handler(responses):
    seen = []
    responses = iter(responses)

    def handler(request):
        if request.url.path.endswith("createSession"):
            return httpx.Response(200, json=SESSION)
        assert request.url.path.endswith("uploadBlob")
        seen.append((request.headers["content-type"], request.content,
                     request.headers["authorization"]))
        return next(responses)

    return handler, seen


def test_upload_blob_returns_the_blob():
    handler, seen = _blob_handler([httpx.Response(200, json={"blob": BLOB})])
    assert _client(handler).upload_blob(b"jpegbytes", "image/jpeg; charset=binary") == BLOB
    assert seen == [("image/jpeg", b"jpegbytes", "Bearer jwt-1")]


def test_upload_blob_retries_429_and_5xx():
    """A blob is content-addressed and unreferenced until a record uses it, so
    uploading it twice is harmless: unlike createRecord, 5xx is retried."""
    handler, seen = _blob_handler([httpx.Response(429), httpx.Response(502),
                                   httpx.Response(200, json={"blob": BLOB})])
    assert _client(handler).upload_blob(b"x", "image/png") == BLOB
    assert len(seen) == 3


def test_upload_blob_relogs_on_expired_token():
    handler, seen = _blob_handler([httpx.Response(400, json={"error": "ExpiredToken"}),
                                   httpx.Response(200, json={"blob": BLOB})])
    assert _client(handler).upload_blob(b"x", "image/png") == BLOB
    assert len(seen) == 2


def test_upload_blob_refusal_and_transport_error_raise_blueskyerror():
    handler, _ = _blob_handler([httpx.Response(413, json={"error": "BlobTooLarge"})])
    with pytest.raises(BlueskyError):
        _client(handler).upload_blob(b"x", "image/png")

    def boom(request):
        if request.url.path.endswith("createSession"):
            return httpx.Response(200, json=SESSION)
        raise httpx.ConnectError("down")

    with pytest.raises(BlueskyError):
        _client(boom).upload_blob(b"x", "image/png")


def test_post_with_embed():
    seen = {}

    def handler(request):
        if request.url.path.endswith("createSession"):
            return httpx.Response(200, json=SESSION)
        seen.update(json.loads(request.content))
        return httpx.Response(200, json=CREATED)

    embed = {"$type": "app.bsky.embed.images", "images": [{"alt": "a bird", "image": BLOB}]}
    _client(handler).post("Anna's Hummingbird", embed=embed)
    assert seen["record"]["embed"] == embed


def test_post_without_embed_has_no_embed_key():
    seen = {}

    def handler(request):
        if request.url.path.endswith("createSession"):
            return httpx.Response(200, json=SESSION)
        seen.update(json.loads(request.content))
        return httpx.Response(200, json=CREATED)

    _client(handler).post("hi")
    assert "embed" not in seen["record"]


# --- login failures never escape as anything but BlueskyError ----------------
# (v0.2.1) Nothing is written by createSession, so every login failure is a
# definite one: the caller's "refused, try again next tick" branch.

def _login_fails_with(exc_or_response):
    calls = []

    def handler(request):
        calls.append(request.url.path.rsplit(".", 1)[-1])
        if request.url.path.endswith("createSession"):
            if isinstance(exc_or_response, Exception):
                raise exc_or_response
            return exc_or_response
        return httpx.Response(200, json=CREATED)

    return handler, calls


def test_login_transport_error_is_a_blueskyerror_not_ambiguous():
    handler, _ = _login_fails_with(httpx.ConnectError("dns"))
    with pytest.raises(BlueskyError) as info:
        _client(handler).login()
    assert not isinstance(info.value, AmbiguousWriteError)


def test_post_whose_login_has_a_transport_error_wrote_nothing():
    handler, calls = _login_fails_with(httpx.ReadTimeout("slow"))
    with pytest.raises(BlueskyError) as info:
        _client(handler).post("hi")
    assert not isinstance(info.value, AmbiguousWriteError)
    assert "createRecord" not in calls


def test_relogin_after_expiry_with_a_transport_error_is_a_blueskyerror():
    state = {"logins": 0}

    def handler(request):
        if request.url.path.endswith("createSession"):
            state["logins"] += 1
            if state["logins"] > 1:
                raise httpx.ConnectError("dns")
            return httpx.Response(200, json=SESSION)
        return httpx.Response(400, json={"error": "ExpiredToken"})

    with pytest.raises(BlueskyError) as info:
        _client(handler).post("hi")
    assert not isinstance(info.value, AmbiguousWriteError)


@pytest.mark.parametrize("response", [
    httpx.Response(200, json={"did": "did:plc:abc"}),    # no accessJwt
    httpx.Response(200, content=b"<html>proxy</html>"),  # not JSON
    httpx.Response(200, json=["a", "list"]),             # not an object
])
def test_malformed_login_reply_is_a_blueskyerror(response):
    handler, _ = _login_fails_with(response)
    with pytest.raises(BlueskyError):
        _client(handler).login()


def test_retry_after_wait_is_capped(monkeypatch):
    slept = []
    monkeypatch.setattr(client_module.time, "sleep", slept.append)
    handler, _ = _router([httpx.Response(429, headers={"retry-after": "86400"}),
                          httpx.Response(200, json=CREATED)])
    _client(handler).post("hi")
    assert slept and max(slept) <= client_module.MAX_RETRY_WAIT_SECONDS


def test_expired_check_survives_a_non_object_body():
    def handler(request):
        if request.url.path.endswith("createSession"):
            return httpx.Response(200, json=SESSION)
        return httpx.Response(400, json=["odd"])

    with pytest.raises(BlueskyError):
        _client(handler).post("hi")


def test_set_avatar_with_an_unreadable_profile_is_a_blueskyerror():
    handler, seen = _profile_handler(httpx.Response(200, content=b"<html>"))
    with pytest.raises(BlueskyError):
        _client(handler).set_avatar(b"png")
    assert "put" not in seen


# --- 429s: a bare one is retried once, then raised as RateLimitedError -------
# (v0.3.0) bsky.social's uploadBlob cap answered 429 with no Retry-After, and
# RateLimit-* headers describing a different (general) budget. Seconds-scale
# backoff into a cap that lifts in hours only kept the bot pressed against it.

def test_a_bare_429_is_retried_once_then_raised():
    handler, calls = _router([httpx.Response(429), httpx.Response(429),
                              httpx.Response(200, json=CREATED)])
    with pytest.raises(RateLimitedError) as info:
        _client(handler, max_retries=4).post("hi")
    err = info.value
    assert isinstance(err, BlueskyError) and not isinstance(err, AmbiguousWriteError)
    assert err.status == 429 and err.retry_after is None
    assert calls.count("createRecord") == 2


def test_a_bare_429_ignores_ratelimit_reset(monkeypatch):
    """On the live 429, RateLimit-Reset described the general budget, not the
    limit that was hit; waiting for it would be a guess presented as a fact."""
    slept = []
    monkeypatch.setattr(client_module.time, "sleep", slept.append)
    reset = {"ratelimit-reset": "9999999999", "ratelimit-remaining": "2999",
             "ratelimit-policy": "3000;w=300"}
    handler, _ = _router([httpx.Response(429, headers=reset), httpx.Response(429, headers=reset)])
    with pytest.raises(RateLimitedError):
        _client(handler).post("hi")
    assert slept == [1.0]


def test_a_429_with_retry_after_is_honoured_until_retries_run_out():
    handler, calls = _router([httpx.Response(429, headers={"retry-after": "2"})] * 4)
    with pytest.raises(RateLimitedError) as info:
        _client(handler, max_retries=4).post("hi")
    assert info.value.retry_after == 2.0
    assert calls.count("createRecord") == 4


def test_upload_blob_bare_429_is_rate_limited():
    handler, seen = _blob_handler([httpx.Response(429, json={"error": "RateLimitExceeded"})] * 3)
    with pytest.raises(RateLimitedError) as info:
        _client(handler).upload_blob(b"x", "image/png")
    assert info.value.status == 429
    assert len(seen) == 2


def test_login_bare_429_is_rate_limited():
    calls = []

    def handler(request):
        calls.append(1)
        return httpx.Response(429)

    with pytest.raises(RateLimitedError):
        _client(handler).login()
    assert len(calls) == 2


def test_set_avatar_429_is_rate_limited():
    handler, _ = _profile_handler(httpx.Response(429))
    with pytest.raises(RateLimitedError):
        _client(handler).set_avatar(b"png")


def test_a_profile_429_with_retry_after_is_waited_out(monkeypatch):
    """Before atproto-post#7 the profile calls raised every 429 at once, Retry-After or not."""
    slept = []
    monkeypatch.setattr(client_module.time, "sleep", slept.append)
    answers = [httpx.Response(429, headers={"retry-after": "5"}),
               httpx.Response(200, json={"value": EXISTING_PROFILE, "cid": "c1"})]
    handler, seen = _profile_handler(None)

    def first_429(request):
        if request.url.path.endswith("getRecord"):
            return answers.pop(0)
        return handler(request)

    assert _client(first_429).update_profile(description="new bio") is True
    assert 5.0 in slept
    assert seen["put"]["record"]["description"] == "new bio"


# --- the status code is on the exception, not only in its message -----------

def test_status_is_exposed_on_errors():
    handler, _ = _router([httpx.Response(400, json={"error": "InvalidRequest"})])
    with pytest.raises(BlueskyError) as info:
        _client(handler).post("hi")
    assert info.value.status == 400

    handler, _ = _router([httpx.Response(502)])
    with pytest.raises(AmbiguousWriteError) as info:
        _client(handler).post("hi")
    assert info.value.status == 502

    handler, _ = _router([httpx.ReadTimeout("slow")])
    with pytest.raises(AmbiguousWriteError) as info:
        _client(handler).post("hi")
    assert info.value.status is None


def test_errors_still_construct_from_a_message_alone():
    """Apps' tests raise these with just a message."""
    assert BlueskyError("x").status is None
    assert AmbiguousWriteError("x").status is None
    assert RateLimitedError("x").retry_after is None


# --- blob_cid ---------------------------------------------------------------

def test_blob_cid_of_empty_bytes_is_the_known_raw_sha256_cid():
    assert blob_cid(b"") == "bafkreihdwdcefgh4dqkjv67uzcmw7ojee6xedzdetojuzjevtenxquvyku"


def test_blob_cid_shape():
    cid = blob_cid(b"a bird")
    assert cid.startswith("bafkrei") and cid == cid.lower() and len(cid) == 59
    assert blob_cid(b"a bird") == cid != blob_cid(b"a bird!")


# --- replies ----------------------------------------------------------------

def _capture_client(resolve_did="did:plc:target"):
    """A client whose createRecord payloads are captured, and which answers
    resolveHandle with `resolve_did` (counting the lookups)."""
    seen: list[dict] = []
    lookups: list[str] = []

    def handler(request):
        path = request.url.path
        if path.endswith("createSession"):
            return httpx.Response(200, json=SESSION)
        if path.endswith("resolveHandle"):
            lookups.append(request.url.params["handle"])
            return httpx.Response(200, json={"did": resolve_did})
        seen.append(json.loads(request.content))
        return httpx.Response(200, json=CREATED)

    return _client(handler), seen, lookups


def test_reply_to_a_top_level_post_roots_at_the_parent():
    client, seen, _ = _capture_client()
    parent = PostResult(uri="at://did:plc:abc/app.bsky.feed.post/root", cid="cid0")
    client.reply_to(parent, "another bridge here")
    reply = seen[0]["record"]["reply"]
    expected = {"$type": "com.atproto.repo.strongRef", "uri": parent.uri, "cid": "cid0"}
    assert reply["root"] == expected
    assert reply["parent"] == expected


def test_reply_to_a_reply_keeps_the_thread_root():
    client, seen, _ = _capture_client()
    root = PostRef(uri="at://did:plc:abc/app.bsky.feed.post/1", cid="cid1")
    parent = PostRef(uri="at://did:plc:abc/app.bsky.feed.post/2", cid="cid2")
    client.reply_to(parent, "hi", root=root)
    reply = seen[0]["record"]["reply"]
    assert reply["root"]["uri"] == root.uri and reply["root"]["cid"] == "cid1"
    assert reply["parent"]["uri"] == parent.uri and reply["parent"]["cid"] == "cid2"


def test_a_reply_without_a_cid_is_refused_before_any_request():
    calls = []

    def handler(request):  # pragma: no cover - must never run
        calls.append(request)
        return httpx.Response(500)

    client = _client(handler)
    with pytest.raises(ValueError):
        client.reply_to(PostResult(uri="at://x", cid=None), "hi")
    assert calls == []


def test_post_rejects_a_raw_tuple_as_a_reply():
    client, _, _ = _capture_client()
    with pytest.raises(TypeError):
        client.post("hi", reply=("a", "b"))


def test_a_post_without_a_reply_has_no_reply_field():
    client, seen, _ = _capture_client()
    client.post("hi")
    assert "reply" not in seen[0]["record"]


# --- mentions ---------------------------------------------------------------

def test_mention_offsets_are_utf8_bytes():
    client, _, _ = _capture_client()
    text = "oooh — @bnsf51, mind the gap"
    facet = client.mention(text, "bnsf51")
    start = text.index("@bnsf51")
    assert facet["index"]["byteStart"] == len(text[:start].encode("utf-8"))
    assert facet["index"]["byteEnd"] == len(text[:start + len("@bnsf51")].encode("utf-8"))
    # The em dash is three bytes: a character-based offset would be short.
    assert facet["index"]["byteStart"] == start + 2
    assert facet["features"] == [
        {"$type": "app.bsky.richtext.facet#mention", "did": "did:plc:target"}]


def test_mention_accepts_the_at_sign_already_in_the_handle():
    client, _, _ = _capture_client()
    facet = client.mention("look, @bnsf51", "@bnsf51")
    assert facet["index"]["byteStart"] == 6


def test_a_handle_is_resolved_once_per_client():
    client, _, lookups = _capture_client()
    facets = client.mentions("a @bnsf51 and b @bnsf51", "bnsf51", "bnsf51")
    assert lookups == ["bnsf51"]
    # The second mention marks the second @bnsf51, not the first again.
    assert [f["index"]["byteStart"] for f in facets] == [2, 16]


def test_mention_refuses_text_that_does_not_contain_it():
    called = []
    client = _client(lambda r: called.append(r) or httpx.Response(500))
    with pytest.raises(ValueError):
        client.mention("nothing here", "bnsf51")
    assert called == []


def test_mention_shows_a_short_token_and_resolves_the_full_handle():
    client, _, lookups = _capture_client()
    text = "over to you, @bnsf51"
    facet = client.mention(text, "bnsf51", handle="bnsf51.example.com")
    assert lookups == ["bnsf51.example.com"]
    i = facet["index"]
    assert text.encode()[i["byteStart"]:i["byteEnd"]] == b"@bnsf51"
    assert facet["features"][0]["did"] == "did:plc:target"


def test_users_did_is_resolved_from_the_pds():
    client, _, lookups = _capture_client("did:plc:resolved")
    assert client.resolve_handle("bnsf51") == "did:plc:resolved"
    assert lookups == ["bnsf51"]


def test_an_unknown_handle_is_a_bluesky_error():
    def handler(request):
        if request.url.path.endswith("createSession"):
            return httpx.Response(200, json=SESSION)
        return httpx.Response(400, json={"error": "InvalidRequest",
                                         "message": "Unable to resolve handle"})

    with pytest.raises(BlueskyError) as info:
        _client(handler).resolve_handle("nobody.test")
    assert info.value.status == 400


# --- error messages carry no response body (v0.6.0, LOG-2) ---------------------

MARKER = "BODY-MUST-NOT-BE-LOGGED"


def _body(error: str | None = "InvalidRequest") -> dict:
    body = {"message": f"{MARKER} with ?handle=x&secret=y"}
    if error is not None:
        body["error"] = error
    return body


def _always(path_suffix: str, response: httpx.Response | Exception):
    """A server whose `path_suffix` call answers `response`; the rest succeed."""
    def handler(request):
        path = request.url.path
        if path.endswith(path_suffix):
            if isinstance(response, Exception):
                raise response
            return response
        if path.endswith("createSession"):
            return httpx.Response(200, json=SESSION)
        if path.endswith("getRecord"):
            return httpx.Response(200, json={"value": {"$type": "app.bsky.actor.profile"},
                                             "cid": "c"})
        if path.endswith("uploadBlob"):
            return httpx.Response(200, json={"blob": {"$type": "blob"}})
        return httpx.Response(200, json=CREATED)
    return handler


CALLS = {
    "createSession": lambda c: c.login(),
    "createRecord": lambda c: c.post("hi"),
    "uploadBlob": lambda c: c.upload_blob(b"x", "image/png"),
    "resolveHandle": lambda c: c.resolve_handle("someone.test"),
    "getRecord": lambda c: c.update_profile(description="d"),
    "putRecord": lambda c: c.update_profile(description="d"),
}

RESPONSES = {
    "400": lambda: httpx.Response(400, json=_body()),
    "500": lambda: httpx.Response(500, json=_body("InternalServerError")),
    "429": lambda: httpx.Response(429, json=_body("RateLimitExceeded")),
    "2xx without the field": lambda: httpx.Response(200, json=_body(None)),
    "not json": lambda: httpx.Response(502, text=f"<html>{MARKER}</html>"),
    "transport": lambda: httpx.ConnectError(f"{MARKER} https://bsky.social/?q=1"),
}


@pytest.mark.parametrize("call", sorted(CALLS))
@pytest.mark.parametrize("kind", sorted(RESPONSES))
def test_no_error_message_carries_the_body(call, kind):
    if call == "putRecord" and kind == "2xx without the field":
        pytest.skip("putRecord's reply is not read")
    client = _client(_always(call, RESPONSES[kind]()))
    with pytest.raises(BlueskyError) as info:
        CALLS[call](client)
    assert MARKER not in str(info.value)
    assert MARKER not in repr(info.value)
    assert "?" not in str(info.value)


def test_the_message_names_the_call_status_and_error():
    client = _client(_always("createRecord", httpx.Response(500, json=_body("InternalServerError"))))
    with pytest.raises(AmbiguousWriteError) as info:
        client.post("hi")
    assert str(info.value) == "createRecord HTTP 500 (InternalServerError)"
    assert info.value.status == 500
    assert info.value.error == "InternalServerError"


def test_a_transport_error_is_named_by_type_and_chained():
    cause = httpx.ReadTimeout(MARKER)
    client = _client(_always("createRecord", cause))
    with pytest.raises(AmbiguousWriteError) as info:
        client.post("hi")
    assert str(info.value) == "createRecord transport error (ReadTimeout)"
    assert info.value.__cause__ is cause
    assert info.value.error is None


def test_an_error_name_that_is_not_an_identifier_is_dropped():
    weird = httpx.Response(400, json={"error": f"{MARKER} <script>", "message": "m"})
    client = _client(_always("createRecord", weird))
    with pytest.raises(BlueskyError) as info:
        client.post("hi")
    assert str(info.value) == "createRecord HTTP 400"
    assert info.value.error is None


def test_rate_limited_error_carries_the_error_name():
    client = _client(_always("uploadBlob", httpx.Response(429, json=_body("RateLimitExceeded"))))
    with pytest.raises(RateLimitedError) as info:
        client.upload_blob(b"x", "image/png")
    assert info.value.error == "RateLimitExceeded"
    assert info.value.retry_after is None
