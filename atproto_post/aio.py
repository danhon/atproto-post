"""The async client: the same rules as `BlueskyClient`, over `httpx.AsyncClient`.

Every decision (what to retry, when a write is ambiguous, when a session has
expired, what the record says) is in `_core` and shared with the sync client;
this module only awaits what it asks for (from v0.9.0). Method for method it
is `BlueskyClient` with `await`: both get their methods, docstrings included,
from the one declaration of each in `_ops`.

    async with AsyncBlueskyClient(pds, handle, app_password, langs=["en"]) as client:
        result = await client.post("Hello")
"""

from __future__ import annotations

import asyncio

from collections.abc import Callable

import httpx

from ._core import DEFAULT_APPVIEW, Flow, RateLimiter, Session, Sleep
from ._ops import _Operations


class AsyncBlueskyClient(_Operations):
    def __init__(self, pds: str, username: str, app_password: str, *, langs: list[str],
                 timeout: float = 30.0, max_retries: int = 4,
                 client: httpx.AsyncClient | None = None, appview: str = DEFAULT_APPVIEW,
                 read_limiter: RateLimiter | None = None, session: Session | None = None,
                 on_session: Callable[[Session], None] | None = None):
        """As `BlueskyClient`. The read limiter is the same process-wide one by
        default, so sync and async clients in one process share the cap."""
        super().__init__(pds, username, app_password, langs=langs, max_retries=max_retries,
                         appview=appview, read_limiter=read_limiter, session=session, on_session=on_session)
        self._client = client or httpx.AsyncClient(timeout=timeout)
        self._sleep = asyncio.sleep
        # One flow at a time per client: they share the session and the blob
        # memory, and two concurrent logins would each start a session.
        self._lock = asyncio.Lock()

    async def _run(self, flow: Flow):
        """Do what `flow` asks, one step at a time, and return its result.

        A wait (`Retry-After`, up to 5 minutes) awaits, so it holds up only
        this client's calls, never the event loop."""
        async with self._lock:
            reply: httpx.Response | None = None
            error: Exception | None = None
            while True:
                try:
                    step = flow.throw(error) if error is not None else flow.send(reply)
                except StopIteration as done:
                    return done.value
                reply, error = None, None
                if isinstance(step, Sleep):
                    await self._sleep(step.seconds)
                    continue
                try:
                    reply = await self._client.request(
                        step.method, step.url, json=step.json, content=step.content,
                        headers=step.headers, params=step.params)
                except httpx.TransportError as exc:
                    error = exc

    # The operations are declared once, in `_ops`, and arrive here as
    # coroutine methods awaiting `_run` (atproto-post#9).

    async def aclose(self) -> None:
        await self._client.aclose()

    async def __aenter__(self) -> AsyncBlueskyClient:
        return self

    async def __aexit__(self, *exc: object) -> None:
        await self.aclose()
