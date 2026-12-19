# SPDX-License-Identifier: MIT
"""A Card's record is packed whole: the same facts as before, a fraction of the traffic, and never a part of them."""

from __future__ import annotations

import base64
import dataclasses
import json
import os
import time
import uuid
from pathlib import Path

import pytest

from connection_hub.delegated_credentials.cache_io import (
    decode_cache_value, encode_cache_value, pack_cache_value, unpack_cache_value,
)
from connection_hub.delegated_credentials.cards import cache as cache_module
from connection_hub.delegated_credentials.cards.cache import CardCacheUnusable, DelegatedCardRuntimeCache
from connection_hub.delegated_credentials.live_grant import LiveGrantCardError, resolve_live_grant_composition

from test_control_hierarchy import RESOURCE, binding, caller, control

PERSON = "aut_0123456789abcdef"
OPERATIONS = tuple(f"project.area{n % 12}.operation_{n}" for n in range(150))

pytestmark = pytest.mark.skipif(
    os.environ.get("CONNECTION_HUB_TEST_DISPOSABLE_REDIS") != "1" or not os.environ.get("REDIS_URL"),
    reason="needs a disposable Redis: CONNECTION_HUB_TEST_DISPOSABLE_REDIS=1 and REDIS_URL",
)


def _older(card):
    """The record as it was written before the packed form."""
    return encode_cache_value({"kind": "card", "card_revision": card.card_revision, "authority": card.to_dict()})


class _World:
    def __init__(self, redis):
        self.redis, self.scope = redis, {"tenant": f"t{uuid.uuid4().hex[:10]}", "project": "p"}
        self.cache = DelegatedCardRuntimeCache(redis, **self.scope)
        self.parent = control("ctl_parent_01234567", [RESOURCE], "or")
        self.child = dataclasses.replace(control("ctl_child_012345678", [], "and"), control_card=binding(self.parent))
        self.person = dataclasses.replace(
            caller([RESOURCE], self.child), access_id=PERSON, resource_operations={RESOURCE: OPERATIONS})
        self.chain = (self.person, self.child, self.parent)

    async def start(self):
        run_id = (await self.redis.info("server"))["run_id"]
        await self.redis.set(self.cache.projection_epoch_key(), run_id)
        return self

    async def put(self, card, value=None, **options):
        await self.redis.set(self.cache.card_key(card.access_id), value or cache_module._encode_card(card), **options)

    async def raw(self, card):
        return json.loads(await self.redis.get(self.cache.card_key(card.access_id)))

    async def check(self):
        return await resolve_live_grant_composition(self.redis, **self.scope, access_id=PERSON)


@pytest.fixture
async def world():
    import redis.asyncio as redis_asyncio

    redis = redis_asyncio.from_url(os.environ["REDIS_URL"])
    yield await _World(redis).start()
    await redis.aclose()


async def test_a_packed_chain_decides_exactly_as_the_older_records_do(world):
    for card in world.chain:
        await world.put(card, _older(card))
    older = await world.check()
    for card in world.chain:
        await world.put(card)
    assert await world.check() == older
    in_run, entries = await world.cache.read_chain_in_current_run(PERSON, max_cards=9)
    assert in_run and [entry.authority for entry in entries.values()] == list(world.chain)


async def test_every_writer_packs_and_the_record_is_a_fraction_of_the_older_one(world):
    card = world.person
    assert await world.cache.commit_projection(card, mutation_id="m1", ttl_seconds=3600)
    record = await world.raw(card)
    assert set(record) == {"kind", "card_revision", "control_id", "packed"}
    assert len(json.dumps(record)) * 4 < len(_older(card))
    newer = dataclasses.replace(card, card_revision=card.card_revision + 1)
    assert await world.cache.restore_projection(newer, ttl_seconds=3600)
    assert "packed" in await world.raw(card)
    newest = dataclasses.replace(card, card_revision=card.card_revision + 2)
    assert await world.cache.reconcile_projection(
        PERSON, durable_revision=newest.card_revision, authority=newest, ttl_seconds=3600)
    assert "packed" in await world.raw(card)
    assert (await world.cache.read(PERSON)).authority == newest


async def test_the_first_check_packs_an_older_record_and_keeps_its_end(world):
    for card in world.chain:
        await world.put(card, _older(card), ex=500)
    before = await world.check()
    assert ["packed" in await world.raw(card) for card in world.chain] == [True] * 3
    assert 490 < await world.redis.ttl(world.cache.card_key(PERSON)) <= 500
    assert await world.check() == before


@pytest.mark.parametrize("now", ["marker", "tombstone", "newer", "same-revision", "gone"])
async def test_packing_never_undoes_a_change_that_came_first(world, now):
    key, card = world.cache.card_key(PERSON), world.person
    value = {"marker": encode_cache_value({"kind": "updating", "mutation_id": "m", "card_revision": card.card_revision}),
             "tombstone": encode_cache_value({"kind": "revoked", "card_revision": card.card_revision}),
             "newer": _older(dataclasses.replace(card, card_revision=card.card_revision + 1)),
             "same-revision": _older(dataclasses.replace(card, label="another label")), "gone": None}[now]
    if value is not None:
        await world.redis.set(key, value)
    await world.cache._repack(card, _older(card))
    assert await world.redis.get(key) == (value.encode() if value is not None else None)


async def test_a_redis_that_cannot_write_does_not_fail_the_check(world, monkeypatch):
    for card in world.chain:
        await world.put(card, _older(card))

    async def refuse(*_args):
        raise ConnectionError("read only")

    monkeypatch.setattr(world.redis, "eval", refuse)
    assert (await world.check()).effective_card.access_id == PERSON


def _damaged(card, how):
    record = json.loads(cache_module._encode_card(card))
    packed = record["packed"]
    record.update({
        "cut": {"packed": packed[:len(packed) // 2 // 4 * 4]}, "not-base64": {"packed": "?" + packed},
        "no-checksum": {"packed": base64.b64encode(base64.b64decode(packed)[:-4]).decode()},
        "longer": {"packed": pack_cache_value({}) + packed}, "not-text": {"packed": 7}, "empty": {"packed": ""},
        "another-revision": {"card_revision": card.card_revision + 1},
        "another-control": {"control_id": "ctl_another_0123456"}, "no-control": {"control_id": ""},
        # A whole older record beside a damaged packed one must not be taken instead.
        "both": {"packed": "", "authority": card.to_dict()},
    }[how])
    return json.dumps(record)


@pytest.mark.parametrize("how", ["cut", "no-checksum", "not-base64", "longer", "not-text", "empty", "another-revision",
                                 "another-control", "no-control", "both"])
async def test_a_record_that_cannot_be_read_whole_allows_nothing(world, how):
    for card in world.chain:
        await world.put(card)
    await world.put(world.person, _damaged(world.person, how))
    with pytest.raises(CardCacheUnusable):
        await world.cache.read(PERSON)
    with pytest.raises(LiveGrantCardError):
        await world.check()


async def test_the_next_check_after_a_revocation_is_refused(world):
    for card in world.chain:
        await world.put(card)
    assert await world.check() is not None
    assert await world.cache.commit_tombstone(
        PERSON, card_revision=world.person.card_revision + 1, mutation_id="m", ttl_seconds=60)
    assert await world.check() is None


async def test_a_reader_from_before_the_packed_form_takes_the_record_for_damaged_never_for_empty(world):
    """After going back to an older version: it falls through to the durable Card, as for any damaged record."""
    from connection_hub.delegated_credentials.cards.model import CardAuthority, CardRecordError

    with pytest.raises(CardRecordError):
        CardAuthority.from_mapping(json.loads(cache_module._encode_card(world.person)).get("authority"))


async def test_the_way_back_removes_packed_records_and_nothing_else(world):
    script = (Path(__file__).resolve().parents[3] / "tools" / "clear_packed_card_records.lua").read_text()
    key = world.cache.card_key
    for card in world.chain:
        await world.put(card)
    kept = {key("older_0123456789abcd"): _older(world.person),
            key("marker_0123456789abc"): encode_cache_value({"kind": "updating", "mutation_id": "m", "card_revision": 1}),
            key("revoked_0123456789ab"): encode_cache_value({"kind": "revoked", "card_revision": 4})}
    for name, value in kept.items():
        await world.redis.set(name, value)
    with pytest.raises(Exception, match="pattern of one tenant and project"):
        await world.redis.eval(script, 1, "*")
    assert await world.redis.eval(script, 1, world.cache.card_key_pattern()) == 3
    left = {name.decode() async for name in world.redis.scan_iter(world.cache.card_key_pattern())}
    assert left == set(kept)
    assert [await world.redis.get(name) for name in kept] == [value.encode() for value in kept.values()]
    assert await world.redis.get(world.cache.projection_epoch_key()) is not None
    assert await world.redis.eval(script, 1, world.cache.card_key_pattern()) == 0


def test_unpacking_is_bounded_and_whole(monkeypatch):
    payload = {"text": "x" * 100_000, "number": 1}
    assert unpack_cache_value(pack_cache_value(payload)) == payload
    monkeypatch.setattr("connection_hub.delegated_credentials.cache_io._UNPACKED_MAX_BYTES", 1000)
    assert unpack_cache_value(pack_cache_value(payload)) is None
    assert decode_cache_value("{}") == {}


def test_reading_a_packed_record_costs_the_processor_little(world):
    record = json.loads(cache_module._encode_card(world.person))
    started = time.process_time()
    for _ in range(200):
        unpack_cache_value(record["packed"])
    assert (time.process_time() - started) / 200 < 0.002
