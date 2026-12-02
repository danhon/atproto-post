"""The async client: the same rules as `BlueskyClient`, over `httpx.AsyncClient`.

Every decision (what to retry, when a write is ambiguous, when a session has
expired, what the record says) is in `_core` and shared with the sync client;
this module only awaits what it asks for (from v0.9.0). Method for method it
is `BlueskyClient` with `await`, and the docstrings there apply here.

    async with AsyncBlueskyClient(pds, handle, app_password, langs=["en"]) as client:
        result = await client.post("Hello")
"""

from __future__ import annotations

import asyncio
import datetime as dt

import httpx

from ._core import (DEFAULT_APPVIEW, Flow, Page, PostRef, PostResult, RateLimiter, ReplyRef,
                    Sleep, _Core)


class AsyncBlueskyClient(_Core):
    def __init__(self, pds: str, username: str, app_password: str, *, langs: list[str],
                 timeout: float = 30.0, max_retries: int = 4,
                 client: httpx.AsyncClient | None = None, appview: str = DEFAULT_APPVIEW,
                 read_limiter: RateLimiter | None = None):
        """As `BlueskyClient`. The read limiter is the same process-wide one by
        default, so sync and async clients in one process share the cap."""
        super().__init__(pds, username, app_password, langs=langs, max_retries=max_retries,
                         appview=appview, read_limiter=read_limiter)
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

    async def login(self) -> None:
        """See `BlueskyClient.login`."""
        await self._run(self._login())

    async def post(self, text: str, facets: list[dict] | None = None, *,
                   created_at: dt.datetime | None = None, embed: dict | None = None,
                   reply: ReplyRef | None = None) -> PostResult:
        """See `BlueskyClient.post`. Catch `AmbiguousWriteError` first."""
        return await self._run(self._post(text, facets, created_at=created_at, embed=embed,
                                          reply=reply))

    async def reply_to(self, parent: PostResult | PostRef, text: str,
                       facets: list[dict] | None = None, *,
                       root: PostResult | PostRef | None = None,
                       created_at: dt.datetime | None = None,
                       embed: dict | None = None) -> PostResult:
        """See `BlueskyClient.reply_to`."""
        return await self._run(self._reply_to(parent, text, facets, root=root,
                                              created_at=created_at, embed=embed))

    async def resolve_handle(self, handle: str) -> str:
        """See `BlueskyClient.resolve_handle`."""
        return await self._run(self._resolve_handle(handle))

    async def mention(self, text: str, token: str, handle: str | None = None, *,
                      after: int = 0) -> dict:
        """See `BlueskyClient.mention`."""
        return await self._run(self._mention(text, token, handle, after))

    async def mentions(self, text: str, *handles: str) -> list[dict]:
        """See `BlueskyClient.mentions`."""
        return await self._run(self._mentions(text, handles))

    async def upload_blob(self, content: bytes, content_type: str, *,
                          reuse: bool = True) -> dict:
        """See `BlueskyClient.upload_blob`."""
        return await self._run(self._upload_blob(content, content_type, reuse))

    async def set_avatar(self, png: bytes) -> None:
        """See `BlueskyClient.set_avatar`."""
        await self.update_profile(avatar=png)

    async def update_profile(self, *, display_name: str | None = None,
                             description: str | None = None,
                             avatar: bytes | None = None,
                             self_labels: list[str] | None = None) -> bool:
        """See `BlueskyClient.update_profile`."""
        return await self._run(self._update_profile(display_name, description, avatar,
                                                    self_labels))

    async def get_timeline(self, *, limit: int = 50, cursor: str | None = None) -> Page:
        """See `BlueskyClient.get_timeline`."""
        return await self._run(self._get_timeline(limit, cursor))

    async def get_author_feed(self, actor: str, *, limit: int = 50,
                              cursor: str | None = None, filter: str | None = None) -> Page:
        """See `BlueskyClient.get_author_feed`."""
        return await self._run(self._get_author_feed(actor, limit, cursor, filter))

    async def get_profile(self, actor: str) -> dict:
        """See `BlueskyClient.get_profile`."""
        return await self._run(self._get_profile(actor))

    async def get_profiles(self, actors: list[str]) -> list[dict]:
        """See `BlueskyClient.get_profiles`."""
        return await self._run(self._get_profiles(actors))

    async def list_records(self, collection: str, *, repo: str | None = None,
                           limit: int = 100, cursor: str | None = None) -> Page:
        """See `BlueskyClient.list_records`."""
        return await self._run(self._list_records(collection, repo, limit, cursor))

    async def aclose(self) -> None:
        await self._client.aclose()

    async def __aenter__(self) -> AsyncBlueskyClient:
        return self

    async def __aexit__(self, *exc: object) -> None:
        await self.aclose()
