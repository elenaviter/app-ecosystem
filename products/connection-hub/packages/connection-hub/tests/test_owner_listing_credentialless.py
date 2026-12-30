"""A person's list shows the Cards that carry a credential, and opens only those.

A project's and a person's own Cards carry none; the list read each of them and dropped it. For a person with 259
Cards on the list that was 1,130 Cards read for nothing. The pointer's row now names the versions that carry none,
written with the pointer and read from the version itself.

Configure a disposable PostgreSQL database for these tests. They write actual rows.
"""

from __future__ import annotations

import asyncio
import os
import uuid
from dataclasses import replace

import pytest

from connection_hub.delegated_credentials.cards import store as store_module
from connection_hub.delegated_credentials.cards.model import authority_is_credentialless
from connection_hub.delegated_credentials.cards.resolver import CardUnavailable
from test_card_service import SUBJECT_HASH
from test_card_transaction_store import NOW, Decisions, _decide, _setup, _stage, tx
from test_credentialless_card_persistence import _Handles, _control, _persistence
from test_owner_listing_reads import _count_reads

DSN = os.environ.get("W661_TEST_PG_DSN", "")
pytestmark = pytest.mark.skipif(not DSN, reason="W661_TEST_PG_DSN is not set")


async def _world(tmp_path):
    """One owner with two agents' Cards, two that carry no credential and one revoked of those."""
    import asyncpg

    from connection_hub.delegated_credentials.cards.locks import row_fenced_lock
    from connection_hub.delegated_credentials.cards.pointer_authority import PostgresCardRows
    from connection_hub.delegated_credentials.cards.service import DelegatedCardService
    from connection_hub.delegated_credentials.cards.store import BundleStorageDelegatedCardStore
    from test_card_service import _Cache
    from test_bcore_rows import LosableLock

    pool = await asyncpg.create_pool(DSN, min_size=1, max_size=4)
    project = "p" + uuid.uuid4().hex[:12]
    rows = PostgresCardRows(pool, schema="kdcube_t_" + project, tenant="t", project=project)
    await rows.ensure_schema()
    lock = row_fenced_lock(LosableLock())
    _, _, agent, _ = await _setup(tmp_path / "seed")
    store = BundleStorageDelegatedCardStore(tmp_path / "cards")
    store.card_rows = rows
    service = DelegatedCardService(store=store, cache=_Cache(), mutation_lock=lock)
    agents = [agent, replace(agent, access_id="aut_second")]
    controls = [replace(_control(agent), access_id=f"aut_control{n}", grantor_subject=agent.grantor_subject)
                for n in range(3)]
    for card in [*agents, *controls]:
        await service.commit(card, subject_hash=SUBJECT_HASH, expected_revision=0, now=NOW)
    await service.revoke(subject_hash=SUBJECT_HASH, access_id=controls[2].access_id, expected_revision=1)
    persistence = _persistence({}, _Handles({}))
    persistence._store = store  # type: ignore[attr-defined]
    return pool, rows, store, service, persistence, agents, controls


def _ids(cards):
    return [card.access_id for card in cards]


def _opened(reads):
    return {card for (card, kind), count in reads.items() if kind == "revision" and count}


async def _without_the_column(rows):
    async with rows.pool.acquire() as connection:
        await connection.execute(f"UPDATE {rows.schema}.connection_hub_card_pointers SET credentialless_revisions=NULL")


@pytest.mark.asyncio
async def test_the_list_opens_only_the_cards_it_shows_and_shows_the_same_ones(tmp_path, monkeypatch):
    pool, rows, store, _, persistence, agents, controls = await _world(tmp_path)
    try:
        everything = await persistence.list_current(subject_hash=SUBJECT_HASH)
        assert sorted(_ids(everything)) == sorted(_ids([*agents, *controls[:2]]))
        as_before = [card for card in everything if not authority_is_credentialless(card)]

        reads = _count_reads(monkeypatch)
        listed = await persistence.list_current(subject_hash=SUBJECT_HASH, credentialless=False)
        assert listed == as_before and _ids(listed)
        assert _opened(reads) == set(_ids(agents))

        # Rows from before the column: the same list in the same order, each live Card opened as before.
        monkeypatch.setattr(store, "_fill_credentialless_later", lambda _owner: None)   # its own test is below
        await _without_the_column(rows)
        reads.clear()
        assert await persistence.list_current(subject_hash=SUBJECT_HASH, credentialless=False) == as_before
        assert _opened(reads) == set(_ids([*agents, *controls[:2]]))
    finally:
        await pool.close()


@pytest.mark.asyncio
async def test_a_card_that_carries_a_credential_later_is_shown_whoever_wrote_it(tmp_path):
    pool, rows, store, service, persistence, agents, controls = await _world(tmp_path)
    try:
        # The same id with a credential in its next version: nothing in a Card's history forbids the list to see it.
        later = replace(agents[0], access_id=controls[0].access_id, card_revision=2)
        await service.commit(later, subject_hash=SUBJECT_HASH, expected_revision=1, now=NOW)
        shown = _ids(await persistence.list_current(subject_hash=SUBJECT_HASH, credentialless=False))
        assert controls[0].access_id in shown

        # An older Connection Hub writes the pointer and leaves the column as it was: the names no longer agree.
        async with rows.pool.acquire() as connection:
            await connection.execute(
                f"UPDATE {rows.schema}.connection_hub_card_pointers SET credentialless_revisions=$1 WHERE access_id=$2",
                ["an-earlier-version.json"], controls[0].access_id)
        assert _ids(await persistence.list_current(subject_hash=SUBJECT_HASH, credentialless=False)) == shown
    finally:
        await pool.close()


@pytest.mark.asyncio
async def test_rows_from_before_are_looked_at_once(tmp_path, monkeypatch):
    pool, rows, store, _, persistence, agents, controls = await _world(tmp_path)
    try:
        expected = await persistence.list_current(subject_hash=SUBJECT_HASH, credentialless=False)
        await _without_the_column(rows)
        assert await store.fill_credentialless(subject_hash=SUBJECT_HASH) == 5
        assert await store.fill_credentialless(subject_hash=SUBJECT_HASH) == 0
        reads = _count_reads(monkeypatch)
        assert await persistence.list_current(subject_hash=SUBJECT_HASH, credentialless=False) == expected
        assert _opened(reads) == set(_ids(agents))
    finally:
        await pool.close()


@pytest.mark.asyncio
async def test_the_first_list_has_the_rows_from_before_looked_at_beside_it_and_the_next_is_quick(tmp_path, monkeypatch):
    pool, rows, store, _, persistence, agents, _ = await _world(tmp_path)

    async def shown():
        return await persistence.list_current(subject_hash=SUBJECT_HASH, credentialless=False)
    try:
        expected = await shown()
        assert not store_module._FILLING, "nothing to look at: nothing is started"
        await _without_the_column(rows)
        started, look = [], store.fill_credentialless

        async def counted(**about):
            started.append(1)
            return await look(**about)
        monkeypatch.setattr(store, "fill_credentialless", counted)
        assert await asyncio.gather(shown(), shown()) == [expected, expected]
        await asyncio.gather(*store_module._FILLING.values())
        assert len(started) == 1, "two lists at once start one look"
        assert not store_module._FILLING and await store.fill_credentialless(subject_hash=SUBJECT_HASH) == 0
        reads = _count_reads(monkeypatch)
        assert await shown() == expected and _opened(reads) == set(_ids(agents))
        assert not store_module._FILLING
    finally:
        await pool.close()


@pytest.mark.asyncio
async def test_a_look_that_fails_leaves_the_list_right_and_is_tried_again_after_a_rest(tmp_path, monkeypatch):
    pool, rows, store, _, persistence, _, _ = await _world(tmp_path)
    try:
        expected = await persistence.list_current(subject_hash=SUBJECT_HASH, credentialless=False)
        await _without_the_column(rows)

        tried = []

        async def away(**_):
            tried.append(1)
            raise OSError("away")
        monkeypatch.setattr(store, "fill_credentialless", away)
        for looks in (1, 1, 2):   # the second list comes while the owner rests, the third after it
            if looks == 2:
                store_module._RESTS_UNTIL.clear()
            assert await persistence.list_current(subject_hash=SUBJECT_HASH, credentialless=False) == expected
            await asyncio.gather(*store_module._FILLING.values())
            assert len(tried) == looks and not store_module._FILLING
    finally:
        await pool.close()


@pytest.mark.asyncio
async def test_a_revoked_card_nobody_can_read_starts_one_look_and_not_one_at_every_list(tmp_path, monkeypatch):
    pool, rows, store, _, persistence, _, controls = await _world(tmp_path)
    try:
        expected = await persistence.list_current(subject_hash=SUBJECT_HASH, credentialless=False)
        await _without_the_column(rows)
        gone = controls[2].access_id   # the revoked one: the list never opens it, so nobody notices
        pointer = await store.read_current(subject_hash=SUBJECT_HASH, access_id=gone)
        store.revision_path(subject_hash=SUBJECT_HASH, access_id=gone, revision_name=pointer.revision_name).unlink()
        filled, look = [], store.fill_credentialless

        async def counted(**about):
            filled.append(await look(**about))
            return filled[-1]
        monkeypatch.setattr(store, "fill_credentialless", counted)
        for _ in range(4):
            assert await persistence.list_current(subject_hash=SUBJECT_HASH, credentialless=False) == expected
            await asyncio.gather(*store_module._FILLING.values())
        assert filled == [4]
    finally:
        await pool.close()


@pytest.mark.asyncio
async def test_a_version_that_cannot_be_read_is_never_called_credentialless(tmp_path):
    pool, rows, store, _, persistence, _, controls = await _world(tmp_path)
    try:
        await _without_the_column(rows)
        pointer = await store.read_current(subject_hash=SUBJECT_HASH, access_id=controls[0].access_id)
        store.revision_path(subject_hash=SUBJECT_HASH, access_id=controls[0].access_id,
                            revision_name=pointer.revision_name).write_text("{}")
        assert await store.fill_credentialless(subject_hash=SUBJECT_HASH) == 4
        with pytest.raises(CardUnavailable):
            await persistence.list_current(subject_hash=SUBJECT_HASH, credentialless=False)
    finally:
        await pool.close()


@pytest.mark.asyncio
@pytest.mark.parametrize("decision", ["committed", "aborted"])
async def test_a_transaction_names_both_versions_and_its_end_the_one_that_stays(tmp_path, decision):
    pool, rows, store, service, persistence, agents, controls = await _world(tmp_path)
    try:
        before = controls[0]
        after = replace(before, card_revision=2, label="changed in a transaction")

        async def held(work):
            async with service._mutation_lock(  # type: ignore[attr-defined]
                    lock_path=tmp_path / "card.lock", resource_id=f"delegated-card:{before.access_id}",
                    operation="test", wait_seconds=5.0):
                await store.read_pointer_document(subject_hash=SUBJECT_HASH, access_id=before.access_id)
                await work
                return await store.read_pointer_document(subject_hash=SUBJECT_HASH, access_id=before.access_id)

        async def shown():
            return sorted(_ids(await persistence.list_current(subject_hash=SUBJECT_HASH, credentialless=False)))

        tx.bind_transaction_decisions(store, Decisions())
        staged = await held(_stage(store, before, after))
        known, some_are_new = await rows.read_owner_credentialless(subject_hash=SUBJECT_HASH)
        assert not some_are_new
        assert known[before.access_id] == {staged["before"]["revision_name"], staged["after"]["revision_name"]}
        assert await shown() == sorted(_ids(agents))

        await held(_decide(store, decision))
        assert await shown() == sorted(_ids(agents))
        everything = {card.access_id: card.card_revision
                      for card in await persistence.list_current(subject_hash=SUBJECT_HASH)}
        assert everything[before.access_id] == (2 if decision == "committed" else 1)
    finally:
        await pool.close()
