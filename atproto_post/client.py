"""A minimal Bluesky PDS client: createSession, createRecord, uploadBlob and
the profile record, no SDK. Sync; `atproto_post.aio` has the async one.

Follows the fleet's atproto conventions (reverse-proxy
docs-site/docs/services/bluesky-clients.md):

- `429` with a Retry-After is retried, honouring it. A `429` without one is
  retried once and then raised as `RateLimitedError`: a cap that gives no wait
  usually lifts in hours, not seconds. `5xx` is retried only on createSession
  and uploadBlob; on createRecord it is **ambiguous** and never repeated.
- A transport error on createRecord, or a `2xx` with no readable `uri`, is
  ambiguous too. All three raise `AmbiguousWriteError`, and the caller leaves
  its ledger row `unknown` so the post is never attempted again.
- `ExpiredToken` can arrive as `400`, not `401`; both trigger one re-login and
  one retry, which is safe because the PDS refused before writing.
- Replies write `reply.root` and `reply.parent` strong refs. A malformed
  one is accepted by the PDS and then hidden from the thread, so the shape is
  tested rather than trusted.
- Mentions carry a DID, not a handle, so the handle is resolved first (and
  cached). Facet offsets are UTF-8 bytes.

The rules themselves are in `_core`, shared with the async client; this
module only sends what they ask for (from v0.9.0).
"""

from __future__ import annotations

import time

from collections.abc import Callable

import httpx

# Re-exported: `from atproto_post.client import ...` worked before v0.9.0.
from ._core import (DEFAULT_APPVIEW, MAX_REMEMBERED_BLOBS,  # noqa: F401
                    MAX_RETRY_WAIT_SECONDS, AmbiguousWriteError, BlueskyError, Flow, Page,
                    PostRef, PostResult, RateLimitedError, RateLimiter, ReplyRef, Request,
                    Session, Sleep, _Core, blob_cid, log)
from ._ops import _Operations


class BlueskyClient(_Operations):
    def __init__(self, pds: str, username: str, app_password: str, *, langs: list[str],
                 timeout: float = 30.0, max_retries: int = 4,
                 client: httpx.Client | None = None, appview: str = DEFAULT_APPVIEW,
                 read_limiter: RateLimiter | None = None, session: Session | None = None,
                 on_session: Callable[[Session], None] | None = None):
        """`langs` has no default on purpose: the bots differ (en-GB, en-US), and
        a default would be silently wrong for one of them.

        Reads go through `read_limiter`, by default the process's one
        (`shared_read_limiter()`, 3 requests a second); unauthenticated ones
        go to `appview`."""
        super().__init__(pds, username, app_password, langs=langs, max_retries=max_retries,
                         appview=appview, read_limiter=read_limiter, session=session, on_session=on_session)
        self._client = client or httpx.Client(timeout=timeout)

    def _run(self, flow: Flow):
        """Do what `flow` asks, one step at a time, and return its result."""
        reply: httpx.Response | None = None
        error: Exception | None = None
        while True:
            try:
                step = flow.throw(error) if error is not None else flow.send(reply)
            except StopIteration as done:
                return done.value
            reply, error = None, None
            if isinstance(step, Sleep):
                time.sleep(step.seconds)
                continue
            try:
                reply = self._client.request(step.method, step.url, json=step.json,
                                             content=step.content, headers=step.headers,
                                             params=step.params)
            except httpx.TransportError as exc:
                error = exc

    # The operations (login, post, ... list_records) are declared once, in
    # `_ops`, and arrive here as methods driven by `_run` (atproto-post#9).

    def close(self) -> None:
        self._client.close()

    def __enter__(self) -> BlueskyClient:
        return self

    def __exit__(self, *exc: object) -> None:
        self.close()
