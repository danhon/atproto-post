"""What only the async client can get wrong: the event loop, and concurrency.

The rules themselves are checked for both clients by the shared table in
test_client.py and test_images.py (see conftest.py)."""

from __future__ import annotations

import asyncio

import httpx

from atproto_post import AmbiguousWriteError, AsyncBlueskyClient

SESSION = {"accessJwt": "jwt-1", "did": "did:plc:abc", "handle": "pipe.test"}
CREATED = {"uri": "at://did:plc:abc/app.bsky.feed.post/1", "cid": "cid1"}


def _client(handler) -> AsyncBlueskyClient:
    return AsyncBlueskyClient("https://bsky.social", "pipe.test", "pw", langs=["en"],
                              client=httpx.AsyncClient(transport=httpx.MockTransport(handler)))


def test_a_retry_after_wait_does_not_block_the_event_loop():
    answers = iter([httpx.Response(429, headers={"retry-after": "0.3"}),
                    httpx.Response(200, json=CREATED)])

    def handler(request):
        if request.url.path.endswith("createSession"):
            return httpx.Response(200, json=SESSION)
        return next(answers)

    async def main():
        ticks = 0

        async def ticker():
            nonlocal ticks
            while True:
                await asyncio.sleep(0.01)
                ticks += 1

        task = asyncio.create_task(ticker())
        async with _client(handler) as client:
            result = await client.post("hi")
        task.cancel()
        return result, ticks

    result, ticks = asyncio.run(main())
    assert result.uri == CREATED["uri"]
    assert ticks >= 10          # the loop ran during the 0.3 s wait


def test_concurrent_posts_share_one_login():
    logins = []

    async def handler(request):
        if request.url.path.endswith("createSession"):
            logins.append(1)
            await asyncio.sleep(0.05)
            return httpx.Response(200, json=SESSION)
        return httpx.Response(200, json=CREATED)

    async def main():
        async with _client(handler) as client:
            return await asyncio.gather(*(client.post(f"post {i}") for i in range(5)))

    results = asyncio.run(main())
    assert len(results) == 5 and len(logins) == 1


def test_an_ambiguous_write_is_raised_not_retried():
    creates = []

    def handler(request):
        if request.url.path.endswith("createSession"):
            return httpx.Response(200, json=SESSION)
        creates.append(1)
        raise httpx.ReadTimeout("slow")

    async def main():
        async with _client(handler) as client:
            await client.post("hi")

    try:
        asyncio.run(main())
    except AmbiguousWriteError as exc:
        assert str(exc) == "createRecord transport error (ReadTimeout)"
    else:
        raise AssertionError("expected AmbiguousWriteError")
    assert creates == [1]


def test_the_context_manager_closes_the_http_client():
    http = httpx.AsyncClient(transport=httpx.MockTransport(lambda r: httpx.Response(200)))

    async def main():
        async with AsyncBlueskyClient("https://bsky.social", "u", "p", langs=["en"],
                                      client=http):
            pass

    asyncio.run(main())
    assert http.is_closed
