"""The core both clients share: every decision, no I/O.

Each operation is a generator that yields what it needs done, a `Request`
or a `Sleep`, and is sent back the `httpx.Response` (or has the
`httpx.TransportError` thrown in). `BlueskyClient` runs them with a sync
httpx client and `time.sleep`; `AsyncBlueskyClient` with an async one and
`asyncio.sleep`. So the retry, expiry and ambiguity rules exist once, and
the two clients can't drift the way the bots' hand copies did.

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

Extracted from bigpipebot and Profane Town Crier, 2026-11. The async half
arrived in v0.9.0 (atproto-post#5).
"""

from __future__ import annotations

import base64
import copy
import datetime as dt
import hashlib
import logging
import re
import threading
import time
from collections import OrderedDict
from dataclasses import dataclass, field
from typing import Any, Generator

import httpx

from . import text as text_helpers

# The name apps already configure; kept when the code moved here (v0.9.0).
log = logging.getLogger("atproto_post.client")

POST_COLLECTION = "app.bsky.feed.post"
PROFILE_COLLECTION = "app.bsky.actor.profile"
STRONG_REF = "com.atproto.repo.strongRef"
SELF_LABELS = "com.atproto.label.defs#selfLabels"

# A `Retry-After` is honoured up to this long. A bot blocked for an hour on
# one call is worse than giving up and letting the next tick try again.
MAX_RETRY_WAIT_SECONDS = 300.0


class BlueskyError(RuntimeError):
    """A PDS call was refused. Nothing was written.

    `status` is the HTTP status, or None for a transport error or an
    unreadable reply, so callers can test it instead of the message. `error`
    is the XRPC error name from the reply (`ExpiredToken`,
    `RateLimitExceeded`, ...), or None.

    The message never holds the response body (from v0.6.0): apps log
    `str(exc)`, and the fleet's logs never hold bodies. It names the call,
    the status and the error name, which is all a caller can act on."""

    def __init__(self, message: str, *, status: int | None = None, error: str | None = None):
        super().__init__(message)
        self.status = status
        self.error = error


class AmbiguousWriteError(BlueskyError):
    """A write may or may not have happened. Never retry it."""


class RateLimitedError(BlueskyError):
    """The PDS answered 429 and the retries ran out. Nothing was written.

    `retry_after` is the server's Retry-After in seconds, or None when it gave
    none. None is the common case for a per-endpoint or daily cap, and it means
    "not soon": back off for a long while (BlueBirdNET pauses uploads for an
    hour), don't retry on the next tick. RateLimit-* headers are not used: on
    bsky.social's uploadBlob 429 they described the general per-IP budget,
    not the limit that was hit."""

    def __init__(self, message: str, *, retry_after: float | None = None,
                 status: int | None = 429, error: str | None = None):
        super().__init__(message, status=status, error=error)
        self.retry_after = retry_after


def _retry_after(response: httpx.Response) -> float | None:
    value = response.headers.get("retry-after")
    if not value:
        return None
    try:
        return max(0.0, float(value))
    except ValueError:
        return None


# An XRPC error name is a short identifier. Anything else in that field is
# not trusted into a message.
_ERROR_NAME = re.compile(r"[A-Za-z][A-Za-z0-9_]{0,63}")


def _xrpc_error(response: httpx.Response) -> str | None:
    """The XRPC `error` name in `response`'s body, if it has a sane one."""
    try:
        body = response.json()
    except ValueError:
        return None
    name = body.get("error") if isinstance(body, dict) else None
    return name if isinstance(name, str) and _ERROR_NAME.fullmatch(name) else None


def _describe(what: str, response: httpx.Response, problem: str = "") -> str:
    """`createRecord HTTP 500 (InternalServerError)`: never the body."""
    name = _xrpc_error(response)
    return (f"{what} HTTP {response.status_code}" + (f" {problem}" if problem else "")
            + (f" ({name})" if name else ""))


def _transport(what: str, exc: Exception) -> str:
    """`createRecord transport error (ReadTimeout)`. The exception itself is
    chained as `__cause__` for a traceback; its text is left out of the message."""
    return f"{what} transport error ({type(exc).__name__})"


def _raise_for(response: httpx.Response, what: str, *, ambiguous_5xx: bool = False) -> None:
    """Raise the right error for a 4xx/5xx `response`; return on success."""
    code = response.status_code
    if code < 400:
        return
    detail, name = _describe(what, response), _xrpc_error(response)
    if code == 429:
        raise RateLimitedError(detail, retry_after=_retry_after(response), error=name)
    if code >= 500 and ambiguous_5xx:
        raise AmbiguousWriteError(detail, status=code, error=name)
    raise BlueskyError(detail, status=code, error=name)


def _blob_link(value: object) -> str | None:
    """The CID inside a blob ref (`{"$type": "blob", "ref": {"$link": ...}}`)."""
    if isinstance(value, dict) and value.get("$type") == "blob":
        ref = value.get("ref")
        link = ref.get("$link") if isinstance(ref, dict) else None
        return link if isinstance(link, str) else None
    return None


def _blob_links(value: object) -> set[str]:
    """Every blob CID a record refers to, however deep."""
    found: set[str] = set()
    stack = [value]
    while stack:
        item = stack.pop()
        link = _blob_link(item)
        if link:
            found.add(link)
        elif isinstance(item, dict):
            stack.extend(item.values())
        elif isinstance(item, list):
            stack.extend(item)
    return found


# How many blob refs a client remembers (each a few hundred bytes).
MAX_REMEMBERED_BLOBS = 1024


class _Recent(OrderedDict):
    """A dict that forgets its least recently used entry past `limit`."""

    def __init__(self, limit: int):
        super().__init__()
        self.limit = limit

    def get(self, key, default=None):
        if key in self:
            self.move_to_end(key)
        return super().get(key, default)

    def __setitem__(self, key, value) -> None:
        super().__setitem__(key, value)
        self.move_to_end(key)
        while len(self) > self.limit:
            self.popitem(last=False)


def blob_cid(content: bytes) -> str:
    """The CID a PDS gives `content` as a blob: CIDv1, raw codec, sha256,
    base32. Use it to recognise a blob already uploaded, and reuse its ref
    instead of uploading again (see `upload_blob`)."""
    digest = hashlib.sha256(content).digest()
    raw = bytes([0x01, 0x55, 0x12, 0x20]) + digest
    return "b" + base64.b32encode(raw).decode("ascii").lower().rstrip("=")


@dataclass
class PostResult:
    uri: str
    cid: str | None


@dataclass(frozen=True)
class PostRef:
    """A post's address: its at-uri and the CID of the record version."""
    uri: str
    cid: str


def _as_ref(value: object) -> PostRef:
    """Accept a `PostRef` or a `PostResult` and insist on a usable cid."""
    if isinstance(value, PostRef):
        return value
    uri = getattr(value, "uri", None)
    cid = getattr(value, "cid", None)
    if not uri or not cid:
        raise ValueError(
            "a reply needs a uri and a cid; pass a PostResult with both or a PostRef")
    return PostRef(uri=uri, cid=cid)


@dataclass
class ReplyRef:
    """What a reply record needs: the thread's `root` and the post being
    answered (`parent`). Each may be a `PostRef` or a `PostResult`.

    `reply_to` fills both in for the common case. Pass this directly only when
    the reply is not to the thread's first post (a reply to a reply)."""
    root: PostRef
    parent: PostRef

    def __post_init__(self) -> None:
        self.root = _as_ref(self.root)
        self.parent = _as_ref(self.parent)

    @classmethod
    def to(cls, parent: object, root: object | None = None) -> "ReplyRef":
        """A reply to `parent`, whose thread started at `root` (default: `parent`)."""
        parent_ref = _as_ref(parent)
        return cls(root=parent_ref if root is None else _as_ref(root), parent=parent_ref)

    def record(self) -> dict:
        return {
            "root": {"$type": STRONG_REF, "uri": self.root.uri, "cid": self.root.cid},
            "parent": {"$type": STRONG_REF, "uri": self.parent.uri, "cid": self.parent.cid},
        }


# --- reads ----------------------------------------------------------------------

# The AppView's read budget is per IP (3,000 requests per 5 minutes), shared
# by every app on the box. The fleet's readers each cap themselves at 3/s.
DEFAULT_READ_RATE = 3.0
DEFAULT_APPVIEW = "https://public.api.bsky.app"


class RateLimiter:
    """Spaces calls at most `rate` per second, across every client and
    thread in the process that shares it.

    `reserve()` books the next slot and says how long to wait for it; the
    caller waits (`time.sleep` or `asyncio.sleep`), so one limiter serves
    sync and async code alike. A limiter owned by each client multiplies by
    the number of clients: sonde measured 18 req/s from three jobs at a
    configured 3 (fleet docs, "Rate limiters must be process-wide")."""

    def __init__(self, rate: float, *, clock=time.monotonic):
        if rate <= 0:
            raise ValueError("rate must be positive")
        self.rate = rate
        self._clock = clock
        self._next = 0.0
        self._lock = threading.Lock()

    def reserve(self) -> float:
        """Book the next slot; return the seconds until it (0 if now)."""
        with self._lock:
            now = self._clock()
            at = max(now, self._next)
            self._next = at + 1.0 / self.rate
            return at - now


_SHARED_READS: RateLimiter | None = None
_SHARED_LOCK = threading.Lock()


def shared_read_limiter(rate: float = DEFAULT_READ_RATE) -> RateLimiter:
    """The process's one read limiter, made on first use.

    Every client reads through it unless given its own. `rate` applies only
    the first time; to change it later, set `.rate`."""
    global _SHARED_READS
    with _SHARED_LOCK:
        if _SHARED_READS is None:
            _SHARED_READS = RateLimiter(rate)
        return _SHARED_READS


@dataclass
class Page:
    """One page of a list read, and the cursor for the next (None at the end)."""
    items: list
    cursor: str | None


# --- what a flow asks its driver to do ------------------------------------------

@dataclass
class Request:
    """One HTTP request for the driver to send."""
    method: str
    url: str
    json: Any = None
    content: bytes | None = None
    headers: dict = field(default_factory=dict)
    params: dict | None = None


@dataclass
class Sleep:
    """A wait for the driver: `time.sleep` or `asyncio.sleep`."""
    seconds: float


# A flow yields Requests and Sleeps, is sent Responses (None after a Sleep),
# and returns its result.
Flow = Generator["Request | Sleep", "httpx.Response | None", Any]


def _is_expired(response: httpx.Response) -> bool:
    """An expired or invalid session: `401`, or `400` with `ExpiredToken`."""
    if response.status_code == 401:
        return True
    if response.status_code != 400:
        return False
    try:
        body = response.json()
    except ValueError:
        return False
    return isinstance(body, dict) and body.get("error") in {"ExpiredToken", "InvalidToken"}


class _Core:
    """The state and the flows. Not used directly: see `BlueskyClient` and
    `AsyncBlueskyClient`, which add a transport."""

    def __init__(self, pds: str, username: str, app_password: str, *, langs: list[str],
                 max_retries: int = 4, appview: str = DEFAULT_APPVIEW,
                 read_limiter: RateLimiter | None = None):
        self.pds = pds.rstrip("/")
        self.appview = appview.rstrip("/")
        self.read_limiter = read_limiter or shared_read_limiter()
        self.langs = list(langs)
        self.username = username
        self.app_password = app_password
        self.max_retries = max_retries
        self._access_jwt: str | None = None
        self.did: str | None = None
        self.handle: str | None = None
        # handle -> DID, so a bridge mentioned in every post costs one lookup
        # per process rather than one per post.
        self._dids: dict[str, str] = {}
        # Blob refs by CID. `_uploaded` holds refs no record has used yet;
        # once a write that uses one succeeds it moves to `_blobs`, and only
        # those are reused: an unreferenced blob is eventually discarded by
        # the PDS, so reusing one could point a record at nothing.
        # Both are bounded, oldest out first: a bot posting a new picture each
        # time would otherwise keep every ref for the life of the process.
        self._uploaded: _Recent = _Recent(MAX_REMEMBERED_BLOBS)
        self._blobs: _Recent = _Recent(MAX_REMEMBERED_BLOBS)

    def _url(self, method: str) -> str:
        return f"{self.pds}/xrpc/{method}"

    def _auth(self, extra: dict | None = None) -> dict:
        return {"Authorization": f"Bearer {self._access_jwt}", **(extra or {})}

    # --- retries ----------------------------------------------------------------

    def _backoff(self, make, *, retry_server_errors: bool) -> Flow:
        """Send `make()` until it isn't worth repeating; return the response.

        A 429 with Retry-After is retried, waiting that long (capped). A bare
        429 is retried once, after a second, in case it was a burst limit; a
        second bare 429 is returned for the caller to raise. A 5xx is retried
        only when `retry_server_errors`: never on a write that could have
        happened. `make` is called per attempt, so a header reads the session
        as it is then."""
        delay = 1.0
        bare_429_retried = False
        response: httpx.Response | None = None
        for attempt in range(self.max_retries):
            response = yield make()
            code = response.status_code
            retryable = code == 429 or (code >= 500 and retry_server_errors)
            if not retryable or attempt == self.max_retries - 1:
                return response
            wait = delay
            if code == 429:
                retry_after = _retry_after(response)
                if retry_after is not None:
                    wait = min(max(wait, retry_after), MAX_RETRY_WAIT_SECONDS)
                elif bare_429_retried:
                    return response
                else:
                    bare_429_retried = True
                    wait = 1.0
            log.warning("PDS returned %s; retrying in %.1fs (%d/%d)", code, wait,
                        attempt + 1, self.max_retries)
            yield Sleep(wait)
            delay = min(delay * 2, 60.0)
        assert response is not None
        return response

    # --- session ----------------------------------------------------------------

    def _login(self) -> Flow:
        try:
            response = yield from self._backoff(
                lambda: Request("POST", self._url("com.atproto.server.createSession"),
                                json={"identifier": self.username,
                                      "password": self.app_password}),
                retry_server_errors=True)
        except httpx.TransportError as exc:
            raise BlueskyError(_transport("createSession", exc)) from exc
        _raise_for(response, "createSession")
        try:
            data = response.json()
            access_jwt, did = data["accessJwt"], data["did"]
        except (ValueError, KeyError, TypeError) as exc:
            raise BlueskyError(_describe("createSession", response, "without a session"),
                               status=response.status_code) from exc
        self._access_jwt = access_jwt
        self.did = did
        self.handle = data.get("handle", self.username)
        log.info("logged in as %s (%s)", self.handle, self.did)

    def _session(self) -> Flow:
        if self._access_jwt is None:
            yield from self._login()

    # --- posts ------------------------------------------------------------------

    def _create(self, payload: dict) -> Flow:
        try:
            return (yield from self._backoff(
                lambda: Request("POST", self._url("com.atproto.repo.createRecord"),
                                json=payload, headers=self._auth()),
                retry_server_errors=False))
        except httpx.TransportError as exc:
            raise AmbiguousWriteError(_transport("createRecord", exc)) from exc

    def _post(self, text: str, facets: list[dict] | None, *, created_at: dt.datetime | None,
              embed: dict | None, reply: ReplyRef | None) -> Flow:
        if reply is not None and not isinstance(reply, ReplyRef):
            raise TypeError("reply must be a ReplyRef; use reply_to() or ReplyRef.to()")
        yield from self._session()
        when = (created_at or dt.datetime.now(dt.timezone.utc)).astimezone(dt.timezone.utc)
        record = {
            "$type": POST_COLLECTION,
            "text": text,
            "createdAt": when.isoformat(timespec="milliseconds").replace("+00:00", "Z"),
            "langs": self.langs,
        }
        if facets:
            record["facets"] = facets
        if embed is not None:
            record["embed"] = embed
        if reply is not None:
            record["reply"] = reply.record()
        payload = {"repo": self.did, "collection": POST_COLLECTION, "record": record}

        response = yield from self._create(payload)
        if _is_expired(response):
            log.info("session expired; logging in again")
            yield from self._login()
            payload["repo"] = self.did
            response = yield from self._create(payload)

        code = response.status_code
        try:
            _raise_for(response, "createRecord", ambiguous_5xx=True)
        except AmbiguousWriteError:
            raise
        except BlueskyError:
            self._forget_blobs(record)
            raise
        try:
            data = response.json()
            uri = data["uri"]
        except (ValueError, KeyError, TypeError) as exc:
            raise AmbiguousWriteError(_describe("createRecord", response, "without a uri"),
                                      status=code) from exc
        self._keep_blobs(record)
        return PostResult(uri=uri, cid=data.get("cid"))

    def _reply_to(self, parent, text: str, facets, *, root, created_at, embed) -> Flow:
        reply = ReplyRef.to(parent, root)
        return (yield from self._post(text, facets, created_at=created_at, embed=embed,
                                      reply=reply))

    # --- mentions ---------------------------------------------------------------

    def _resolve_handle(self, handle: str) -> Flow:
        if handle in self._dids:
            return self._dids[handle]
        try:
            response = yield Request("GET", self._url("com.atproto.identity.resolveHandle"),
                                     params={"handle": handle})
        except httpx.TransportError as exc:
            raise BlueskyError(_transport("resolveHandle", exc)) from exc
        _raise_for(response, "resolveHandle")
        try:
            did = response.json()["did"]
        except (ValueError, KeyError, TypeError) as exc:
            raise BlueskyError(_describe("resolveHandle", response, "without a did"),
                               status=response.status_code) from exc
        self._dids[handle] = did
        return did

    def _mention(self, text: str, token: str, handle: str | None, after: int) -> Flow:
        facet = text_helpers.mention_facet(text, token, did="", after=after)  # checks first
        did = yield from self._resolve_handle((handle or token).lstrip("@"))
        facet["features"][0]["did"] = did
        return facet

    def _mentions(self, text: str, handles: tuple[str, ...]) -> Flow:
        facets, after = [], {}
        for handle in handles:
            facet = yield from self._mention(text, handle, None, after.get(handle, 0))
            facets.append(facet)
            after[handle] = len(text.encode("utf-8")[:facet["index"]["byteEnd"]]
                                .decode("utf-8"))
        return facets

    # --- blobs ------------------------------------------------------------------

    def _upload_blob(self, content: bytes, content_type: str, reuse: bool) -> Flow:
        mime = content_type.split(";", 1)[0].strip() or "application/octet-stream"
        known = self._blobs.get(blob_cid(content))
        if reuse and known is not None and known.get("mimeType") == mime:
            return copy.deepcopy(known)
        yield from self._session()

        def send() -> Flow:
            return (yield from self._backoff(
                lambda: Request("POST", self._url("com.atproto.repo.uploadBlob"),
                                content=content, headers=self._auth({"Content-Type": mime})),
                retry_server_errors=True))

        try:
            response = yield from send()
            if _is_expired(response):
                log.info("session expired; logging in again")
                yield from self._login()
                response = yield from send()
        except httpx.TransportError as exc:
            raise BlueskyError(_transport("uploadBlob", exc)) from exc
        _raise_for(response, "uploadBlob")
        try:
            blob = response.json()["blob"]
        except (ValueError, KeyError, TypeError) as exc:
            raise BlueskyError(_describe("uploadBlob", response, "without a blob"),
                               status=response.status_code) from exc
        link = _blob_link(blob)
        if link:
            self._uploaded[link] = copy.deepcopy(blob)
        return blob

    def _keep_blobs(self, record: object) -> None:
        """A write using these blobs succeeded: they're safe to reuse."""
        for link in _blob_links(record):
            if link in self._uploaded:
                self._blobs[link] = self._uploaded.pop(link)

    def _forget_blobs(self, record: object) -> None:
        """A write using these blobs was refused: perhaps one was discarded."""
        for link in _blob_links(record):
            self._blobs.pop(link, None)

    # --- profile ----------------------------------------------------------------
    #
    # Unlike a post, the profile is state, not an event: writing it twice to
    # the same values is harmless. So these calls are simply retried (by the
    # caller, next run) after any failure, ambiguous or not. A hand edit made
    # between our read and our write is refused rather than overwritten, by
    # `swapRecord`.

    def _authed(self, make) -> Flow:
        """Send `make(headers)` with the session, logging in again once if it
        has expired. Every failure is a `BlueskyError`."""
        yield from self._session()
        try:
            response = yield make(self._auth())
            if _is_expired(response):
                log.info("session expired; logging in again")
                yield from self._login()
                response = yield make(self._auth())
        except httpx.TransportError as exc:
            raise BlueskyError(_transport("profile", exc)) from exc
        return response

    def _profile_record(self) -> Flow:
        """The profile record as it stands, and the CID to swap against.

        A missing record is an empty one carrying only `$type`; a profile
        that exists but cannot be read is a `BlueskyError`, so a caller never
        overwrites a record it failed to understand."""
        r = yield from self._authed(lambda h: Request(
            "GET", self._url("com.atproto.repo.getRecord"), headers=h,
            params={"repo": self.did, "collection": PROFILE_COLLECTION, "rkey": "self"}))
        if r.status_code == 400 and _xrpc_error(r) == "RecordNotFound":
            return {"$type": PROFILE_COLLECTION}, None
        if r.status_code >= 400:
            _raise_for(r, "getRecord profile")
        try:
            data = r.json()
            return dict(data["value"]), data.get("cid")
        except (ValueError, KeyError, TypeError) as exc:
            raise BlueskyError(_describe("getRecord profile", r, "unreadable"),
                               status=r.status_code) from exc

    def _update_profile(self, display_name: str | None, description: str | None,
                        avatar: bytes | None, self_labels: list[str] | None) -> Flow:
        if all(v is None for v in (display_name, description, avatar, self_labels)):
            raise ValueError(
                "update_profile needs display_name, description, avatar or self_labels")
        if self_labels is not None and not all(isinstance(v, str) and v
                                               for v in self_labels):
            raise ValueError("self_labels must be non-empty strings")
        record, swap = yield from self._profile_record()
        before = copy.deepcopy(record)
        if display_name is not None:
            record["displayName"] = display_name
        if description is not None:
            record["description"] = description
        if self_labels is not None:
            if self_labels:
                record["labels"] = {"$type": SELF_LABELS,
                                    "values": [{"val": v} for v in self_labels]}
            else:
                record.pop("labels", None)
        old_avatar = _blob_link(record.get("avatar"))
        if avatar is not None and old_avatar != blob_cid(avatar):
            record["avatar"] = yield from self._upload_blob(avatar, "image/png", True)
        if record == before:
            return False
        payload = {"repo": self.did, "collection": PROFILE_COLLECTION, "rkey": "self",
                   "record": record}
        if swap:
            # Refuse to write if the profile changed since we read it (say,
            # someone edited the bio by hand): next run reads it afresh.
            payload["swapRecord"] = swap
        r = yield from self._authed(lambda h: Request(
            "POST", self._url("com.atproto.repo.putRecord"), json=payload, headers=h))
        try:
            _raise_for(r, "putRecord profile")
        except BlueskyError:
            self._forget_blobs(record)
            raise
        self._keep_blobs(record)
        new_avatar = _blob_link(record.get("avatar"))
        if old_avatar and old_avatar != new_avatar:
            # The PDS discards a blob no record uses any more, and only the
            # profile used this one (inferred): don't hand it out again.
            self._blobs.pop(old_avatar, None)
        return True

    # --- reads ------------------------------------------------------------------
    #
    # A read changes nothing, so unlike a write it is retried after a 5xx or a
    # transport error. Every attempt waits its turn at the process-wide
    # limiter first. A 429 follows the write rules: Retry-After honoured
    # (capped), a bare one retried once and then raised as RateLimitedError.

    def _read(self, method: str, params: dict, *, auth: bool, host: str | None = None) -> Flow:
        """GET `method`, from the PDS with the session when `auth`, else from
        `host` (default: the public AppView) with no credentials."""
        base = self.pds if auth else (host or self.appview)
        url = f"{base}/xrpc/{method}"
        query = {k: v for k, v in params.items() if v is not None}
        if auth:
            yield from self._session()
        delay = 1.0
        bare_429_retried = False
        relogged = False
        attempt = 0
        while True:
            attempt += 1
            wait = self.read_limiter.reserve()
            if wait > 0:
                yield Sleep(wait)
            last = attempt >= self.max_retries
            try:
                response = yield Request("GET", url, params=query,
                                         headers=self._auth() if auth else {})
            except httpx.TransportError as exc:
                if last:
                    raise BlueskyError(_transport(method, exc)) from exc
                log.warning("%s transport error (%s); retrying in %.1fs (%d/%d)", method,
                            type(exc).__name__, delay, attempt, self.max_retries)
                yield Sleep(delay)
                delay = min(delay * 2, 60.0)
                continue
            code = response.status_code
            if auth and not relogged and _is_expired(response):
                log.info("session expired; logging in again")
                yield from self._login()
                relogged = True
                attempt -= 1      # the expired try doesn't count
                continue
            if code < 400:
                try:
                    return response.json()
                except ValueError as exc:
                    raise BlueskyError(_describe(method, response, "unreadable"),
                                       status=code) from exc
            retryable = code == 429 or code >= 500
            if not retryable or last:
                _raise_for(response, method)
            pause = delay
            if code == 429:
                retry_after = _retry_after(response)
                if retry_after is not None:
                    pause = min(max(pause, retry_after), MAX_RETRY_WAIT_SECONDS)
                elif bare_429_retried:
                    _raise_for(response, method)
                else:
                    bare_429_retried = True
                    pause = 1.0
            log.warning("%s returned %s; retrying in %.1fs (%d/%d)", method, code, pause,
                        attempt, self.max_retries)
            yield Sleep(pause)
            delay = min(delay * 2, 60.0)

    @staticmethod
    def _page(data: object, key: str, method: str) -> Page:
        if not isinstance(data, dict) or not isinstance(data.get(key), list):
            raise BlueskyError(f"{method} reply without {key}")
        cursor = data.get("cursor")
        return Page(items=data[key], cursor=cursor if isinstance(cursor, str) else None)

    def _get_timeline(self, limit: int, cursor: str | None) -> Flow:
        data = yield from self._read("app.bsky.feed.getTimeline",
                                     {"limit": limit, "cursor": cursor}, auth=True)
        return self._page(data, "feed", "getTimeline")

    def _get_author_feed(self, actor: str, limit: int, cursor: str | None,
                         filter: str | None) -> Flow:
        data = yield from self._read("app.bsky.feed.getAuthorFeed",
                                     {"actor": actor, "limit": limit, "cursor": cursor,
                                      "filter": filter}, auth=False)
        return self._page(data, "feed", "getAuthorFeed")

    def _get_profile(self, actor: str) -> Flow:
        data = yield from self._read("app.bsky.actor.getProfile", {"actor": actor},
                                     auth=False)
        if not isinstance(data, dict) or "did" not in data:
            raise BlueskyError("getProfile reply without a did")
        return data

    def _get_profiles(self, actors: list[str]) -> Flow:
        if not 1 <= len(actors) <= 25:
            raise ValueError("getProfiles takes 1 to 25 actors")
        data = yield from self._read("app.bsky.actor.getProfiles", {"actors": list(actors)},
                                     auth=False)
        return self._page(data, "profiles", "getProfiles").items

    def _list_records(self, collection: str, repo: str | None, limit: int,
                      cursor: str | None) -> Flow:
        if repo is None:
            yield from self._session()
            repo = self.did
        data = yield from self._read("com.atproto.repo.listRecords",
                                     {"repo": repo, "collection": collection, "limit": limit,
                                      "cursor": cursor}, auth=False, host=self.pds)
        return self._page(data, "records", "listRecords")
