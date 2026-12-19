"""A value this process holds is sent again only when Redis holds another one."""

from __future__ import annotations

import asyncio
import hashlib
import json
import os
import uuid
from datetime import datetime, timezone

import pytest

from connection_hub import redis_known_value as known_module
from connection_hub.delegated_credentials.cards.cache import (
    CARD_CACHE_KIND_CARD,
    CARD_CACHE_KIND_REVOKED,
    CARD_CACHE_KIND_UPDATING,
    DelegatedCardRuntimeCache,
)
from connection_hub.delegated_credentials.cards.identity import CARD_KIND_AGENT
from connection_hub.delegated_credentials.cards.model import CardAuthority, NamedServiceSelection
from connection_hub.delegated_credentials.catalog.models import CatalogDocument
from connection_hub.delegated_credentials.catalog.runtime_cache import DelegatedCatalogRuntimeCache

ACCESS_ID = "aut_0123456789abcdef"


class _Pipeline:
    """Runs the read script's contract; ``sent`` counts the value bytes answered."""

    def __init__(self, redis: "_Redis") -> None:
        self.redis, self.queued = redis, []

    def info(self, _section):
        self.queued.append(lambda: {"run_id": self.redis.run_id})

    def get(self, key):
        self.queued.append(lambda: self.redis.send(key))

    def eval(self, script, numkeys, key, salt, digest):
        assert script == known_module._READ_LUA and numkeys == 1

        def run():
            raw = self.redis.values.get(key)
            if raw is not None and hashlib.sha1(salt.encode() + raw).hexdigest() == digest:
                return 1
            return self.redis.send(key)

        self.queued.append(run)

    async def execute(self):
        if self.redis.before_execute:
            self.redis.before_execute()
        return [run() for run in self.queued]


class _Redis:
    def __init__(self) -> None:
        self.run_id, self.values, self.sent, self.before_execute = "run-a", {}, 0, None

    def send(self, key):
        raw = self.values.get(key)
        self.sent += len(raw or b"")
        return raw

    def pipeline(self, *, transaction):
        assert transaction is True
        return _Pipeline(self)


@pytest.fixture(autouse=True)
def _empty():
    known_module.forget_known_values()
    yield
    known_module.forget_known_values()


def _card(revision: int, size: int = 26_000) -> bytes:
    authority = CardAuthority(
        access_id=ACCESS_ID, client_id="codex", grantor_subject="user-1",
        delegate_subject="integration:codex:user-1", source="oauth", card_kind=CARD_KIND_AGENT,
        card_revision=revision, operations=("work.read",),
        resource_grants={"https://hub.example.test/mcp/problem_board": ("work:read",)},
        resource_operations={}, named_service_operations=NamedServiceSelection.unknown(),
        expires_at=2_000_000_000, properties={"filler": "x" * size},
    )
    return json.dumps({"kind": CARD_CACHE_KIND_CARD, "authority": authority.to_dict()}).encode()


def _setup():
    known_module.forget_known_values()
    redis = _Redis()
    cache = DelegatedCardRuntimeCache(redis, tenant="t", project="p")
    redis.values[cache.projection_epoch_key()] = b"run-a"
    return redis, cache, cache.card_key(ACCESS_ID)


def _read(cache):
    return asyncio.run(cache.read_in_current_run(ACCESS_ID))


def test_an_unchanged_card_is_sent_once() -> None:
    redis, cache, key = _setup()
    redis.values[key] = _card(1)
    _, first = _read(cache)
    whole, redis.sent = redis.sent, 0
    for _ in range(100):
        assert _read(cache) == (True, first)
    assert whole > 26_000
    assert redis.sent == 100 * len(b"run-a")


def test_a_revoked_changed_updating_or_missing_card_is_seen_by_the_next_read() -> None:
    redis, cache, key = _setup()
    redis.values[key] = _card(1)
    assert _read(cache)[1].is_card and _read(cache)[1].is_card
    redis.values[key] = json.dumps({"kind": CARD_CACHE_KIND_REVOKED, "card_revision": 2}).encode()
    assert _read(cache)[1].is_revoked
    redis.values[key] = _card(3)
    assert _read(cache)[1].authority.card_revision == 3
    redis.values[key] = json.dumps(
        {"kind": CARD_CACHE_KIND_UPDATING, "mutation_id": "m", "card_revision": 3}).encode()
    assert _read(cache)[1].is_updating
    redis.values[key] = _card(3)
    assert _read(cache)[1].is_card
    del redis.values[key]
    assert _read(cache) == (True, None)


def test_a_revocation_between_queueing_and_execution_is_seen() -> None:
    redis, cache, key = _setup()
    redis.values[key] = _card(1)
    _read(cache)
    revoked = json.dumps({"kind": CARD_CACHE_KIND_REVOKED, "card_revision": 2}).encode()
    redis.before_execute = lambda: redis.values.__setitem__(key, revoked)
    assert _read(cache)[1].is_revoked


def test_another_redis_run_is_still_refused() -> None:
    redis, cache, key = _setup()
    redis.values[key] = _card(1)
    _read(cache)
    redis.run_id = "run-b"
    assert _read(cache) == (False, None)


def test_a_copy_dropped_while_the_read_is_out_is_still_its_answer() -> None:
    redis, cache, key = _setup()
    redis.values[key] = _card(1)
    _, first = _read(cache)
    redis.before_execute = known_module.forget_known_values
    assert _read(cache) == (True, first)


def test_the_copies_are_bounded(monkeypatch) -> None:
    known_module.forget_known_values()
    monkeypatch.setattr(known_module, "_MAX_BYTES", 2_000)
    for name in ("a", "b", "c"):
        known_module._remember(name, b"x" * 900)
    assert list(known_module._known) == ["b", "c"] and known_module._known_bytes == 1_800
    known_module._remember("b", b"short")
    known_module._remember("c", None)
    known_module._remember("d", b"x" * 2_001)
    assert not known_module._known and known_module._known_bytes == 0


def test_an_unchanged_catalog_is_sent_once_and_a_new_one_at_once() -> None:
    known_module.forget_known_values()
    redis = _Redis()
    cache = DelegatedCatalogRuntimeCache(redis, tenant="t", project="p")

    def publish(marker):
        document = CatalogDocument.build({"service": {"marker": marker * 178_000}},
                                         created_at=datetime(2026, 9, 20, tzinfo=timezone.utc))
        redis.values[cache.active_key()] = json.dumps({**document.to_dict(), "redis_run_id": "run-a"}).encode()
        return document

    old = publish("a")
    assert asyncio.run(cache.read_active()) == old
    redis.sent = 0
    assert asyncio.run(cache.read_active()) == old
    assert redis.sent == 0
    new = publish("b")
    assert asyncio.run(cache.read_active()) == new


@pytest.mark.asyncio
async def test_real_redis_sends_an_unchanged_card_once_and_a_revocation_at_once():
    redis_url = os.environ.get("REDIS_URL") or ""
    if not redis_url:
        pytest.skip("REDIS_URL is not set; the read script is not run on a real Redis")
    import redis.asyncio as redis_asyncio

    for decode in (False, True):
        known_module.forget_known_values()
        client = redis_asyncio.from_url(redis_url, decode_responses=decode)
        cache = DelegatedCardRuntimeCache(client, tenant=f"known-{uuid.uuid4().hex[:10]}", project="p")
        key, epoch = cache.card_key(ACCESS_ID), cache.projection_epoch_key()

        async def sent() -> int:
            return int((await client.info("stats"))["total_net_output_bytes"])

        try:
            await client.set(epoch, (await client.info("server"))["run_id"], ex=60)
            await client.set(key, _card(1), ex=60)
            start = await sent()
            for _ in range(100):
                await client.get(key)
            plain = await sent() - start
            assert (await cache.read_in_current_run(ACCESS_ID))[1].is_card
            start = await sent()
            for _ in range(100):
                assert (await cache.read_in_current_run(ACCESS_ID))[1].authority.card_revision == 1
            compared = await sent() - start
            print(f"bytes per read: plain {plain / 100:.0f}, compared {compared / 100:.0f}")
            assert compared * 20 < plain
            await client.set(key, json.dumps({"kind": CARD_CACHE_KIND_REVOKED, "card_revision": 2}), ex=60)
            assert (await cache.read_in_current_run(ACCESS_ID))[1].is_revoked
            await client.delete(key)
            assert await cache.read_in_current_run(ACCESS_ID) == (True, None)
        finally:
            await client.delete(key, epoch)
            await client.aclose()
