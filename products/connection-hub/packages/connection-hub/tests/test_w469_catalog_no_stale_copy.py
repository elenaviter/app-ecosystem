# SPDX-License-Identifier: MIT
# Copyright (c) 2026 Elena Viter

"""W469: after a failed catalog replacement no previous catalog keeps serving from Redis.

The operator's ruling of 19 Dec 2026: no kept copy of access answers on the server, the catalogue included. Before
W469 a failed Redis install after the durable publish left the previous catalog serving until its TTL (300 s).
"""

from __future__ import annotations

import pytest

from connection_hub.delegated_credentials.catalog.publisher import ensure_delegated_catalog
from connection_hub.delegated_credentials.catalog.resolver import CatalogUnavailable, DelegatedCatalogResolver
from connection_hub.delegated_credentials.catalog.runtime_cache import DelegatedCatalogRuntimeCache
from connection_hub.delegated_credentials.catalog.store import BundleStorageDelegatedCatalogStore

from test_catalog_runtime_cache import _Redis


def _connections(resource: str) -> dict:
    return {"delegated_credentials": {"oauth": {"enabled": True, "resources": [
        {"resource": resource, "grants": ["named_services:use"]}]}}}


WIDE = _connections("https://wide.example.test/mcp")
NARROW = _connections("https://narrow.example.test/mcp")


class _FailingRedis(_Redis):
    """The test cache's Redis, with deletes, and switches that make the install (``eval``) or a delete fail."""

    def __init__(self) -> None:
        super().__init__()
        self.fail_install = False
        self.deletes_before_failing: int | None = None
        self.deletes = 0

    async def eval(self, *args, **kwargs):
        if self.fail_install:
            raise ConnectionError("Redis refused the install")
        return await super().eval(*args, **kwargs)

    async def delete(self, *keys: str) -> int:
        if self.deletes_before_failing is not None and self.deletes >= self.deletes_before_failing:
            raise ConnectionError("Redis refused the delete")
        self.deletes += 1
        return sum(1 for key in keys if self.values.pop(key, None) is not None)


async def _run_now(**kwargs) -> None:
    if not await kwargs["ready"]():
        await kwargs["action"]()


async def _publish(store, cache, connections):
    return await ensure_delegated_catalog(connections=connections, store=store, cache=cache,
                                          operation_runner=_run_now, reason="test")


def _wired(tmp_path):
    redis = _FailingRedis()
    store = BundleStorageDelegatedCatalogStore(tmp_path)
    cache = DelegatedCatalogRuntimeCache(redis, tenant="tenant", project="project")
    return redis, store, cache, DelegatedCatalogResolver(cache=cache, store=store)


@pytest.mark.asyncio
async def test_after_a_failed_replacement_the_next_read_is_the_durable_catalog(tmp_path):
    redis, store, cache, resolver = _wired(tmp_path)
    wide = await _publish(store, cache, WIDE)
    assert (await resolver.resolve_active()).version == wide.version

    redis.fail_install = True
    with pytest.raises(ConnectionError):
        await _publish(store, cache, NARROW)

    durable = await store.read_active()
    assert durable.version != wide.version
    assert (await resolver.resolve_active()).version == durable.version   # before W469: the wide copy, for 300 s


@pytest.mark.asyncio
async def test_the_previous_copy_is_gone_even_when_the_drop_after_the_failure_fails(tmp_path):
    """The drop before the durable publish is what holds when Redis fails both the install and the drop after it."""
    redis, store, cache, resolver = _wired(tmp_path)
    await _publish(store, cache, WIDE)

    redis.fail_install = True
    redis.deletes_before_failing = redis.deletes + 1   # the drop before the durable publish works, the second fails
    with pytest.raises(ConnectionError):
        await _publish(store, cache, NARROW)

    assert (await resolver.resolve_active()).version == (await store.read_active()).version


@pytest.mark.asyncio
async def test_when_the_drop_fails_nothing_is_published_and_both_copies_still_agree(tmp_path):
    redis, store, cache, resolver = _wired(tmp_path)
    wide = await _publish(store, cache, WIDE)

    redis.deletes_before_failing = redis.deletes
    with pytest.raises(ConnectionError):
        await _publish(store, cache, NARROW)

    assert (await store.read_active()).version == wide.version
    assert (await resolver.resolve_active()).version == wide.version


@pytest.mark.asyncio
async def test_an_unchanged_catalog_drops_nothing(tmp_path):
    redis, store, cache, resolver = _wired(tmp_path)
    await _publish(store, cache, WIDE)
    before = redis.deletes
    store_version = (await store.read_active()).version

    await cache.discard_active()   # its serving entry expired, say
    redis.deletes = before
    result = await _publish(store, cache, WIDE)

    assert result.created is False and redis.deletes == before
    assert (await resolver.resolve_active()).version == store_version


@pytest.mark.asyncio
async def test_a_redis_that_refuses_reads_still_fails_closed(tmp_path):
    redis, store, cache, resolver = _wired(tmp_path)
    await _publish(store, cache, WIDE)

    def refuse(*_a, **_k):
        raise ConnectionError("Redis down")
    redis.pipeline = refuse
    with pytest.raises(CatalogUnavailable):
        await resolver.resolve_active()


@pytest.mark.skipif(
    __import__("os").environ.get("CONNECTION_HUB_TEST_DISPOSABLE_REDIS") != "1"
    or not __import__("os").environ.get("REDIS_URL"),
    reason="needs a disposable Redis: CONNECTION_HUB_TEST_DISPOSABLE_REDIS=1 and REDIS_URL",
)
@pytest.mark.asyncio
async def test_on_a_real_redis_a_failed_replacement_leaves_no_document_and_no_check_form(tmp_path, monkeypatch):
    import os

    import redis.asyncio as aioredis

    from connection_hub.delegated_credentials.catalog.check_view import CheckViewUnusable

    client = aioredis.from_url(os.environ["REDIS_URL"])
    store = BundleStorageDelegatedCatalogStore(tmp_path)
    cache = DelegatedCatalogRuntimeCache(client, tenant=f"w469-{os.getpid()}", project="p")
    resolver = DelegatedCatalogResolver(cache=cache, store=store)
    try:
        wide = await _publish(store, cache, WIDE)
        assert (await cache.read_active()).version == wide.version
        assert await client.exists(cache.check_key())

        async def refused(*_a, **_k):
            raise ConnectionError("Redis refused the install")
        monkeypatch.setattr(cache, "publish_active", refused)
        with pytest.raises(ConnectionError):
            await _publish(store, cache, NARROW)

        assert await client.exists(cache.active_key(), cache.check_key()) == 0
        with pytest.raises(CheckViewUnusable):
            await cache.read_for_check(["https://wide.example.test/mcp"])
        assert (await resolver.resolve_active()).version == (await store.read_active()).version != wide.version
    finally:
        await client.delete(cache.active_key(), cache.check_key())
        await client.aclose()
