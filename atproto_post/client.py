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

import datetime as dt
import time

import httpx

# Re-exported: `from atproto_post.client import ...` worked before v0.9.0.
from ._core import (DEFAULT_APPVIEW, MAX_REMEMBERED_BLOBS,  # noqa: F401
                    MAX_RETRY_WAIT_SECONDS, AmbiguousWriteError, BlueskyError, Flow, Page,
                    PostRef, PostResult, RateLimitedError, RateLimiter, ReplyRef, Request,
                    Sleep, _Core, blob_cid, log)


class BlueskyClient(_Core):
    def __init__(self, pds: str, username: str, app_password: str, *, langs: list[str],
                 timeout: float = 30.0, max_retries: int = 4,
                 client: httpx.Client | None = None, appview: str = DEFAULT_APPVIEW,
                 read_limiter: RateLimiter | None = None):
        """`langs` has no default on purpose: the bots differ (en-GB, en-US), and
        a default would be silently wrong for one of them.

        Reads go through `read_limiter`, by default the process's one
        (`shared_read_limiter()`, 3 requests a second); unauthenticated ones
        go to `appview`."""
        super().__init__(pds, username, app_password, langs=langs, max_retries=max_retries,
                         appview=appview, read_limiter=read_limiter)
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

    def login(self) -> None:
        """Start a session. Every failure raises `BlueskyError`, never
        `AmbiguousWriteError` or an httpx exception: createSession writes
        nothing, so it is always safe to try again (from v0.2.1)."""
        self._run(self._login())

    def post(self, text: str, facets: list[dict] | None = None, *,
             created_at: dt.datetime | None = None, embed: dict | None = None,
             reply: ReplyRef | None = None) -> PostResult:
        """`created_at` backdates the record (backfill only); default now.
        `embed` is passed through as the record's embed, e.g. from
        `images_embed`. `reply` makes the post a reply; `reply_to` is the
        convenient form."""
        return self._run(self._post(text, facets, created_at=created_at, embed=embed,
                                    reply=reply))

    def reply_to(self, parent: PostResult | PostRef, text: str,
                 facets: list[dict] | None = None, *,
                 root: PostResult | PostRef | None = None,
                 created_at: dt.datetime | None = None,
                 embed: dict | None = None) -> PostResult:
        """Post `text` as a reply to `parent`.

        `root` defaults to `parent`, which is right for a reply to a
        top-level post. Replying to a reply needs the thread's first post as
        well, or the PDS accepts the record and then hides the reply from the
        thread — pass it as `root`."""
        return self._run(self._reply_to(parent, text, facets, root=root,
                                        created_at=created_at, embed=embed))

    def resolve_handle(self, handle: str) -> str:
        """The DID for `handle`, cached for the life of the client.

        A mention facet carries the target's DID, not its handle, so a bot
        that addresses another account has to resolve it first. A 429 is
        raised rather than retried: the answer never changes, the cache makes
        it one call, and the caller's next tick can try again."""
        return self._run(self._resolve_handle(handle))

    def mention(self, text: str, token: str, handle: str | None = None, *,
                after: int = 0) -> dict:
        """The facet that turns `@token` inside `text` into a working mention.

        `token` is what the text shows; `handle` is the account it means, and
        defaults to the token. They differ when the text uses a short name
        (`@bnsf51`) for a longer handle (`bnsf51.example.com`).

        Offsets are UTF-8 bytes, so em dashes and accented names don't shift
        them. The token must stand as a whole word (`@pipe` isn't found in
        `@pipeline`). Raises `ValueError`, before any request, when the text
        doesn't contain it: that's a bug in the caller, not something to
        paper over. `after` skips earlier occurrences, as in `text.link`."""
        return self._run(self._mention(text, token, handle, after))

    def mentions(self, text: str, *handles: str) -> list[dict]:
        """One facet per handle, in the order given, each written as `@handle`
        in the text. A handle given twice marks its next occurrence, not the
        first one again. See `mention`."""
        return self._run(self._mentions(text, handles))

    def upload_blob(self, content: bytes, content_type: str, *, reuse: bool = True) -> dict:
        """Upload `content` and return the blob reference to put in a record.

        Unlike createRecord, this retries `5xx` too: a blob is content-addressed
        and stays unreferenced (and is eventually discarded) until a record
        points at it, so uploading it twice is harmless. Any failure raises
        `BlueskyError` (`RateLimitedError` on a 429), never `AmbiguousWriteError`.

        Harmless, but not free: bsky.social caps uploads separately from posts.
        So with `reuse` (the default) the same bytes, once a record written
        by this client uses them, come back from memory without a request
        (from v0.8.0). If a write that reuses a ref is refused, the ref is
        forgotten and the next call uploads afresh. The memory lasts as long
        as the client; to reuse across restarts, keep the ref yourself, keyed
        by `blob_cid(content)`."""
        return self._run(self._upload_blob(content, content_type, reuse))

    def set_avatar(self, png: bytes) -> None:
        """Make `png` the profile picture, keeping every other field of the
        profile record (name, bio, banner) as it is."""
        self.update_profile(avatar=png)

    def update_profile(self, *, display_name: str | None = None,
                       description: str | None = None,
                       avatar: bytes | None = None,
                       self_labels: list[str] | None = None) -> bool:
        """Set the display name, bio, picture and/or self-labels, keeping
        every field not named exactly as it is. Returns whether it wrote.

        `None` means "leave it alone"; `""` clears a text field, and `[]`
        clears the self-labels. An avatar is uploaded as `image/png`.

        Nothing is written, and nothing uploaded, when the profile already
        says what was asked (from v0.8.0): an avatar is compared by the CID
        of its bytes. So a bot can set its avatar on every run.

        `self_labels` replaces the profile's self-label set, e.g. `["bot"]`,
        which atproto's bot guide recommends for automated accounts.

        There is no client-side length check: the PDS refuses an over-long
        name or bio as a `BlueskyError`.

        State, not an event: a failure, ambiguous or not, may simply be run
        again. A hand edit made between the read and the write is refused by
        `swapRecord` rather than overwritten (`BlueskyError`, status 400)."""
        return self._run(self._update_profile(display_name, description, avatar, self_labels))

    # --- reads (from v0.10.0) ---------------------------------------------------
    #
    # Each waits its turn at the process-wide read limiter (BSKY-2), and is
    # retried after a 5xx or transport error, since a read changes nothing.
    # Failures are `BlueskyError` (`RateLimitedError` on a 429 that persists).

    def get_timeline(self, *, limit: int = 50, cursor: str | None = None) -> Page:
        """A page of the account's home timeline (`feed` items), through the
        PDS with the session. Pass the page's `cursor` for the next one."""
        return self._run(self._get_timeline(limit, cursor))

    def get_author_feed(self, actor: str, *, limit: int = 50, cursor: str | None = None,
                        filter: str | None = None) -> Page:
        """A page of `actor`'s posts, from the public AppView."""
        return self._run(self._get_author_feed(actor, limit, cursor, filter))

    def get_profile(self, actor: str) -> dict:
        """`actor`'s profile view (handle or DID), from the public AppView."""
        return self._run(self._get_profile(actor))

    def get_profiles(self, actors: list[str]) -> list[dict]:
        """Up to 25 profile views in one request, from the public AppView."""
        return self._run(self._get_profiles(actors))

    def list_records(self, collection: str, *, repo: str | None = None, limit: int = 100,
                     cursor: str | None = None) -> Page:
        """A page of `collection`'s records in `repo` (default: this account),
        read from this client's PDS without credentials. Another account's
        records are only there if its repo lives on the same PDS."""
        return self._run(self._list_records(collection, repo, limit, cursor))

    def close(self) -> None:
        self._client.close()

    def __enter__(self) -> BlueskyClient:
        return self

    def __exit__(self, *exc: object) -> None:
        self.close()
