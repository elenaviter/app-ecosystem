# SPDX-License-Identifier: MIT
"""A Card's record: one value in two packed parts. A check gets the first, and never takes it for the whole Card."""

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
from connection_hub.delegated_credentials.cards.model import (
    CardAuthority, CardRecordError, CheckedCard, CheckedCardIncomplete, NamedServiceSelection,
)
from connection_hub.delegated_credentials.catalog.descriptors import parse_resource_acceptance
from connection_hub.delegated_credentials.controls.hierarchy import compose_control_hierarchy
from connection_hub.delegated_credentials.live_grant import LiveGrantCardError, resolve_live_grant_composition

from test_control_hierarchy import RESOURCE, binding, caller, control

PERSON = "aut_0123456789abcdef"
OPERATIONS = tuple(f"project.area{n % 12}.operation_{n}" for n in range(150))

pytestmark = pytest.mark.skipif(
    os.environ.get("CONNECTION_HUB_TEST_DISPOSABLE_REDIS") != "1" or not os.environ.get("REDIS_URL"),
    reason="needs a disposable Redis: CONNECTION_HUB_TEST_DISPOSABLE_REDIS=1 and REDIS_URL",
)


ACCEPTED = parse_resource_acceptance({RESOURCE: {
    "kind": "remote_mcp", "provider": "external_mcp", "revision": "r7", "digest": "sha256:" + "a" * 64,
    "operations": {name: f"sha256:{uuid.uuid5(uuid.NAMESPACE_URL, name).hex * 2}" for name in OPERATIONS}}})


def _older(card):
    """The record as it was written before the packed form."""
    return encode_cache_value({"kind": "card", "card_revision": card.card_revision, "authority": card.to_dict()})


def _packed(card):
    """The record as it was written when the Card was packed in one part."""
    return encode_cache_value({
        "kind": "card", "card_revision": card.card_revision, "packed": pack_cache_value(card.to_dict()),
        "control_id": card.control_card.control_id if card.control_card else ""})


EARLIER = pytest.mark.parametrize("earlier", [_older, _packed], ids=["plain", "one-part"])


class _World:
    def __init__(self, redis):
        self.redis, self.scope = redis, {"tenant": f"t{uuid.uuid4().hex[:10]}", "project": "p"}
        self.cache = DelegatedCardRuntimeCache(redis, **self.scope)
        self.parent = control("ctl_parent_01234567", [RESOURCE], "or")
        self.child = dataclasses.replace(control("ctl_child_012345678", [], "and"), control_card=binding(self.parent))
        self.person = dataclasses.replace(
            caller([RESOURCE], self.child), access_id=PERSON, resource_operations={RESOURCE: OPERATIONS},
            resource_acceptance=ACCEPTED)
        self.chain = (self.person, self.child, self.parent)

    async def start(self):
        run_id = (await self.redis.info("server"))["run_id"]
        await self.redis.set(self.cache.projection_epoch_key(), run_id)
        await self.redis.sadd(self.cache.holds_key(), cache_module.HOLDS_KNOWN)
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


@EARLIER
async def test_a_chain_in_two_parts_decides_exactly_as_the_earlier_records_do(world, earlier):
    for card in world.chain:
        await world.put(card, earlier(card))
    before = await world.check()
    for card in world.chain:
        await world.put(card)
    after = await world.check()
    assert after == before and after.caller_card == world.person.checked()
    assert after.effective_card.resource_operations == {RESOURCE: ("inspect",)}
    in_run, entries = await world.cache.read_chain_in_current_run(PERSON, max_cards=9)
    assert in_run and [entry.checked for entry in entries.values()] == [card.checked() for card in world.chain]


@EARLIER
async def test_a_chain_of_old_and_new_records_is_one_check(world, earlier):
    for card in world.chain:
        await world.put(card)
    expected = await world.check()
    for card in world.chain:
        await world.put(card, earlier(card))
        assert await world.check() == expected
        assert "rest" in await world.raw(card)


async def test_every_writer_writes_both_parts_and_the_whole_card_is_in_them(world):
    card = world.person
    assert card.resource_acceptance == ACCEPTED
    assert await world.cache.commit_projection(card, mutation_id="m1", ttl_seconds=3600)
    record = await world.raw(card)
    assert set(record) == {"kind", "card_revision", "control_id", "check", "rest", "who", "ops"}
    assert len(record["check"]) * 2 < len(record["rest"])
    newer = dataclasses.replace(card, card_revision=card.card_revision + 1)
    assert await world.cache.restore_projection(newer, ttl_seconds=3600)
    assert (await world.cache.read(PERSON)).authority == newer
    newest = dataclasses.replace(card, card_revision=card.card_revision + 2)
    assert await world.cache.reconcile_projection(
        PERSON, durable_revision=newest.card_revision, authority=newest, ttl_seconds=3600)
    found = (await world.cache.read_in_current_run(PERSON))[1].authority
    assert found == newest and found.to_dict() == newest.to_dict() and found.content_hash() == newest.content_hash()


async def test_redis_never_sends_the_rest_to_a_check(world):
    for card in world.chain:
        await world.put(card)
    reply = await world.redis.eval(
        cache_module._READ_CHAIN_LUA, 2, world.cache.projection_epoch_key(), world.cache.card_key(PERSON),
        PERSON, world.cache.card_key(PERSON)[:-len(PERSON)], 9)
    sent = b"".join(reply).decode()
    for card in world.chain:
        record = await world.raw(card)
        assert record["check"] in sent.replace("\\/", "/") and record["rest"] not in sent.replace("\\/", "/")
    assert [json.loads(value)["rest"] for value in reply[2::2]] == [True] * 3


@EARLIER
async def test_the_first_check_renews_an_earlier_record_and_keeps_its_end(world, earlier):
    for card in world.chain:
        await world.put(card, earlier(card), ex=500)
    before = await world.check()
    assert ["rest" in await world.raw(card) for card in world.chain] == [True] * 3
    assert [(await world.cache.read(card.access_id)).authority for card in world.chain] == list(world.chain)
    assert 490 < await world.redis.ttl(world.cache.card_key(PERSON)) <= 500
    assert await world.check() == before


async def test_a_card_from_a_check_is_never_a_whole_one(world):
    for card in world.chain:
        await world.put(card)
    composition = await world.check()
    for card in (composition.caller_card, composition.control_card, composition.effective_card):
        assert isinstance(card, CheckedCard) and not isinstance(card, CardAuthority)
        for use in (lambda: card.resource_acceptance, card.to_dict, card.content_hash,
                    # Code that asks carefully must not get "nothing accepted" either.
                    lambda: getattr(card, "resource_acceptance", None), lambda: hasattr(card, "resource_acceptance"),
                    lambda: cache_module._encode_card(card)):
            with pytest.raises(CheckedCardIncomplete):
                use()
        for write in (world.cache.restore_projection(card, ttl_seconds=60),
                      world.cache.commit_projection(card, mutation_id="m", ttl_seconds=60)):
            with pytest.raises(CheckedCardIncomplete):
                await write
    assert (await world.cache.read(PERSON)).authority == world.person


def test_a_checked_card_is_not_made_from_a_whole_one_by_mistake(world):
    with pytest.raises(CardRecordError, match="checked_card_has_acceptance"):
        CheckedCard.from_mapping(world.person.to_dict())
    # Without what the owner said yes to it is no Card for a check either: a missing part never reads as "nothing changed".
    with pytest.raises(CardRecordError, match="checked_card_without_accepted_access"):
        CheckedCard.from_mapping(world.person.facts_dict())
    facts = {**world.person.facts_dict(), "accepted_access": world.person.accepted_access}
    assert CheckedCard.from_mapping(facts) == world.person.checked()


@pytest.mark.parametrize("selection", [NamedServiceSelection.all(), NamedServiceSelection.unknown()], ids=["all", "older"])
async def test_a_card_whose_named_services_are_not_listed_one_by_one_is_decided_as_before(world, selection):
    chain = [dataclasses.replace(world.person, named_service_operations=selection, named_services={
        "enabled": True, "namespaces": {"work": {"operations": ["read"]}}}),
        dataclasses.replace(world.child, control_card=None)]

    async def whole(_access_id, *, grantor_subject):
        return chain[1]

    async def checked(_access_id, *, grantor_subject):
        return chain[1].checked()

    expected = await compose_control_hierarchy(chain[0], load_control=whole)
    found = await compose_control_hierarchy(chain[0].checked(), load_control=checked)
    assert found.effective_card == expected.effective_card.checked()


async def test_a_control_narrowed_or_withdrawn_decides_the_next_check(world):
    for card in world.chain:
        await world.put(card)
    assert (await world.check()).effective_card.resource_grants
    narrowed = dataclasses.replace(
        world.parent, card_revision=world.parent.card_revision + 1, resource_grants={}, resource_operations={},
        operations=())
    assert await world.cache.reconcile_projection(
        narrowed.access_id, durable_revision=narrowed.card_revision, authority=narrowed, ttl_seconds=None)
    assert not (await world.check()).effective_card.resource_grants
    assert await world.cache.commit_tombstone(
        narrowed.access_id, card_revision=narrowed.card_revision + 1, mutation_id="m", ttl_seconds=60)
    with pytest.raises(LiveGrantCardError):
        await world.check()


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
    check, rest = record["check"], record["rest"]

    def broken(part):
        return {"cut": part[:len(part) // 2 // 4 * 4], "not-base64": "?" + part, "longer": pack_cache_value({}) + part,
                "no-checksum": base64.b64encode(base64.b64decode(part)[:-4]).decode(), "not-text": 7, "empty": ""}

    record.update({
        **{how: {"check": value} for how, value in broken(check).items()},
        **{f"rest-{how}": {"rest": value} for how, value in broken(rest).items()},
        "another-revision": {"card_revision": card.card_revision + 1},
        "another-control": {"control_id": "ctl_another_0123456"}, "no-control": {"control_id": ""},
        "parts-exchanged": {"check": rest, "rest": check}, "rest-without-its-field": {"rest": pack_cache_value({})},
        "whole-as-check": {"check": pack_cache_value(card.to_dict())},
        # A whole earlier record beside a damaged new one must not be taken instead.
        "both": {"check": "", "authority": card.to_dict(), "packed": pack_cache_value(card.to_dict())},
        "no-check": {"check": None, "packed": pack_cache_value(card.to_dict())}, "no-rest": {"rest": None},
    }[how])
    return json.dumps({name: value for name, value in record.items() if value is not None})


# A check cannot see these: what was accepted gives it no right, and Redis only says that it is there.
ONLY_THE_REST = ["rest-cut", "rest-no-checksum", "rest-not-base64", "rest-longer", "rest-without-its-field"]


@pytest.mark.parametrize("how", ["cut", "no-checksum", "not-base64", "longer", "not-text", "empty", "another-revision",
                                 "another-control", "no-control", "both", "no-check", "no-rest", "rest-not-text",
                                 "rest-empty", "parts-exchanged", "whole-as-check", *ONLY_THE_REST])
async def test_a_damaged_record_allows_nothing_and_is_never_read_in_part(world, how):
    for card in world.chain:
        await world.put(card)
    expected = await world.check()
    await world.put(world.person, _damaged(world.person, how))
    with pytest.raises(CardCacheUnusable):
        await world.cache.read(PERSON)
    if how in ONLY_THE_REST:
        assert await world.check() == expected
    else:
        with pytest.raises(LiveGrantCardError):
            await world.check()


async def test_the_next_check_after_a_revocation_is_refused(world):
    for card in world.chain:
        await world.put(card)
    assert await world.check() is not None
    assert await world.cache.commit_tombstone(
        PERSON, card_revision=world.person.card_revision + 1, mutation_id="m", ttl_seconds=60)
    assert await world.check() is None


async def test_an_earlier_reader_takes_the_record_for_damaged_never_for_a_card_without_acceptance(world):
    """After going back to an older version: it falls through to the durable Card, as for any damaged record.

    Both earlier readers: the one of the packed form finds no ``packed``, so it reads ``authority`` as the first one does.
    """
    record = json.loads(cache_module._encode_card(world.person))
    assert "packed" not in record
    with pytest.raises(CardRecordError):
        CardAuthority.from_mapping(record.get("authority"))


async def test_the_way_back_removes_records_in_two_parts_and_packed_ones_and_nothing_else(world):
    script = (Path(__file__).resolve().parents[3] / "tools" / "clear_packed_card_records.lua").read_text()
    key = world.cache.card_key
    for card in world.chain:
        await world.put(card, _packed(card) if card is world.child else None)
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
        unpack_cache_value(record["check"])
    assert (time.process_time() - started) / 200 < 0.002
