"""A minimal Bluesky PDS client: createSession, createRecord, uploadBlob and
the profile record, no SDK.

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

Extracted from bigpipebot and Profane Town Crier, 2026-11. Sync only: speedcam's
async client is deliberately not served by this (see the README).
"""

from __future__ import annotations

import base64
import copy
import datetime as dt
import hashlib
import logging
import re
import time
from collections import OrderedDict
from dataclasses import dataclass

import httpx

from . import text as text_helpers

log = logging.getLogger(__name__)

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


class BlueskyClient:
    def __init__(self, pds: str, username: str, app_password: str, *, langs: list[str],
                 timeout: float = 30.0, max_retries: int = 4,
                 client: httpx.Client | None = None):
        """`langs` has no default on purpose: the bots differ (en-GB, en-US), and
        a default would be silently wrong for one of them."""
        self.pds = pds.rstrip("/")
        self.langs = list(langs)
        self.username = username
        self.app_password = app_password
        self.max_retries = max_retries
        self._client = client or httpx.Client(timeout=timeout)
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

    def _post_with_backoff(self, url: str, payload: dict | None, headers: dict | None = None, *,
                           retry_server_errors: bool, content: bytes | None = None
                           ) -> httpx.Response:
        """POST `payload` as JSON, or raw `content` when given.

        A 429 with Retry-After is retried, waiting that long (capped). A bare
        429 is retried once, after a second, in case it was a burst limit;
        a second bare 429 is returned for the caller to raise."""
        delay = 1.0
        bare_429_retried = False
        response: httpx.Response | None = None
        for attempt in range(self.max_retries):
            if content is not None:
                response = self._client.post(url, content=content, headers=headers or {})
            else:
                response = self._client.post(url, json=payload, headers=headers or {})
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
            time.sleep(wait)
            delay = min(delay * 2, 60.0)
        assert response is not None
        return response

    @staticmethod
    def _is_expired(response: httpx.Response) -> bool:
        if response.status_code == 401:
            return True
        if response.status_code != 400:
            return False
        try:
            body = response.json()
        except ValueError:
            return False
        return isinstance(body, dict) and body.get("error") in {"ExpiredToken", "InvalidToken"}

    def login(self) -> None:
        """Start a session. Every failure raises `BlueskyError`, never
        `AmbiguousWriteError` or an httpx exception: createSession writes
        nothing, so it is always safe to try again (from v0.2.1)."""
        try:
            response = self._post_with_backoff(
                self._url("com.atproto.server.createSession"),
                {"identifier": self.username, "password": self.app_password},
                retry_server_errors=True,
            )
        except httpx.TransportError as exc:
            raise BlueskyError(_transport("createSession", exc)) from exc
        _raise_for(response, "createSession")
        try:
            data = response.json()
            access_jwt, did = data["accessJwt"], data["did"]
        except (ValueError, KeyError, TypeError) as exc:
            raise BlueskyError(
                _describe("createSession", response, "without a session"),
                status=response.status_code,
            ) from exc
        self._access_jwt = access_jwt
        self.did = did
        self.handle = data.get("handle", self.username)
        log.info("logged in as %s (%s)", self.handle, self.did)

    def _create(self, payload: dict) -> httpx.Response:
        try:
            return self._post_with_backoff(
                self._url("com.atproto.repo.createRecord"),
                payload,
                {"Authorization": f"Bearer {self._access_jwt}"},
                retry_server_errors=False,
            )
        except httpx.TransportError as exc:
            raise AmbiguousWriteError(_transport("createRecord", exc)) from exc

    def post(self, text: str, facets: list[dict] | None = None, *,
             created_at: dt.datetime | None = None, embed: dict | None = None,
             reply: ReplyRef | None = None) -> PostResult:
        """`created_at` backdates the record (backfill only); default now.
        `embed` is passed through as the record's embed, e.g. an
        `app.bsky.embed.images` holding blobs from `upload_blob`.
        `reply` makes the post a reply; `reply_to` is the convenient form."""
        if reply is not None and not isinstance(reply, ReplyRef):
            raise TypeError("reply must be a ReplyRef; use reply_to() or ReplyRef.to()")
        if self._access_jwt is None:
            self.login()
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

        response = self._create(payload)
        if self._is_expired(response):
            log.info("session expired; logging in again")
            self.login()
            payload["repo"] = self.did
            response = self._create(payload)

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
        return self.post(text, facets, created_at=created_at, embed=embed,
                         reply=ReplyRef.to(parent, root))

    # --- mentions -------------------------------------------------------------

    def resolve_handle(self, handle: str) -> str:
        """The DID for `handle`, cached for the life of the client.

        A mention facet carries the target's DID, not its handle, so a bot
        that addresses another account has to resolve it first. A 429 is
        raised rather than retried: the answer never changes, the cache makes
        it one call, and the caller's next tick can try again."""
        if handle in self._dids:
            return self._dids[handle]
        try:
            response = self._client.get(self._url("com.atproto.identity.resolveHandle"),
                                        params={"handle": handle})
        except httpx.TransportError as exc:
            raise BlueskyError(_transport("resolveHandle", exc)) from exc
        _raise_for(response, "resolveHandle")
        try:
            did = response.json()["did"]
        except (ValueError, KeyError, TypeError) as exc:
            raise BlueskyError(
                _describe("resolveHandle", response, "without a did"),
                status=response.status_code) from exc
        self._dids[handle] = did
        return did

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
        facet = text_helpers.mention_facet(text, token, did="", after=after)  # checks first
        did = self.resolve_handle((handle or token).lstrip("@"))
        facet["features"][0]["did"] = did
        return facet

    def mentions(self, text: str, *handles: str) -> list[dict]:
        """One facet per handle, in the order given, each written as `@handle`
        in the text. A handle given twice marks its next occurrence, not the
        first one again. See `mention`."""
        facets, after = [], {}
        for handle in handles:
            facet = self.mention(text, handle, after=after.get(handle, 0))
            facets.append(facet)
            end = len(text.encode("utf-8")[:facet["index"]["byteEnd"]].decode("utf-8"))
            after[handle] = end
        return facets

    # --- blobs ----------------------------------------------------------------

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
        mime = content_type.split(";", 1)[0].strip() or "application/octet-stream"
        cid = blob_cid(content)
        known = self._blobs.get(cid)
        if reuse and known is not None and known.get("mimeType") == mime:
            return copy.deepcopy(known)
        if self._access_jwt is None:
            self.login()

        def send() -> httpx.Response:
            return self._post_with_backoff(
                self._url("com.atproto.repo.uploadBlob"), None,
                {"Authorization": f"Bearer {self._access_jwt}", "Content-Type": mime},
                retry_server_errors=True, content=content)

        try:
            response = send()
            if self._is_expired(response):
                log.info("session expired; logging in again")
                self.login()
                response = send()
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

    # --- profile -------------------------------------------------------------
    #
    # Unlike a post, the profile is state, not an event: writing it twice to
    # the same values is harmless. So these calls are simply retried (by the
    # caller, next run) after any failure, ambiguous or not. A hand edit made
    # between our read and our write is refused rather than overwritten, by
    # `swapRecord`.

    def _authed(self, send) -> httpx.Response:
        if self._access_jwt is None:
            self.login()
        try:
            response = send({"Authorization": f"Bearer {self._access_jwt}"})
            if self._is_expired(response):
                log.info("session expired; logging in again")
                self.login()
                response = send({"Authorization": f"Bearer {self._access_jwt}"})
        except httpx.TransportError as exc:
            raise BlueskyError(_transport("profile", exc)) from exc
        return response

    def _profile_record(self) -> tuple[dict, str | None]:
        """The profile record as it stands, and the CID to swap against.

        A missing record is an empty one carrying only `$type`; a profile
        that exists but cannot be read is a `BlueskyError`, so a caller never
        overwrites a record it failed to understand."""
        r = self._authed(lambda h: self._client.get(
            self._url("com.atproto.repo.getRecord"), headers=h,
            params={"repo": self.did, "collection": PROFILE_COLLECTION, "rkey": "self"}))
        if r.status_code == 400 and "RecordNotFound" in r.text:
            return {"$type": PROFILE_COLLECTION}, None
        if r.status_code >= 400:
            _raise_for(r, "getRecord profile")
        try:
            data = r.json()
            return dict(data["value"]), data.get("cid")
        except (ValueError, KeyError, TypeError) as exc:
            raise BlueskyError(_describe("getRecord profile", r, "unreadable"),
                               status=r.status_code) from exc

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
        if all(v is None for v in (display_name, description, avatar, self_labels)):
            raise ValueError(
                "update_profile needs display_name, description, avatar or self_labels")
        if self_labels is not None and not all(isinstance(v, str) and v
                                               for v in self_labels):
            raise ValueError("self_labels must be non-empty strings")
        record, swap = self._profile_record()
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
            record["avatar"] = self.upload_blob(avatar, "image/png")
        if record == before:
            return False
        payload = {"repo": self.did, "collection": PROFILE_COLLECTION, "rkey": "self",
                   "record": record}
        if swap:
            # Refuse to write if the profile changed since we read it (say,
            # someone edited the bio by hand): next run reads it afresh.
            payload["swapRecord"] = swap
        r = self._authed(lambda h: self._client.post(
            self._url("com.atproto.repo.putRecord"), json=payload, headers=h))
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

    def close(self) -> None:
        self._client.close()

    def __enter__(self) -> BlueskyClient:
        return self

    def __exit__(self, *exc: object) -> None:
        self.close()
