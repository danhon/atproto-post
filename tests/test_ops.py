"""The two clients offer the same operations, with the same signatures
(atproto-post#9). Both get them from one declaration in `_ops`; these tests
catch a hand-written method in either client that drifts from its twin."""

from __future__ import annotations

import inspect

import httpx
import pytest

from atproto_post import AsyncBlueskyClient, BlueskyClient

# Each client's own lifecycle methods differ on purpose.
LIFECYCLE = {"close", "aclose"}


def _operations(cls: type) -> set[str]:
    return {name for name, value in inspect.getmembers(cls, inspect.isfunction)
            if not name.startswith("_") and name not in LIFECYCLE}


OPERATIONS = sorted(_operations(BlueskyClient))


def test_both_clients_offer_the_same_operations():
    assert _operations(BlueskyClient) == _operations(AsyncBlueskyClient)
    assert {"login", "post", "reply_to", "upload_blob", "update_profile",
            "list_records"} <= set(OPERATIONS)


@pytest.mark.parametrize("name", OPERATIONS)
def test_an_operation_has_the_same_signature_and_docstring_on_both(name):
    sync, async_ = getattr(BlueskyClient, name), getattr(AsyncBlueskyClient, name)
    assert inspect.signature(sync) == inspect.signature(async_)
    assert sync.__doc__ and sync.__doc__ == async_.__doc__


@pytest.mark.parametrize("name", OPERATIONS)
def test_async_operations_are_coroutine_functions_and_sync_ones_are_not(name):
    sync = BlueskyClient("https://pds.test", "u", "p", langs=["en"],
                         client=httpx.Client(transport=httpx.MockTransport(None)))
    async_ = AsyncBlueskyClient("https://pds.test", "u", "p", langs=["en"],
                                client=httpx.AsyncClient(transport=httpx.MockTransport(None)))
    assert inspect.iscoroutinefunction(getattr(async_, name))
    assert not inspect.iscoroutinefunction(getattr(sync, name))


def test_help_shows_the_declared_signature():
    shown = str(inspect.signature(BlueskyClient.reply_to))
    assert shown.startswith("(self, parent: 'PostResult | PostRef', text: 'str'")
    assert BlueskyClient.post.__qualname__ == "BlueskyClient.post"
    assert AsyncBlueskyClient.post.__qualname__ == "AsyncBlueskyClient.post"
    assert AsyncBlueskyClient.post.__module__ == "atproto_post.aio"
