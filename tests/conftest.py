"""Run every client test against both clients.

The tests are written against the sync API. For the async client,
`SyncedAsync` runs each coroutine to completion on a loop of its own, and
routes its sleeps through `time.sleep`, which the tests patch. So one table
of responses and outcomes holds both clients to the same rules."""

from __future__ import annotations

import asyncio
import inspect
import time

import httpx
import pytest

from atproto_post import AsyncBlueskyClient, BlueskyClient

KIND = {"value": "sync"}


class SyncedAsync:
    """An `AsyncBlueskyClient` with the sync client's calling convention."""

    def __init__(self, inner: AsyncBlueskyClient):
        self._inner = inner
        self._loop = asyncio.new_event_loop()

        async def sleep(seconds: float) -> None:
            time.sleep(seconds)          # looked up at call time: the tests patch it

        inner._sleep = sleep

    def __getattr__(self, name):
        attr = getattr(self._inner, name)
        if inspect.iscoroutinefunction(attr):
            return lambda *a, **k: self._loop.run_until_complete(attr(*a, **k))
        return attr

    def __del__(self):
        self._loop.close()


def make_client(handler, *, pds="https://bsky.social", username="pipe.test",
                password="app-pass", **kwargs):
    """A client of the kind under test, served by `handler`."""
    kwargs.setdefault("langs", ["en-US"])

    def fresh(request: httpx.Request) -> httpx.Response:
        # Some tests build a Response once, at import, and parametrize with
        # it. httpx won't hand a sync body to an async client, so each
        # request gets its own copy.
        response = handler(request)
        response.read()
        return httpx.Response(response.status_code, headers=response.headers,
                              content=response.content)

    transport = httpx.MockTransport(fresh)
    if KIND["value"] == "async":
        return SyncedAsync(AsyncBlueskyClient(
            pds, username, password, client=httpx.AsyncClient(transport=transport), **kwargs))
    return BlueskyClient(pds, username, password, client=httpx.Client(transport=transport),
                         **kwargs)


@pytest.fixture(params=["sync", "async"])
def both_clients(request):
    KIND["value"] = request.param
    yield request.param
    KIND["value"] = "sync"
