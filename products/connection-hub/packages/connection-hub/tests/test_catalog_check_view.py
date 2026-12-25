# SPDX-License-Identifier: MIT
"""One access check reads an index and its own rows of the active catalog, fresh, and decides as before."""

from __future__ import annotations

import dataclasses
import logging
import os
import random
import uuid
from datetime import datetime, timezone
from types import SimpleNamespace

import pytest

from connection_hub.delegated_credentials.cache_io import decode_cache_value, encode_cache_value, unpack_cache_value
from connection_hub.delegated_credentials.catalog import check_view
from connection_hub.delegated_credentials.catalog.authorization import (
    CAPABILITY_KINDS,
    ActiveCatalogCapabilities,
    CapabilityRequest,
)
from connection_hub.delegated_credentials.catalog.check_view import CatalogRowNotRead, row_field
from connection_hub.delegated_credentials.catalog.models import CatalogDocument
from connection_hub.delegated_credentials.catalog.resolver import CatalogUnavailable, DelegatedCatalogResolver
from connection_hub.delegated_credentials.catalog.runtime_cache import DelegatedCatalogRuntimeCache
from connection_hub.delegated_credentials.project_identity_authorization import ProjectOperationRequest
from connection_hub.delegated_credentials.project_identity_lifecycle import _catalog_for

pytestmark = pytest.mark.skipif(
    os.environ.get("CONNECTION_HUB_TEST_DISPOSABLE_REDIS") != "1" or not os.environ.get("REDIS_URL"),
    reason="needs a disposable Redis: CONNECTION_HUB_TEST_DISPOSABLE_REDIS=1 and REDIS_URL",
)

HOST = "https://hub.example"
REQUESTS = [f"{HOST}/api/a/mcp", f"{HOST}/api/b/mcp/x", f"{HOST}/other", f"{HOST}/api/a/mcp/", "*", ""]
PATTERNS = [f"{HOST}/api/a/mcp", f"{HOST}/api/a/*", f"{HOST}/api/*", "*/b/mcp*", "*", f"{HOST}/other/", f"{HOST}/api/a/mcp*"]


def _row(resource, *, tools=("read", "write"), grants=(), entry_bound=False, operations=("get", "list")):
    return {
        "resource": resource, "label": "People read this " * 20, "grants": list(grants), "entry_bound": entry_bound,
        "tools": [{"name": name, "label": name, "description": "long " * 50, "grants": [f"x:{name}"]} for name in tools],
        "named_services": {"namespaces": {"work": {"label": "Work", "operations": {
            name: {"grants": [f"work:{name}"]} for name in operations}}}},
    }


def _document(rows, *, day=1):
    return CatalogDocument.build(
        {"delegated_credentials": {"oauth": {"resources": rows}}, "unrelated": {"text": "y" * 5000}},
        created_at=datetime(2026, 12, day, tzinfo=timezone.utc))


class _Store:
    def __init__(self, document=None):
        self.document = document

    async def read_active(self):
        return self.document


class _World:
    def __init__(self, redis):
        self.redis = redis
        self.cache = DelegatedCatalogRuntimeCache(redis, tenant=f"t{uuid.uuid4().hex[:10]}", project="p")
        self.store = _Store()
        self.resolver = DelegatedCatalogResolver(cache=self.cache, store=self.store)

    async def check(self, resources):
        return ActiveCatalogCapabilities(await self.resolver.resolve_for_check(resources))

    async def publish(self, rows, *, day=1):
        self.store.document = _document(rows, day=day)
        assert await self.cache.publish_active(self.store.document, ttl_seconds=300)
        return ActiveCatalogCapabilities(self.store.document)


@pytest.fixture(params=[False, True], ids=["bytes", "text"])
async def world(request):
    import redis.asyncio as aioredis

    client = aioredis.from_url(os.environ["REDIS_URL"], decode_responses=request.param)
    made = _World(client)
    try:
        yield made
    finally:
        await client.delete(made.cache.active_key(), made.cache.check_key())
        await client.aclose()


def _whole_reads(caplog):
    return [r.getMessage() for r in caplog.records if "whole catalog read for one check" in r.getMessage()]


def _answers(catalog, request_resource, selector):
    out = [catalog.version, catalog.entry_bound(resource=selector, request_resource=request_resource)]
    for kind in CAPABILITY_KINDS:
        for operation in ("read", "gone", "get"):
            for claim in ("x:read", "work:get", "nothing"):
                ask = CapabilityRequest(
                    kind=kind, resource=selector, request_resource=request_resource, surface="mcp",
                    outer_operation=operation, claim=claim, namespace="work", operation=operation)
                out.append((catalog.permits(ask), catalog.resource_claims(ask)))
    row = catalog.resource_config(ask)
    if row is not None:
        out.append((row.resource, row.grants, [(t.name, t.grants) for t in row.tools], row.named_services,
                    row.identity_scope, row.admin_only, row.resource_selection, row.entry_bound, row.managed_grants))
    return out


async def test_the_check_decides_exactly_as_the_whole_catalog(world, caplog):
    """Random catalogs in random order, every kind of request, every kind of Card key."""
    pick = random.Random(20261219)
    compared = 0
    for day in range(1, 13):
        rows = [_row(pattern, tools=pick.sample(["read", "write", "send"], pick.randint(0, 3)),
                     grants=pick.choice([(), ("x:read",)]), entry_bound=pick.random() < 0.3,
                     operations=pick.sample(["get", "list"], pick.randint(0, 2)))
                for pattern in pick.sample(PATTERNS, pick.randint(0, len(PATTERNS)))]
        whole = await world.publish(rows, day=day)
        for request_resource in REQUESTS:
            for selector in [*PATTERNS, ""]:
                check = await world.check([request_resource or selector])
                assert _answers(check, request_resource, selector) == _answers(whole, request_resource, selector)
                compared += 1
    assert compared == 12 * len(REQUESTS) * (len(PATTERNS) + 1)
    assert _whole_reads(caplog) == [], "no check fell back to the whole catalog"


async def test_a_decision_about_a_person_reads_only_its_rows_and_decides_the_same(world, caplog):
    """``project.people.list`` asks such decisions for every person, one by one and in batches."""
    pick = random.Random(20261220)
    host = SimpleNamespace(_catalog_for_check=world.resolver.resolve_for_check)
    allowed = refused = 0
    for day in range(1, 13):
        whole = await world.publish([
            _row(pattern, tools=pick.sample(["read", "write", "send"], pick.randint(0, 3)), entry_bound=pick.random() < 0.3)
            for pattern in pick.sample(PATTERNS, pick.randint(1, len(PATTERNS)))], day=day)
        for size in (1, 2, 6):
            requests = [ProjectOperationRequest(
                person_subject="person", project_ref="work:project:p", resource=pick.choice(PATTERNS),
                request_resource=pick.choice(REQUESTS), operation=pick.choice(["read", "gone"]),
                required_grants=("x:read",)) for _ in range(size)]
            rows = await _catalog_for(host, requests)
            assert rows.version == whole.version
            for ask in (ask for request in requests for ask in request.capability_requests()):
                assert rows.permits(ask) is whole.permits(ask)
                allowed, refused = allowed + whole.permits(ask), refused + (not whole.permits(ask))
    assert allowed > 50 and refused > 50
    assert _whole_reads(caplog) == []


async def test_a_row_from_before_the_packed_form_is_still_read(world, caplog):
    resource = f"{HOST}/api/a/mcp"
    whole = await world.publish([_row(resource, tools=[f"work.item.operation_{n}" for n in range(200)])])
    key = world.cache.check_key()
    packed = await world.redis.hget(key, row_field(0))
    plain = encode_cache_value(unpack_cache_value(packed if isinstance(packed, str) else packed.decode()))
    assert len(packed) * 5 < len(plain)
    index = decode_cache_value(await world.redis.hget(key, "index"))
    index["rows"][0]["digest"] = check_view._digest(plain)
    index = encode_cache_value(index)
    await world.redis.hset(key, mapping={row_field(0): plain, "index": index, "publication": check_view._digest(index)})
    check = await world.check([resource])
    assert _answers(check, resource, resource) == _answers(whole, resource, resource)
    assert _whole_reads(caplog) == []


async def test_only_the_row_of_the_request_is_read_and_it_is_small(world):
    await world.publish([_row(f"{HOST}/api/{n}/mcp") for n in range(30)])
    check = await world.check([f"{HOST}/api/7/mcp"])
    ask = CapabilityRequest(kind="resource", resource=f"{HOST}/api/8/mcp", request_resource=f"{HOST}/api/8/mcp")
    with pytest.raises(CatalogRowNotRead):
        check.permits(ask)
    assert check.permits(dataclasses.replace(ask, resource=f"{HOST}/api/7/mcp", request_resource=f"{HOST}/api/7/mcp"))
    read = await world.redis.hstrlen(world.cache.check_key(), "index") + await world.redis.hstrlen(
        world.cache.check_key(), row_field(7))
    assert read * 5 < await world.redis.strlen(world.cache.active_key())


async def test_a_withdrawn_operation_is_refused_by_the_next_check(world):
    ask = CapabilityRequest(kind="outer_operation", resource=f"{HOST}/api/a/mcp", request_resource=f"{HOST}/api/a/mcp",
                            surface="mcp", outer_operation="write")
    for day, tools, allowed in ((1, ("read", "write"), True), (2, ("read",), False)):
        await world.publish([_row(f"{HOST}/api/a/mcp", tools=tools)], day=day)
        assert (await world.check([ask.request_resource])).permits(ask) is allowed


async def test_a_delayed_older_catalog_changes_neither_form(world):
    old, new = _document([_row("*")], day=1), _document([_row(f"{HOST}/api/a/mcp")], day=2)
    assert await world.cache.publish_active(new, ttl_seconds=300)
    assert not await world.cache.restore_active(old, ttl_seconds=300)
    world.store.document = new
    assert (await world.check(["*"])).version == new.version


_OLDER_INSTALL = "redis.call('SET', KEYS[1], ARGV[1], 'EX', ARGV[2]); return 1"


@pytest.mark.parametrize("older_writer", ["publishes", "loses_the_active_key"])
async def test_a_catalog_written_by_older_code_is_enforced_by_the_very_next_check(world, caplog, older_writer):
    """Older code replaces only the active document; the check form of the version before must not answer."""
    resource = f"{HOST}/api/a/mcp"
    ask = CapabilityRequest(kind="outer_operation", resource=resource, request_resource=resource,
                            surface="mcp", outer_operation="write")
    await world.publish([_row(resource, tools=("read", "write"))], day=1)
    assert (await world.check([resource])).permits(ask)

    world.store.document = _document([_row(resource, tools=("read",))], day=2)
    if older_writer == "publishes":
        run = (await world.redis.info("server"))["run_id"]
        await world.redis.eval(_OLDER_INSTALL, 1, world.cache.active_key(), encode_cache_value(
            {**world.store.document.to_dict(), "redis_run_id": run}), "300")
    else:
        await world.redis.delete(world.cache.active_key())
    caplog.set_level(logging.WARNING)
    assert not (await world.check([resource])).permits(ask)
    assert len(_whole_reads(caplog)) == 1 and "reason=not_the_active_version " in _whole_reads(caplog)[0]
    assert not (await world.check([resource])).permits(ask)
    assert len(_whole_reads(caplog)) == 1, "the form was written again for the new version"


@pytest.mark.parametrize("damage", ["absent", "unreadable", "other_redis_run", "row_mismatch", "not_packed"])
async def test_what_does_not_fit_is_read_whole_and_counted_then_repaired(world, caplog, damage):
    resource = f"{HOST}/api/a/mcp"
    whole = await world.publish([_row(resource)])
    key = world.cache.check_key()
    if damage == "absent":
        await world.redis.delete(key)
    elif damage == "unreadable":
        await world.redis.hset(key, "index", "{")
    elif damage == "other_redis_run":
        raw = await world.redis.hget(key, "index")
        raw = raw.decode() if isinstance(raw, bytes) else raw
        run = (await world.redis.info("server"))["run_id"]
        await world.redis.hset(key, "index", raw.replace(run, "0" * 40))
    elif damage == "row_mismatch":
        await world.redis.hset(key, row_field(0), "{}")
    else:  # it cannot be unpacked, and its index agrees with it
        index = decode_cache_value(await world.redis.hget(key, "index"))
        index["rows"][0]["digest"] = check_view._digest("cut")
        index = encode_cache_value(index)
        await world.redis.hset(key, mapping={row_field(0): "cut", "index": index, "publication": check_view._digest(index)})
    caplog.set_level(logging.WARNING)
    check = await world.check([resource])
    assert _answers(check, resource, resource) == _answers(whole, resource, resource)
    assert len(_whole_reads(caplog)) == 1 and f"reason={damage.replace('not_packed', 'row_mismatch')} " in _whole_reads(caplog)[0]
    await world.check([resource])
    assert len(_whole_reads(caplog)) == 1, "the next check reads the small form again"
    assert 0 < await world.redis.ttl(key) <= 300


async def test_a_catalog_replaced_between_the_two_reads_is_never_mixed(world, monkeypatch, caplog):
    resource = f"{HOST}/api/a/mcp"
    await world.publish([_row(resource, tools=("read", "write"))], day=1)
    from connection_hub.delegated_credentials.catalog import runtime_cache

    after = _document([_row(resource, tools=("read",))], day=2)

    real_execute, calls = runtime_cache.execute_epoch_transaction, []

    async def execute(pipeline):
        calls.append(1)
        if len(calls) == 2:
            monkeypatch.setattr(runtime_cache, "execute_epoch_transaction", real_execute)
            world.store.document = after
            await world.cache.publish_active(after, ttl_seconds=300)
        return await real_execute(pipeline)

    monkeypatch.setattr(runtime_cache, "execute_epoch_transaction", execute)
    caplog.set_level(logging.WARNING)
    check = await world.check([resource])
    assert check.version == after.version and [t.name for t in check._config.resources[0].tools] == ["read"]
    assert "reason=replaced_while_read " in _whole_reads(caplog)[0]


async def test_without_any_catalog_the_check_is_unavailable(world):
    with pytest.raises(CatalogUnavailable):
        await world.check(["*"])
