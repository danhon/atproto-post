"""Image embeds, blob reuse, and the profile's avatar and self-labels (v0.8.0)."""

from __future__ import annotations

import json

import httpx
import pytest

from atproto_post import BlueskyClient, BlueskyError, Image, blob_cid, images_embed
from atproto_post import _core as core_module
from atproto_post import client as client_module

from .conftest import make_client

SESSION = {"accessJwt": "jwt-1", "did": "did:plc:abc", "handle": "pipe.test"}
CREATED = {"uri": "at://did:plc:abc/app.bsky.feed.post/1", "cid": "cid1"}


@pytest.fixture(autouse=True)
def no_sleep(monkeypatch):
    monkeypatch.setattr(client_module.time, "sleep", lambda s: None)


def _ref(content: bytes, mime: str = "image/png") -> dict:
    return {"$type": "blob", "ref": {"$link": blob_cid(content)}, "mimeType": mime,
            "size": len(content)}


class Server:
    """A PDS that answers like the real one, and remembers what it was asked."""

    def __init__(self, profile: dict | None = None):
        self.calls: list[str] = []
        self.profile = profile
        self.puts: list[dict] = []
        self.creates: list[dict] = []
        self.refuse_create = False
        self.refuse_put = False

    def __call__(self, request: httpx.Request) -> httpx.Response:
        method = request.url.path.rsplit(".", 1)[-1]
        self.calls.append(method)
        if method == "createSession":
            return httpx.Response(200, json=SESSION)
        if method == "uploadBlob":
            mime = request.headers["content-type"]
            return httpx.Response(200, json={"blob": _ref(request.content, mime)})
        if method == "createRecord":
            if self.refuse_create:
                return httpx.Response(400, json={"error": "InvalidRequest"})
            self.creates.append(json.loads(request.content))
            return httpx.Response(200, json=CREATED)
        if method == "getRecord":
            if self.profile is None:
                return httpx.Response(400, json={"error": "RecordNotFound"})
            return httpx.Response(200, json={"value": self.profile, "cid": "c1"})
        if method == "putRecord":
            if self.refuse_put:
                return httpx.Response(400, json={"error": "InvalidSwap"})
            body = json.loads(request.content)
            self.puts.append(body)
            self.profile = body["record"]
            return httpx.Response(200, json={"uri": "at://x", "cid": "c2"})
        raise AssertionError(method)

    def count(self, method: str) -> int:
        return self.calls.count(method)


pytestmark = pytest.mark.usefixtures("both_clients")


def _client(server: Server) -> BlueskyClient:
    return make_client(server, password="pw")


# --- images_embed ---------------------------------------------------------------

def test_images_embed_writes_alt_and_aspect_ratio():
    blob = _ref(b"bird")
    embed = images_embed([(blob, "A heron", (800, 600)), Image(blob, "Again", 600, 800)])
    assert embed == {"$type": "app.bsky.embed.images", "images": [
        {"alt": "A heron", "image": blob, "aspectRatio": {"width": 800, "height": 600}},
        {"alt": "Again", "image": blob, "aspectRatio": {"width": 600, "height": 800}},
    ]}


@pytest.mark.parametrize("images", [
    [],
    [(_ref(b"x"), "alt", (1, 1))] * 5,
    [(_ref(b"x"), "", (1, 1))],
    [(_ref(b"x"), "   ", (1, 1))],
    [(_ref(b"x"), "alt", (0, 10))],
    [(_ref(b"x"), "alt", (10.5, 10))],
    [(_ref(b"x"), "alt", (True, 10))],
    [({"not": "a blob"}, "alt", (1, 1))],
    [(_ref(b"x"), "alt")],
])
def test_images_embed_refuses_what_bluesky_would_show_badly(images):
    with pytest.raises(ValueError):
        images_embed(images)


# --- blob reuse -----------------------------------------------------------------

def test_a_blob_a_post_used_is_reused_without_uploading():
    server = Server()
    client = _client(server)
    blob = client.upload_blob(b"heron", "image/jpeg")
    client.post("one", embed=images_embed([(blob, "A heron", (4, 3))]))
    again = client.upload_blob(b"heron", "image/jpeg")
    assert again == blob and again is not blob
    assert server.count("uploadBlob") == 1


def test_a_blob_no_record_used_is_uploaded_again():
    # Unreferenced blobs are discarded by the PDS, so they aren't reused.
    server = Server()
    client = _client(server)
    client.upload_blob(b"heron", "image/jpeg")
    client.upload_blob(b"heron", "image/jpeg")
    assert server.count("uploadBlob") == 2


def test_reuse_needs_the_same_type_and_can_be_turned_off():
    server = Server()
    client = _client(server)
    blob = client.upload_blob(b"heron", "image/jpeg")
    client.post("one", embed=images_embed([(blob, "A heron", (4, 3))]))
    client.upload_blob(b"heron", "image/png")
    client.upload_blob(b"heron", "image/jpeg", reuse=False)
    assert server.count("uploadBlob") == 3


def test_a_refused_post_forgets_the_blobs_it_used():
    server = Server()
    client = _client(server)
    blob = client.upload_blob(b"heron", "image/jpeg")
    client.post("one", embed=images_embed([(blob, "A heron", (4, 3))]))
    server.refuse_create = True
    with pytest.raises(BlueskyError):
        client.post("two", embed=images_embed([(blob, "A heron", (4, 3))]))
    client.upload_blob(b"heron", "image/jpeg")
    assert server.count("uploadBlob") == 2


def test_a_cached_ref_cannot_be_changed_by_the_caller():
    server = Server()
    client = _client(server)
    blob = client.upload_blob(b"heron", "image/jpeg")
    client.post("one", embed=images_embed([(blob, "A heron", (4, 3))]))
    first = client.upload_blob(b"heron", "image/jpeg")
    first["ref"]["$link"] = "tampered"
    assert client.upload_blob(b"heron", "image/jpeg")["ref"]["$link"] == blob_cid(b"heron")


# --- avatar and profile ---------------------------------------------------------

def test_the_same_avatar_is_neither_uploaded_nor_written():
    server = Server({"$type": "app.bsky.actor.profile", "avatar": _ref(b"bridge-down")})
    client = _client(server)
    assert client.update_profile(avatar=b"bridge-down") is False
    assert server.count("uploadBlob") == 0 and server.count("putRecord") == 0


def test_a_new_avatar_is_uploaded_and_written():
    server = Server({"$type": "app.bsky.actor.profile", "avatar": _ref(b"bridge-down"),
                     "description": "bio"})
    client = _client(server)
    assert client.update_profile(avatar=b"bridge-up") is True
    assert server.puts[0]["record"]["avatar"]["ref"]["$link"] == blob_cid(b"bridge-up")
    assert server.puts[0]["record"]["description"] == "bio"


def test_an_avatar_flipping_back_is_uploaded_again():
    # Replacing the avatar dereferences the old blob, which the PDS discards:
    # reusing its ref would point the profile at nothing.
    server = Server({"$type": "app.bsky.actor.profile"})
    client = _client(server)
    client.set_avatar(b"down")
    client.set_avatar(b"up")
    client.set_avatar(b"down")
    assert server.count("uploadBlob") == 3
    assert server.profile["avatar"]["ref"]["$link"] == blob_cid(b"down")


def test_a_profile_that_already_says_it_is_not_written():
    server = Server({"$type": "app.bsky.actor.profile", "displayName": "Pipe",
                     "description": "bio"})
    client = _client(server)
    assert client.update_profile(display_name="Pipe", description="bio") is False
    assert server.count("putRecord") == 0


def test_self_labels_are_set_and_cleared_keeping_the_rest():
    server = Server({"$type": "app.bsky.actor.profile", "description": "bio"})
    client = _client(server)
    assert client.update_profile(self_labels=["bot"]) is True
    assert server.profile["labels"] == {"$type": "com.atproto.label.defs#selfLabels",
                                        "values": [{"val": "bot"}]}
    assert server.profile["description"] == "bio"
    assert client.update_profile(self_labels=["bot"]) is False
    assert client.update_profile(self_labels=[]) is True
    assert "labels" not in server.profile


@pytest.mark.parametrize("labels", [[""], [None], ["bot", 3]])
def test_self_labels_must_be_strings(labels):
    with pytest.raises(ValueError):
        _client(Server()).update_profile(self_labels=labels)


def test_a_refused_profile_write_forgets_the_new_avatar():
    server = Server({"$type": "app.bsky.actor.profile"})
    client = _client(server)
    server.refuse_put = True
    with pytest.raises(BlueskyError):
        client.set_avatar(b"up")
    server.refuse_put = False
    client.set_avatar(b"up")
    assert server.count("uploadBlob") == 2


def test_the_blob_memory_is_bounded(monkeypatch):
    monkeypatch.setattr(core_module, "MAX_REMEMBERED_BLOBS", 2)
    server = Server()
    client = _client(server)
    for content in (b"a", b"b", b"c"):
        blob = client.upload_blob(content, "image/png")
        client.post("x", embed=images_embed([(blob, "alt", (1, 1))]))
    client.upload_blob(b"c", "image/png")     # remembered
    client.upload_blob(b"a", "image/png")     # the oldest, forgotten
    assert server.count("uploadBlob") == 4
