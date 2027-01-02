# SPDX-License-Identifier: MIT
# Copyright (c) 2026 Elena Viter

"""A check reads a Card and the Controls above it once, in one Redis script.

Each behaviour runs against an in-process stand-in and, when ``REDIS_URL`` names
a Redis, against the real script there.
"""

from __future__ import annotations

import collections
import dataclasses
import json
import os
import uuid

import pytest

from connection_hub.delegated_credentials.card_succession import asserted_session
from connection_hub.delegated_credentials.cards import cache as cache_module
from connection_hub.delegated_credentials.cards.cache import (
    CARD_CACHE_KIND_REVOKED,
    CARD_CACHE_KIND_UPDATING,
    DelegatedCardRuntimeCache,
)
from connection_hub.delegated_credentials.cards.store import CardStorageError, subject_hash_for
from connection_hub.delegated_credentials.live_grant import (
    LiveGrantCardError,
    resolve_live_grant_composition,
)

from test_control_hierarchy import RESOURCE, binding, caller, control

PERSON = "aut_0123456789abcdef"


class _Pipeline:
    def __init__(self, redis):
        self.redis, self.queued = redis, []

    def info(self, _section):
        self.queued.append(lambda: {"run_id": "run-a"})

    def get(self, key):
        self.queued.append(lambda: self.redis.read(key))

    def smismember(self, _key, members):
        self.queued.append(lambda: [int(member in self.redis.holds) for member in members])

    def eval(self, script, numkeys, epoch, key, card_id, prefix, limit):
        """What the script does, in Python."""
        assert script == cache_module._READ_CHAIN_LUA and numkeys == 2 and key == prefix + card_id

        def run():
            reply, seen, current = [self.redis.read(epoch)], set(), card_id
            for _ in range(limit):
                raw = self.redis.read(prefix + current)
                reply += [current, raw]
                seen.add(current)
                value = json.loads(raw) if raw else {}
                value = value if value.get("kind") == "card" else {}
                if value.get("rest"):
                    reply[-1] = json.dumps({**value, "rest": True})
                link = (value["authority"].get("control_card") or {}) if value.get("authority") else value
                current = link.get("control_id")
                if not current or current in seen:
                    break
            return reply

        self.queued.append(run)

    async def execute(self):
        self.redis.transactions += 1
        replies = [run() for run in self.queued]
        if self.redis.after_transaction:
            self.redis.after_transaction(self.redis.transactions)
        return replies


class _Emulated:
    def __init__(self):
        self.values, self.reads, self.transactions, self.after_transaction = {}, collections.Counter(), 0, None
        self.holds = set()

    async def sadd(self, _key, *members):
        self.holds.update(members)

    async def srem(self, _key, *members):
        self.holds.difference_update(members)

    async def smismember(self, _key, members):
        return [int(member in self.holds) for member in members]

    def pipeline(self, *, transaction):
        assert transaction is True
        return _Pipeline(self)

    def read(self, key):
        self.reads[key.rsplit(":", 1)[-1]] += 1
        return self.values.get(key)

    async def set(self, key, value):
        self.values[key] = value

    async def delete(self, key):
        self.values.pop(key, None)

    async def info(self, _section):
        return {"run_id": "run-a"}


class _World:
    """One project with a person's Card, its Control and the Control above that."""

    def __init__(self, redis):
        self.redis = redis
        self.tenant = f"t{uuid.uuid4().hex[:10]}"
        self.cache = DelegatedCardRuntimeCache(redis, tenant=self.tenant, project="p")
        self.parent = control("ctl_parent_01234567", [RESOURCE], "or")
        self.child = dataclasses.replace(
            control("ctl_child_012345678", [], "and"), control_card=binding(self.parent))
        self.person = dataclasses.replace(caller([RESOURCE], self.child), access_id=PERSON)

    async def start(self):
        run_id = (await self.redis.info("server"))["run_id"]
        await self.redis.set(self.cache.projection_epoch_key(), run_id)
        await self.redis.sadd(self.cache.holds_key(), cache_module.HOLDS_KNOWN)
        await self.put(self.parent, self.child, self.person)
        return self

    async def state(self, access_id, payload):
        await self.redis.set(self.cache.card_key(access_id), json.dumps(payload).encode())

    async def put(self, *cards):
        for card in cards:
            await self.redis.set(self.cache.card_key(card.access_id), cache_module._encode_card(card).encode())

    async def revoke(self, access_id):
        await self.state(access_id, {"kind": CARD_CACHE_KIND_REVOKED, "card_revision": 9})

    async def changing(self, access_id):
        await self.state(access_id, {"kind": CARD_CACHE_KIND_UPDATING, "card_revision": 9, "mutation_id": "m"})

    async def check(self, store=None):
        return await resolve_live_grant_composition(
            self.redis, tenant=self.tenant, project="p", access_id=PERSON,
            expected_grantor_subject="owner", card_store=store)


class _Store:
    """Only the durable serving fence; a read of a durable Card would fail the test."""

    def __init__(self):
        self.fenced, self.refuse = collections.Counter(), set()

    async def assert_current_version_readable(self, *, subject_hash, access_id):
        assert subject_hash
        self.fenced[access_id] += 1
        if access_id in self.refuse:
            raise CardStorageError("card_transaction_undecided")


@pytest.fixture
async def emulated():
    return await _World(_Emulated()).start()


@pytest.fixture(params=["emulated", "real", "real-decoded"])
async def world(request):
    if request.param == "emulated":
        yield await _World(_Emulated()).start()
        return
    url = os.environ.get("REDIS_URL") or ""
    if not url:
        pytest.skip("REDIS_URL is not set; the script is not run on a real Redis")
    import redis.asyncio as redis_asyncio

    client = redis_asyncio.from_url(url, decode_responses=request.param == "real-decoded")
    made = await _World(client).start()
    try:
        yield made
    finally:
        async for key in client.scan_iter(f"{made.tenant}:*"):
            await client.delete(key)
        await client.aclose()


@pytest.mark.parametrize("stored", [False, True])
async def test_each_card_is_read_once_in_one_round_trip_every_time(emulated, stored):
    for _ in range(2):
        emulated.redis.reads.clear()
        emulated.redis.transactions = 0
        store = _Store() if stored else None
        assert (await emulated.check(store)).control_card.access_id == emulated.child.access_id
        assert emulated.redis.reads == {
            "cards-epoch": 1, PERSON: 1, emulated.child.access_id: 1, emulated.parent.access_id: 1}
        assert emulated.redis.transactions == 1
        if stored:
            assert store.fenced == {PERSON: 1, emulated.child.access_id: 1, emulated.parent.access_id: 1}


@pytest.mark.parametrize("stored", [False, True])
async def test_the_result_is_the_step_by_step_result(world, monkeypatch, stored):
    store = _Store() if stored else None
    together = await world.check(store)

    async def unavailable(*_args, **_kwargs):
        raise RuntimeError("no script")

    monkeypatch.setattr(DelegatedCardRuntimeCache, "read_chain_in_current_run", unavailable)
    assert await world.check(store) == together  # the same kind of Card too: every one a CheckedCard
    assert together.effective_card.resource_grants


@pytest.mark.parametrize("stored", [False, True])
@pytest.mark.parametrize("nested", [False, True])
async def test_a_call_learns_which_session_the_card_was_given_to(world, stored, nested):
    """No decision about the Card reads it. What an agent has read is kept by it: only an app that asks can tell."""
    said = {"kdcube_machine_id": "m1", "kdcube_agent_session_id": "s1"}
    await world.put(dataclasses.replace(world.person, client_metadata={"client_metadata": said} if nested else said))
    assert asserted_session((await world.check(_Store() if stored else None)).caller_card) == ("m1", "s1")


async def test_a_revoked_control_is_refused_by_the_next_check(world):
    for access_id, card in ((world.parent.access_id, world.parent), (world.child.access_id, world.child)):
        assert await world.check() is not None
        await world.revoke(access_id)
        with pytest.raises(LiveGrantCardError, match="control_card_unresolvable"):
            await world.check()
        await world.put(card)


async def test_a_revoked_or_expired_card_is_refused_by_the_next_check(world):
    assert await world.check() is not None
    await world.revoke(PERSON)
    assert await world.check() is None
    await world.put(world.person)
    assert await world.check() is not None
    await world.put(dataclasses.replace(world.person, expires_at=1))
    assert await world.check() is None


async def test_a_card_or_control_being_changed_is_refused_by_the_next_check(world):
    assert await world.check() is not None
    await world.changing(world.parent.access_id)
    with pytest.raises(LiveGrantCardError, match="control_card_lookup_unavailable"):
        await world.check()
    await world.put(world.parent)
    await world.changing(PERSON)
    with pytest.raises(LiveGrantCardError, match="card_updating"):
        await world.check()


async def test_a_missing_or_damaged_control_is_refused_by_the_next_check(world):
    assert await world.check() is not None
    await world.redis.delete(world.cache.card_key(world.parent.access_id))
    with pytest.raises(LiveGrantCardError, match="control_card_unresolvable"):
        await world.check()
    await world.redis.set(world.cache.card_key(world.parent.access_id), b"[1]")
    with pytest.raises(LiveGrantCardError, match="control_card_lookup_unavailable"):
        await world.check()


async def test_a_narrowed_control_narrows_the_next_check(world):
    assert (await world.check()).effective_card.resource_grants
    await world.put(dataclasses.replace(control(world.parent.access_id, [], "and"), card_revision=2))
    assert not (await world.check()).effective_card.resource_grants


async def test_a_card_moved_to_another_control_follows_it_at_once(world):
    assert await world.check() is not None
    other = control("ctl_other_012345678", [RESOURCE], "and")
    await world.put(other, dataclasses.replace(world.person, control_card=binding(other), card_revision=8))
    assert (await world.check()).control_card.access_id == other.access_id
    await world.put(dataclasses.replace(world.person, control_card=None, card_revision=9))
    assert (await world.check()).control_card is None


async def test_a_chain_that_returns_to_itself_is_refused(world):
    await world.put(dataclasses.replace(world.parent, control_card=binding(world.child)))
    with pytest.raises(LiveGrantCardError, match="control_card_chain_cycle"):
        await world.check()


async def test_another_redis_run_is_refused(world):
    assert await world.check() is not None
    await world.redis.set(world.cache.projection_epoch_key(), "run-before")
    with pytest.raises(LiveGrantCardError, match="card_projection_reconciling"):
        await world.check()


@pytest.mark.parametrize("path", ["together", "step by step"])
@pytest.mark.parametrize("stored", [False, True])
async def test_a_held_person_is_refused_as_held_and_works_again_after_the_lift(world, monkeypatch, stored, path):
    if path == "step by step":
        async def unavailable(*_args, **_kwargs):
            raise RuntimeError("no script")

        monkeypatch.setattr(DelegatedCardRuntimeCache, "read_chain_in_current_run", unavailable)
    store, held = _Store() if stored else None, subject_hash_for("owner")
    before = await world.check(store)
    await world.redis.sadd(world.cache.holds_key(), held)
    with pytest.raises(LiveGrantCardError) as refused:
        await world.check(store)
    assert refused.value.reason == "grantor_held"
    await world.redis.srem(world.cache.holds_key(), held)
    assert await world.check(store) == before


async def test_a_caller_who_does_not_know_the_person_is_refused_too(world):
    async def check():
        return await resolve_live_grant_composition(
            world.redis, tenant=world.tenant, project="p", access_id=PERSON)

    assert await check() is not None
    await world.redis.sadd(world.cache.holds_key(), subject_hash_for("owner"))
    with pytest.raises(LiveGrantCardError, match="grantor_held"):
        await check()
    await world.redis.srem(world.cache.holds_key(), subject_hash_for("owner"), cache_module.HOLDS_KNOWN)
    with pytest.raises(LiveGrantCardError, match="card_projection_reconciling"):
        await check()


async def test_another_persons_hold_changes_nothing(world):
    before = await world.check()
    await world.redis.sadd(world.cache.holds_key(), subject_hash_for("somebody else"))
    assert await world.check() == before


async def test_a_lost_set_lets_nobody_in(world):
    assert await world.check() is not None
    await world.redis.srem(world.cache.holds_key(), cache_module.HOLDS_KNOWN)
    with pytest.raises(LiveGrantCardError, match="card_projection_reconciling"):
        await world.check()


async def test_the_durable_fence_still_refuses(world):
    for access_id in (PERSON, world.parent.access_id):
        store = _Store()
        assert await world.check(store) is not None
        store.refuse.add(access_id)
        with pytest.raises(LiveGrantCardError):
            await world.check(store)


async def test_a_control_changed_during_a_step_by_step_check_is_still_refused(emulated, monkeypatch):
    async def unavailable(*_args, **_kwargs):
        raise RuntimeError("no script")

    monkeypatch.setattr(DelegatedCardRuntimeCache, "read_chain_in_current_run", unavailable)

    def change(transaction):
        if transaction == 3:  # the Card and both Controls are read; the re-read follows
            changed = dataclasses.replace(emulated.parent, card_revision=emulated.parent.card_revision + 1)
            emulated.redis.values[emulated.cache.card_key(changed.access_id)] = cache_module._encode_card(changed).encode()

    emulated.redis.after_transaction = change
    with pytest.raises(LiveGrantCardError, match="control_card_dependency_changed"):
        await emulated.check()
