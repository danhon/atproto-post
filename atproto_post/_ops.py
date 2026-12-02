"""Every public operation, declared once for both clients (atproto-post#9).

An operation is a method marked `@operation`: its signature and docstring
are the public ones, and its body returns the `_core` flow that does the
work. Neither client writes it out again. Each defines a driver, `_run`,
and on subclassing gets one real method per operation that hands the flow
to it: a plain `def` when `_run` is plain, an `async def` when it is a
coroutine function. So `help()` and `inspect.signature` show the
declaration on both clients, and the async methods are coroutine functions.

A new operation is a flow in `_core` and a declaration here. Until #9 each
was a flow and two hand-written methods, which could drift in signature
with nothing to notice (`tests/test_ops.py` now checks they can't).
"""

from __future__ import annotations

import datetime as dt
import functools
import inspect
from typing import (TYPE_CHECKING, Any, Awaitable, Callable, Concatenate, Generic, ParamSpec,
                    TypeVar, overload)

from ._core import Flow, Page, PostRef, PostResult, ReplyRef, _Core

if TYPE_CHECKING:
    from .aio import AsyncBlueskyClient

P = ParamSpec("P")
R = TypeVar("R")


class operation(Generic[P, R]):
    """Marks a declaration on `_Operations`. Replaced by a real method in each
    client; what remains here only tells a type checker what the client's
    method looks like (awaitable on the async client)."""

    def __init__(self, declare: Callable[Concatenate[Any, P], R]):
        self.declare = declare
        functools.update_wrapper(self, declare)

    @overload
    def __get__(self, obj: None, owner: type) -> operation[P, R]: ...
    @overload
    def __get__(self, obj: AsyncBlueskyClient, owner: type) -> Callable[P, Awaitable[R]]: ...
    @overload
    def __get__(self, obj: object, owner: type) -> Callable[P, R]: ...

    def __get__(self, obj, owner):
        if obj is None:
            return self
        raise TypeError(f"{owner.__name__} has no driver (_run) for {self.declare.__name__}")

    def sync(self, owner: type) -> Callable:
        declare = self.declare

        @functools.wraps(declare)
        def method(self, *args, **kwargs):
            return self._run(declare(self, *args, **kwargs))

        return _belongs_to(method, owner)

    def asynchronous(self, owner: type) -> Callable:
        declare = self.declare

        @functools.wraps(declare)
        async def method(self, *args, **kwargs):
            return await self._run(declare(self, *args, **kwargs))

        return _belongs_to(method, owner)


def _belongs_to(method: Callable, owner: type) -> Callable:
    """Name `method` as the client's own, so `help()` and tracebacks say
    `BlueskyClient.post`, not a declaration in `_ops`."""
    method.__module__ = owner.__module__
    method.__qualname__ = f"{owner.__qualname__}.{method.__name__}"
    return method


class _Operations(_Core):
    """The public methods of both clients. A subclass that defines `_run`
    gets each one as a real method, driven by it."""

    def __init_subclass__(cls, **kwargs: Any) -> None:
        super().__init_subclass__(**kwargs)
        run = cls.__dict__.get("_run")
        if run is None:
            return
        drive = (operation.asynchronous if inspect.iscoroutinefunction(run)
                 else operation.sync)
        for name, declared in vars(_Operations).items():
            if isinstance(declared, operation) and name not in cls.__dict__:
                setattr(cls, name, drive(declared, cls))

    # Each body only picks the flow; the flow does the work. The return
    # annotation is what the method returns (or, async, what it resolves to),
    # not the body's: a type checker reads it through `operation`.

    @operation
    def login(self) -> None:
        """Start a session. Every failure raises `BlueskyError`, never
        `AmbiguousWriteError` or an httpx exception: createSession writes
        nothing, so it is always safe to try again (from v0.2.1)."""
        return self._login()

    @operation
    def post(self, text: str, facets: list[dict] | None = None, *,
             created_at: dt.datetime | None = None, embed: dict | None = None,
             reply: ReplyRef | None = None) -> PostResult:
        """`created_at` backdates the record (backfill only); default now.
        `embed` is passed through as the record's embed, e.g. from
        `images_embed`. `reply` makes the post a reply; `reply_to` is the
        convenient form. Catch `AmbiguousWriteError` before `BlueskyError`."""
        return self._post(text, facets, created_at=created_at, embed=embed, reply=reply)

    @operation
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
        return self._reply_to(parent, text, facets, root=root, created_at=created_at,
                              embed=embed)

    @operation
    def resolve_handle(self, handle: str) -> str:
        """The DID for `handle`, cached for the life of the client.

        A mention facet carries the target's DID, not its handle, so a bot
        that addresses another account has to resolve it first. A 429 is
        raised rather than retried: the answer never changes, the cache makes
        it one call, and the caller's next tick can try again."""
        return self._resolve_handle(handle)

    @operation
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
        return self._mention(text, token, handle, after)

    @operation
    def mentions(self, text: str, *handles: str) -> list[dict]:
        """One facet per handle, in the order given, each written as `@handle`
        in the text. A handle given twice marks its next occurrence, not the
        first one again. See `mention`."""
        return self._mentions(text, handles)

    @operation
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
        return self._upload_blob(content, content_type, reuse)

    @operation
    def set_avatar(self, png: bytes) -> None:
        """Make `png` the profile picture, keeping every other field of the
        profile record (name, bio, banner) as it is."""
        return self._set_avatar(png)

    def _set_avatar(self, png: bytes) -> Flow:
        yield from self._update_profile(None, None, png, None)

    @operation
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
        return self._update_profile(display_name, description, avatar, self_labels)

    # --- reads (from v0.10.0) ---------------------------------------------------
    #
    # Each waits its turn at the process-wide read limiter (BSKY-2), and is
    # retried after a 5xx or transport error, since a read changes nothing.
    # Failures are `BlueskyError` (`RateLimitedError` on a 429 that persists).

    @operation
    def get_timeline(self, *, limit: int = 50, cursor: str | None = None) -> Page:
        """A page of the account's home timeline (`feed` items), through the
        PDS with the session. Pass the page's `cursor` for the next one."""
        return self._get_timeline(limit, cursor)

    @operation
    def get_author_feed(self, actor: str, *, limit: int = 50, cursor: str | None = None,
                        filter: str | None = None) -> Page:
        """A page of `actor`'s posts, from the public AppView."""
        return self._get_author_feed(actor, limit, cursor, filter)

    @operation
    def get_profile(self, actor: str) -> dict:
        """`actor`'s profile view (handle or DID), from the public AppView."""
        return self._get_profile(actor)

    @operation
    def get_profiles(self, actors: list[str]) -> list[dict]:
        """Up to 25 profile views in one request, from the public AppView."""
        return self._get_profiles(actors)

    @operation
    def list_records(self, collection: str, *, repo: str | None = None, limit: int = 100,
                     cursor: str | None = None) -> Page:
        """A page of `collection`'s records in `repo` (default: this account),
        read from this client's PDS without credentials. Another account's
        records are only there if its repo lives on the same PDS."""
        return self._list_records(collection, repo, limit, cursor)
