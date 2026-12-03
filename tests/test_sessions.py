import asyncio

import httpx
import pytest

from atproto_post import AsyncBlueskyClient, BlueskyClient, BlueskyError


PDS = "https://example.invalid"
HANDLE = "test.example"
DID = "did:plc:test"
IDENTITY = {"handle": HANDLE, "did": DID}
INITIAL = {**IDENTITY, "accessJwt": "old-access", "refreshJwt": "old-refresh"}
ROTATED = {**IDENTITY, "accessJwt": "new-access", "refreshJwt": "new-refresh"}


def run_login(handler, *, session=None, on_session=None):
    with BlueskyClient(
        PDS, HANDLE, "app-password", langs=["en"],
        client=httpx.Client(transport=httpx.MockTransport(handler)),
        session=session, on_session=on_session,
    ) as client:
        client.login()
        return client.did


def test_saved_session_is_verified_without_creating_another_session():
    saved = []
    assert run_login(lambda request: httpx.Response(200, json=INITIAL), on_session=saved.append) == DID
    assert "old-access" not in repr(saved[0])
    assert "old-refresh" not in repr(saved[0])

    def get_session(request):
        assert request.url.path.endswith(".getSession")
        assert request.headers["Authorization"] == "Bearer old-access"
        return httpx.Response(200, json=IDENTITY)

    assert run_login(get_session, session=saved[0]) == DID


def test_async_refresh_rotates_and_saves_tokens_before_retrying():
    saved = []
    run_login(lambda request: httpx.Response(200, json=INITIAL), on_session=saved.append)

    async def run():
        def handler(request):
            token = request.headers["Authorization"]
            if request.url.path.endswith(".refreshSession"):
                assert token == "Bearer old-refresh"
                return httpx.Response(200, json=ROTATED)
            assert request.url.path.endswith(".createRecord")
            if token == "Bearer old-access":
                return httpx.Response(400, json={"error": "ExpiredToken"})
            assert token == "Bearer new-access"
            assert saved[-1].refresh_jwt == "new-refresh"
            return httpx.Response(200, json={"uri": "at://did:plc:test/app.bsky.feed.post/1"})

        async with AsyncBlueskyClient(
            PDS, HANDLE, "app-password", langs=["en"],
            client=httpx.AsyncClient(transport=httpx.MockTransport(handler)),
            session=saved[0], on_session=saved.append,
        ) as client:
            return await client.post("Refresh test")

    assert asyncio.run(run()).uri.endswith("/1")
    assert len(saved) == 2


def test_definitive_refresh_refusal_allows_one_new_session():
    saved = []
    run_login(lambda request: httpx.Response(200, json=INITIAL), on_session=saved.append)
    calls = []

    def handler(request):
        endpoint = request.url.path.rsplit(".", 1)[-1]
        calls.append(endpoint)
        if endpoint == "createSession":
            return httpx.Response(200, json=ROTATED)
        if endpoint == "refreshSession" or "new-access" not in request.headers["Authorization"]:
            return httpx.Response(400, json={"error": "ExpiredToken"})
        return httpx.Response(200, json=IDENTITY)

    assert run_login(handler, session=saved[0], on_session=saved.append) == DID
    assert calls == ["getSession", "refreshSession", "createSession", "getSession"]
    assert saved[-1].refresh_jwt == "new-refresh"


def test_refresh_server_error_does_not_retry_or_send_app_password():
    saved = []
    run_login(lambda request: httpx.Response(200, json=INITIAL), on_session=saved.append)
    calls = []

    def handler(request):
        endpoint = request.url.path.rsplit(".", 1)[-1]
        calls.append(endpoint)
        if endpoint == "getSession":
            return httpx.Response(401)
        return httpx.Response(503, json={"error": "InternalServerError", "message": "secret-body"})

    with pytest.raises(BlueskyError, match="refreshSession") as error:
        run_login(handler, session=saved[0])
    assert "secret-body" not in str(error.value)
    assert calls == ["getSession", "refreshSession"]
