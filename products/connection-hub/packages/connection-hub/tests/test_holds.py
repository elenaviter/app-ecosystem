# SPDX-License-Identifier: MIT
# Copyright (c) 2026 Elena Viter

"""A hold on a person: from the files to Redis, back after a loss, and whatever stops in between.

These run the real scripts against the Redis that ``REDIS_URL`` names, under a random tenant.
"""

from __future__ import annotations

import asyncio
import os
import uuid

import pytest

from connection_hub.delegated_credentials.cards import holds
from connection_hub.delegated_credentials.cards.cache import HOLDS_KNOWN, DelegatedCardRuntimeCache
from connection_hub.delegated_credentials.cards.holds import (
    held_subject_hashes, hold_grantor, lift_grantor, rebuild_holds,
)
from connection_hub.delegated_credentials.cards.reconcile import CardProjectionReconciler
from connection_hub.delegated_credentials.cards.store import (
    BundleStorageDelegatedCardStore, CardStorageError, subject_hash_for,
)

pytestmark = pytest.mark.skipif(not os.environ.get("REDIS_URL"), reason="REDIS_URL is not set")

FORMS = ("cognito:one", "one")
LIST, OTHER = "people-list", "other-app"


class _World:
    def __init__(self, redis, store):
        self.redis, self.store = redis, store
        self.cache = DelegatedCardRuntimeCache(redis, tenant=f"t-{uuid.uuid4().hex[:8]}", project="p")
        self.reconciler = CardProjectionReconciler(cache=self.cache, store=store)

    async def held(self, subject):
        return await self.cache.grantor_is_held(subject_hash_for(subject))

    async def entries(self):
        return [fields for _id, fields in await self.redis.xrange(self.cache.changes_stream_key())]


@pytest.fixture
async def world(tmp_path):
    import redis.asyncio as redis_asyncio

    redis = redis_asyncio.from_url(os.environ["REDIS_URL"])
    made = _World(redis, BundleStorageDelegatedCardStore(tmp_path))
    try:
        yield made
    finally:
        async for key in redis.scan_iter(f"{made.cache.holds_key().split(':', 1)[0]}:*"):
            await redis.delete(key)
        await redis.aclose()


async def test_every_form_of_the_id_is_held_and_lifted(world):
    await rebuild_holds(world.cache, world.store)
    await hold_grantor(world.cache, world.store, subjects=FORMS, source=LIST)
    assert [await world.held(form) for form in FORMS] == [True, True]
    assert await world.held("two") is False
    await lift_grantor(world.cache, world.store, subjects=FORMS, source=LIST)
    assert [await world.held(form) for form in FORMS] == [False, False]
    assert await held_subject_hashes(world.store) == set()


async def test_a_lift_leaves_the_hold_of_another_source(world):
    await rebuild_holds(world.cache, world.store)
    for source in (LIST, OTHER):
        await hold_grantor(world.cache, world.store, subjects=["one"], source=source)
    await lift_grantor(world.cache, world.store, subjects=["one"], source=LIST)
    assert await world.held("one") is True
    await lift_grantor(world.cache, world.store, subjects=["one"], source=OTHER)
    assert await world.held("one") is False


async def test_each_change_asks_every_connection_again(world):
    await rebuild_holds(world.cache, world.store)
    before = len(await world.entries())
    await hold_grantor(world.cache, world.store, subjects=["one"], source=LIST)
    added = (await world.entries())[before:]
    assert added and all(not fields.get(b"access_id") for fields in added)


async def test_a_hold_that_stops_before_the_file_still_holds_and_can_be_repeated(world, monkeypatch):
    await rebuild_holds(world.cache, world.store)

    async def full(*_args):
        raise CardStorageError("write_failed")

    with monkeypatch.context() as broken:
        broken.setattr(holds, "write_json_atomic", full)
        with pytest.raises(CardStorageError):
            await hold_grantor(world.cache, world.store, subjects=["one"], source=LIST)
    assert await world.held("one") is True
    await hold_grantor(world.cache, world.store, subjects=["one"], source=LIST)
    assert await held_subject_hashes(world.store) == {subject_hash_for("one")}


async def test_a_lost_set_is_unknown_until_it_is_written_anew(world):
    await world.reconciler.reconcile()
    assert await world.reconciler._gate.is_ready()
    await hold_grantor(world.cache, world.store, subjects=["one"], source=LIST)
    await world.redis.delete(world.cache.holds_key())
    assert await world.held("one") is None and await world.held("two") is None
    await hold_grantor(world.cache, world.store, subjects=["two"], source=LIST)
    assert await world.held("two") is None  # one more person does not make a lost set whole
    await world.reconciler.reconcile()
    assert (await world.held("one"), await world.held("two"), await world.held("three")) == (True, True, False)


async def test_a_new_redis_run_writes_a_set_from_before_anew(world):
    await world.reconciler.reconcile()
    await hold_grantor(world.cache, world.store, subjects=["one"], source=LIST)
    await world.redis.srem(world.cache.holds_key(), subject_hash_for("one"))  # an older snapshot, marker included
    await world.redis.set(world.cache.projection_epoch_key(), "run-before")
    await world.reconciler.reconcile()
    assert await world.held("one") is True


async def test_a_rebuild_does_not_overwrite_a_hold_made_while_it_read(world, monkeypatch):
    read, held_meanwhile = holds.held_subject_hashes, []

    async def slow(store):
        found = await read(store)
        if not held_meanwhile:
            held_meanwhile.append(True)
            await hold_grantor(world.cache, world.store, subjects=["one"], source=LIST)
        return found

    monkeypatch.setattr(holds, "held_subject_hashes", slow)
    await rebuild_holds(world.cache, world.store)
    assert await world.held("one") is True


async def test_holds_and_lifts_at_once_end_as_the_files_say(world):
    await rebuild_holds(world.cache, world.store)
    for _ in range(10):
        await asyncio.gather(*(act(world.cache, world.store, subjects=["one"], source=source)
                               for source in (LIST, OTHER) for act in (hold_grantor, lift_grantor)))
        in_files = subject_hash_for("one") in await held_subject_hashes(world.store)
        assert await world.held("one") is in_files


@pytest.mark.parametrize("source", ["", "../x", "A b"])
async def test_a_source_is_a_plain_name(world, source):
    with pytest.raises(CardStorageError, match="hold_source_invalid"):
        await hold_grantor(world.cache, world.store, subjects=["one"], source=source)


async def test_a_person_without_an_id_is_refused(world):
    with pytest.raises(CardStorageError, match="hold_subject_invalid"):
        await hold_grantor(world.cache, world.store, subjects=["one", " "], source=LIST)


async def test_the_fixed_member_is_nobodys_hash():
    assert len(HOLDS_KNOWN) != 64


async def test_whom_an_application_names_by_its_own_records_is_held_without_a_file(world):
    people = {"cognito:one"}

    async def read():
        return people

    holds.also_held_by(LIST, read)
    try:
        await rebuild_holds(world.cache, world.store)
        assert (await world.held("cognito:one"), await world.held("two")) == (True, False)
        # Another source's lift doesn't free somebody the application still holds.
        await hold_grantor(world.cache, world.store, subjects=["cognito:one"], source=OTHER)
        await lift_grantor(world.cache, world.store, subjects=["cognito:one"], source=OTHER)
        assert await world.held("cognito:one") is True
        people.clear()
        await lift_grantor(world.cache, world.store, subjects=["cognito:one"], source=LIST)
        assert await world.held("cognito:one") is False
    finally:
        holds.also_held_by(LIST, None)


async def test_records_that_cannot_be_read_leave_the_set_unwritten(world):
    async def away():
        raise OSError("no database")

    holds.also_held_by(LIST, away)
    try:
        report = await world.reconciler.reconcile()
        assert report is not None and report.completed is False
        assert await world.held("one") is None
    finally:
        holds.also_held_by(LIST, None)
    assert (await world.reconciler.reconcile()).completed is True
    assert await world.held("one") is False
