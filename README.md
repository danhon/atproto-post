# atproto-post

A minimal Bluesky PDS client for posting bots, sync or async: log in, post
(with link, tag and mention facets, replies and image embeds), upload a blob,
set the profile (display name, bio, picture, self-labels), and a few
rate-limited reads. XRPC over `httpx`, no SDK.

It was extracted in 2026-11 from two bots that each had their own copy,
[Profane Town Crier](https://github.com/danhon/profane-town-crier) and
[bigpipebot](https://github.com/danhon/bigpipebot). The rules it follows are
the fleet's atproto conventions: "Bluesky clients" in `danhon/reverse-proxy`,
`docs-site/docs/services/bluesky-clients.md`.

```python
from atproto_post import AmbiguousWriteError, BlueskyClient, BlueskyError, images_embed

with BlueskyClient("https://bsky.social", "bot.bsky.social", app_password,
                   langs=["en-US"]) as client:
    try:
        result = client.post("Hello", facets=None)   # PostResult(uri, cid)
    except AmbiguousWriteError:
        ...  # may have been posted: record it as done-or-unknown, never retry
    except BlueskyError:
        ...  # refused, nothing written: safe to try again next tick

    # An image post: upload first, then reference the blob in the embed.
    # Alt text is required, and the size lets Bluesky lay it out uncropped.
    blob = client.upload_blob(jpeg_bytes, "image/jpeg")
    client.post("A bird", embed=images_embed([(blob, "A heron on a piling", (800, 600))]))

    # The profile, keeping every field not named. `None` means unchanged;
    # `""` clears a text field.
    client.update_profile(display_name="Bird Bot", description="Birds, hourly")
    client.update_profile(avatar=png_bytes)
```

## Async

`AsyncBlueskyClient` is the same client for asyncio code: the same methods,
awaited, and the same rules. A wait for a `Retry-After` awaits, so it never
blocks the event loop. Calling the sync client from inside a running loop
would block it for up to five minutes.

```python
from atproto_post import AsyncBlueskyClient

async with AsyncBlueskyClient(pds, handle, app_password, langs=["en"]) as client:
    result = await client.post("Hello", facets)
```

Both clients share one core (`atproto_post/_core.py`). Every operation there
is a generator that yields the requests and waits it needs, and the two
clients only carry them out. So what's retried, what's ambiguous and when a
session has expired are decided once, and one table of tests runs against
both clients. The public methods are declared once too
(`atproto_post/_ops.py`: signature, docstring, which flow), and each client
gets them from there, plain or `async`; a test fails if the two ever differ
in signature. Calls on one async client run one at a time: they share its
session and blob memory, so concurrent first posts log in once, not once
each.

## Replies and mentions

A reply needs both the thread's first post (`root`) and the post being
answered (`parent`), as strong refs. `reply_to` fills them in: with `root`
left out it assumes the parent is the thread's first post.

```python
result = client.post("The tug Sarah is upriver", facets)
client.reply_to(result, "She's all yours, Fremont")            # root == result
client.reply_to(second, "...", root=result)                   # a reply to a reply
```

A mention facet carries the target's **DID**, not its handle, so the text and
the facet have to agree. Write the `@handle` into the text, then ask for the
facet; handles are resolved once per client and cached. Offsets are computed
over UTF-8 bytes, so em dashes and accented names do not shift them.

```python
text = "oooh, a 27 m tug upriver — go get her, @fremontbridge"
client.post(text, client.mentions(text, "fremontbridge"))
```

Both raise `ValueError` for a caller mistake that would otherwise post
something quietly wrong: a reply with no `cid`, or a mention whose text does
not contain the handle.

A short name in the text can mention a longer handle: the text shows the
token, the facet carries the DID the handle resolves to.

```python
client.mention("over to you, @bnsf51", "bnsf51", handle="bnsf51.example.com")
```

## Length and facets

Pure functions, no network (`from atproto_post import ...`):

| Helper | What it gives |
|---|---|
| `graphemes(text)`, `fits(text, limit=300)` | The length Bluesky counts. `len()` counts code points, so a flag or an emoji with a skin tone counts double or more |
| `link(text, needle, uri, after=0)` | A link facet over the first `needle`: a footer's "About me", a vessel's name |
| `links_in(text, targets=None)` | A link facet for each `http(s)://` URL written in the text. Bluesky doesn't link a URL without one. `targets` maps a URL as written to the one the facet points at, so tracking stays out of the text |
| `tag(text, "#name")` | A hashtag facet |
| `mention_facet(text, token, did)` | A mention when the DID is already known (`client.mention` resolves it) |
| `post_url(uri, handle=None)` | The post's `bsky.app` address; by DID unless a handle is given |
| `byte_index(text, start, end)` | The facet `index` for a character range, for anything not covered above |

All of them take character positions and turn them into UTF-8 byte offsets,
which is what a facet's `index` is. Each raises `ValueError` when the text
doesn't contain what it was asked to mark, before any request. A `@mention`
or `#tag` has to stand as a whole word: `@pipe` isn't found in `@pipeline`.

```python
from atproto_post import fits, link, links_in

text = f"{body} · About me · The numbers"
assert fits(text)
client.post(text, [link(text, "About me", ABOUT_URL), link(text, "The numbers", DATA_URL)])
```

## Reads

A few reads, for bots that need to look before they post (from `v0.10.0`):

| Method | From | Returns |
|---|---|---|
| `get_timeline(limit=, cursor=)` | the PDS, with the session | `Page` of feed items |
| `get_author_feed(actor, limit=, cursor=, filter=)` | the public AppView | `Page` of feed items |
| `get_profile(actor)`, `get_profiles([...])` (up to 25) | the public AppView | profile views |
| `list_records(collection, repo=None, limit=, cursor=)` | the PDS, no credentials | `Page` of records (default: this account's) |

A `Page` has `.items` and `.cursor`. Pass the cursor back for the next page;
it's `None` after the last one.

**Every read waits its turn at one limiter per process**, 3 requests a
second by default: `shared_read_limiter()`. The AppView's budget (3,000
requests per 5 minutes) is per IP, so every app on the box shares it, and a
limiter per client would multiply by the number of clients. Sync and async
clients in one process share the same limiter. To change the rate, set
`shared_read_limiter().rate`. To give one client its own budget, pass
`read_limiter=RateLimiter(rate)`, but then it isn't counted against the
others.

**A read is retried where a write isn't.** It changes nothing, so a `5xx` or
a transport error is retried with backoff, up to `max_retries`. A `429`
follows the write rules (`Retry-After` honoured; a bare one retried once,
then `RateLimitedError`). An expired session logs in again once. Anything
else raises a `BlueskyError`, never `AmbiguousWriteError`.

## Reuse sessions across runs

Both clients accept an optional `session` and an `on_session` callback. Load a
saved `Session` at startup. Persist the session in the callback whenever a
login or refresh returns new tokens. Calling `login()` with a saved session
checks its account at the PDS. A request rejected with an expired access
token refreshes the session and then retries once. A rejected refresh token
allows a fresh login. A refresh timeout or server error leaves recovery to a
later invocation.

The session contains bearer credentials. Use private storage, replace the
saved value atomically, and serialize use of the same refresh token across
processes. The callback runs before the client uses the returned tokens.

## What it does with failures

| Response | `login` (createSession) | `post` (createRecord) | `upload_blob` | `update_profile` (getRecord, putRecord) |
|---|---|---|---|---|
| `429` with `Retry-After` | Retried, waiting that long (capped at 5 min); then `RateLimitedError` | Same | Same | Same |
| `429` without `Retry-After` | Retried once after 1 s, then `RateLimitedError` (`retry_after=None`) | Same | Same | Same |
| `5xx` | Retried | `AmbiguousWriteError`, not retried | Retried (a blob is harmless to upload twice) | `BlueskyError` (the next run tries again) |
| Transport error (timeout, reset) | `BlueskyError` (nothing was written) | `AmbiguousWriteError` | `BlueskyError` | `BlueskyError` |
| `2xx` with no readable session | `BlueskyError` | — | — | — |
| `2xx` with no readable `uri` | — | `AmbiguousWriteError` | — | `BlueskyError` (an unreadable profile) |
| `400 ExpiredToken`/`InvalidToken`, or `401` | — | One re-login, one retry | One re-login, one retry | One re-login, one retry |
| Other `4xx` | `BlueskyError` | `BlueskyError` | `BlueskyError` | `BlueskyError` (a missing profile is an empty one) |

**An ambiguous write is the caller's problem, deliberately.** The PDS may have
committed the record and then failed to say so. Retrying would risk a
duplicate on a public timeline, which can't be undone. Missing one post can be
recovered from. So the library never retries it, and the app has to record
that slot or row as attempted. `AmbiguousWriteError` subclasses
`BlueskyError`. If you catch it, catch it first.

**Nothing else escapes.** Every failure of `login`, `post`, `reply_to`,
`resolve_handle`, `upload_blob`, `set_avatar` and `update_profile` is a
`BlueskyError` or its subclass, so
`except BlueskyError` is a
complete handler. This matters inside `post`, which logs in again by itself
when the session expires (about every two hours): a network blip during that
login is a refusal, not an ambiguous write. Before v0.2.1 it escaped as a raw
`httpx.TransportError`, which bigpipebot's ledger recorded as `unknown` and so
never posted.

**A 429 without a `Retry-After` is not retried for long.** On 2026-11-11
bsky.social refused every `uploadBlob` from BlueBirdNET for hours with a bare
429. Its `RateLimit-*` headers described the general per-IP budget (2999
of 3000 left), not the limit that was hit, so the library doesn't read them.
Retrying at 1, 2 and 4 seconds made four calls per post into a cap that
wasn't going to lift, and kept the bot pressed against it. Now a bare 429 is
retried once, in case it was a burst, and then raised as `RateLimitedError`
with `retry_after=None`. That means "not soon": back off for a long while,
for example skip pictures for an hour, rather than trying again next tick.

**Test the exception, not its message.** Every `BlueskyError` carries
`.status`, the HTTP status, or `None` for a transport error or an unreadable
reply, and `.error`, the XRPC error name (`ExpiredToken`,
`RateLimitExceeded`, ...) or `None`. `RateLimitedError` (a `BlueskyError`,
never ambiguous) adds `.retry_after`, in seconds or `None`.

**The message is safe to log.** It names the call, the status and the error
name, `createRecord HTTP 500 (InternalServerError)`, or the exception type for
a transport error, `createRecord transport error (ReadTimeout)`. It never
holds the response body (from `v0.6.0`): apps log `str(exc)`, and a body can
echo what was sent. The transport exception is chained as `__cause__`.

**Don't upload the same picture twice.** Uploading again is harmless, but
uploads are capped separately from posts. Within one client, `upload_blob`
remembers the ref of any blob a record it wrote is using, and hands that ref
back for the same bytes without a request (from `v0.8.0`). It doesn't reuse a
blob no record uses yet: the PDS discards those. If a write that reused a ref
is refused, the ref is forgotten and the next call uploads afresh.
`reuse=False` always uploads.

To reuse across restarts, keep the ref yourself, keyed by `blob_cid(content)`,
the CID the PDS will assign (CIDv1, raw, sha256, base32), and put it straight
into the next record. A record may reference a blob another record already
uses. Checked live on 2026-11-11: the CIDs of BlueBirdNET's cached pictures
match the blobs on its posts.

**Pictures.** `images_embed(images)` builds the embed from one to four
`(blob, alt, (width, height))` tuples or `Image(blob, alt, width, height)`.
Empty alt text is a `ValueError`, and `aspectRatio` is always written: without
it Bluesky shows the picture cropped to a square until it loads. Measure and
resize in the app; the library has no imaging dependency.

**The profile is state, not an event.** Writing the same name, bio or
picture twice is harmless, so any failure is safe to retry on the next run.
`update_profile` reads the record, changes only the fields it was given, and
writes it back with `swapRecord`, so a hand edit made between the read and the
write is refused rather than overwritten (`BlueskyError`, status `400`), and
the caller's next run reads the record afresh. `set_avatar(png)` is
`update_profile(avatar=png)`.

From `v0.8.0` it returns whether it wrote, and writes nothing when the profile
already says what was asked. An avatar is compared by the CID of its bytes, so
the same picture isn't uploaded again, and a bot can set its avatar on every
run. A picture that was replaced is uploaded afresh if it comes back: the PDS
discards a blob no record uses.

`self_labels=["bot"]` sets the profile's self-labels (`[]` clears them).
atproto's [bot guide](https://atproto.com/guides/bot-tutorial) recommends a
`bot` self-label for automated accounts. Bluesky's moderation docs don't list
`bot` among the values the app acts on, so it may not show anywhere yet.

There is no client-side length check on the name or bio: the PDS refuses an
over-long one.

## Logging

The library logs to the `atproto_post.client` logger and never configures
logging itself: no handlers, no levels. What it says:

| Level | When |
|---|---|
| `INFO` | `logged in as <handle> (<did>)`; `session expired, renewing` |
| `WARNING` | `<call> returned <code>; retrying in <n>s (<attempt>/<max>)`, on a `429` (any call but `resolve_handle`; once only without `Retry-After`) or a `5xx` (`login`, `upload_blob`, reads); `<call> transport error (<type>); retrying ...` on a read |

**It doesn't log post outcomes.** Posted, refused and ambiguous all come back
to the caller, as a `PostResult` or an exception. The app logs them, because
only the app knows which slot, detection or ledger row the post was for. If
the library logged them too, every outcome would appear twice.

**Quiet httpx in the app.** httpx logs every request at `INFO`
(`HTTP Request: POST https://bsky.social/xrpc/... "HTTP/1.1 200 OK"`), so an
app logging at `INFO` gets one extra line per call. A post with an image is
two calls. The library leaves this alone, because it would mean changing
another package's logging behind the app's back. Add this where the app sets
up logging:

```python
logging.getLogger("httpx").setLevel(logging.WARNING)
logging.getLogger("httpcore").setLevel(logging.WARNING)
```

Leave them at `INFO` while debugging a call.

**Count degradations; don't just log them.** If a bot carries on without
something (a picture, a facet), log it, and also count it in whatever
health line the bot writes. One bot here logged a warning on every post for
two months while its pictures were missing, and nobody saw it.

## Not in scope

Scheduling, deduplication, ledgers, templating (building the sentence; the
facets and length check above are in) and dry-run all live in the apps.
That's where the bots differ. So do reads beyond the few above, image
resizing (no imaging dependency), and logging setup.

## Versions

- `v0.11.0` (2026-12-03): sync and async clients can resume a saved session and
  refresh its tokens. Every call runs under one call policy (atproto-post#7).
  **Behaviour change:** `update_profile` and `set_avatar` now retry a `429`
  like every other call (`Retry-After` honoured; a bare one retried once),
  where before they raised it at once. Retry log lines name the call
  (`createRecord returned 429; ...`), not `PDS returned 429; ...`.
- `v0.10.0` (2026-12-02): reads: `get_timeline`, `get_author_feed`,
  `get_profile(s)` and `list_records`, returning `Page`s, all through one
  process-wide `RateLimiter` (`shared_read_limiter()`, 3/s). Additive.
- `v0.9.0` (2026-12-02): `AsyncBlueskyClient` (`atproto_post.aio`), sharing
  one core of generator flows with `BlueskyClient`, which is now a thin
  driver over it. Additive; the sync client behaves as before and passes
  the same tests. For speedcam and shipbot.
- `v0.8.0` (2026-12-02): `images_embed` / `Image` (alt text required,
  `aspectRatio` always); `upload_blob` reuses refs a written record uses
  (`reuse=False` to opt out); `update_profile` skips an unchanged profile
  and an unchanged avatar, returns whether it wrote, and takes
  `self_labels`. **Behaviour change:** `update_profile` no longer writes, or
  uploads, when nothing would change.
- `v0.7.0` (2026-12-02): text helpers: `graphemes`, `fits`, `link`,
  `links_in`, `tag`, `mention_facet`, `post_url`, `byte_index`;
  `client.mention(text, token, handle=)` for a short token. Adds the `regex`
  dependency (grapheme segmentation). A mention token now has to stand as a
  whole word; before, `@pipe` matched inside `@pipeline`. Otherwise additive.
- `v0.6.0` (2026-12-02): error messages never carry the response body;
  `.error` holds the XRPC error name. **Message change only:** code that
  tests `.status` or the exception class needs no change.
- `v0.5.0` (2026-11-27): replies and mentions: `reply_to`, `ReplyRef`,
  `PostRef`, `resolve_handle` (cached per client), `mention`/`mentions`.
  Additive. For shipbot.
- `v0.4.0` (2026-11-26): `update_profile(display_name=, description=, avatar=)`,
  which changes only the fields named and keeps the rest of the profile
  record; `set_avatar` now goes through it, behaviour unchanged. Additive. For
  Profane Town Crier's third instance.
- `v0.3.0` (2026-11-11): `RateLimitedError` (with `retry_after`), `.status` on
  every `BlueskyError`, and `blob_cid()`. **Behaviour change:** a 429 without
  `Retry-After` is retried once, not up to `max_retries` times, then raised.
  Code that catches `BlueskyError` needs no change. For BlueBirdNET.
- `v0.2.1` (2026-11-11): every login failure (transport error, malformed reply) is a
  `BlueskyError`, including the re-login inside `post`; `Retry-After` capped at
  5 minutes; an unreadable profile in `set_avatar` is a `BlueskyError`. Fixes only.
- `v0.2.0` (2026-11-10): `upload_blob`, and `post(..., embed=...)`. Additive. For BlueBirdNET.
- `v0.1.0` (2026-11-10): extracted from bigpipebot and Profane Town Crier.

## Using it from an app

Pin a tag's tarball. The fleet's Docker build images have no `git`, so a
git dependency would fail inside `docker compose build`:

```toml
dependencies = [
    "atproto-post @ https://github.com/danhon/atproto-post/archive/refs/tags/v0.11.0.tar.gz",
]
```

`uv.lock` records the tarball's hash. **Never move or re-push a tag:**
every app pinned to it would fail its next `--frozen` build. Release a new
one instead and run `uv lock --upgrade-package atproto-post` in the apps that
want it.

To work on the library and an app together, `uv add --editable
../atproto-post` in the app, and don't commit that.

## Releases

```bash
make tag VERSION=0.11.0   # bump pyproject and uv.lock, check, commit, tag
git push origin main v0.11.0
```

`make tag` refuses a dirty tree, bumps the version, re-locks, runs
`make release-check` (lock matches pyproject, `uv sync --locked`, the tests, a
clean tree below the new commit), and tags only if all of it passes. It exists
because `v0.4.0` was cut from a tree whose `uv.lock` still said `0.3.0`, so the
tag's own CI run failed and now points at a red commit for good
([#1](https://github.com/danhon/atproto-post/issues/1)). A newer `uv` may
rewrite the lockfile's format during that re-lock; that is a one-off diff, not
a problem.

To tag by hand, run `make release-check` first — it is the same checks.

## Tests

```bash
uv run pytest -q
```

No network: every request is served by `httpx.MockTransport`. The client
tests run twice, once per client (`tests/conftest.py`). CI runs them on every
push.

## License

MIT (see [LICENSE](LICENSE)). You're welcome to use it in your own bots;
pin a tag as above. No support is promised.
