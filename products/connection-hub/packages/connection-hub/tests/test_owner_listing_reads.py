# SPDX-License-Identifier: MIT
# Copyright (c) 2026 Elena Viter

"""How many files the listing of one person's Cards opens.

Opening the Connections page took 8.5 s for a person with about 250 live and 900 revoked Cards: each Card,
revoked ones included, had its revision file read three times. The pointer names the state, so a revoked Card
is never opened, and a live one is read once.
"""

from __future__ import annotations

from collections import Counter

import pytest

from connection_hub.delegated_credentials.card_succession import asserted_session
from connection_hub.delegated_credentials.cards import store as store_module
from connection_hub.delegated_credentials.cards import transaction_store
from connection_hub.delegated_credentials.cards.model import CARD_STATE_ACTIVE, CARD_STATE_REVOKED
from connection_hub.delegated_credentials.cards.pointer_authority import ABSENT_POINTER, PostgresCardRows
from connection_hub.delegated_credentials.cards.resolver import CardUnavailable
from connection_hub.delegated_credentials.cards.store import CardStorageError
from connection_hub.delegated_credentials.durable_io import read_json_or_none
from dataclasses import replace
from test_card_service import SUBJECT_HASH
from test_card_transaction_store import _setup
from test_credentialless_card_persistence import _Handles, _persistence

LIVE = 4
REVOKED = 6


async def _owner(tmp_path):
    store, service, first, _ = await _setup(tmp_path)
    live = [first.access_id]
    for index in range(LIVE - 1):
        card = replace(first, access_id=f"aut_live{index}")
        await service.commit(card, subject_hash=SUBJECT_HASH, expected_revision=0, now=1_780_000_000)
        live.append(card.access_id)
    gone = []
    for index in range(REVOKED):
        card = replace(first, access_id=f"aut_gone{index}")
        await service.commit(card, subject_hash=SUBJECT_HASH, expected_revision=0, now=1_780_000_000)
        await service.revoke(subject_hash=SUBJECT_HASH, access_id=card.access_id, expected_revision=1)
        gone.append(card.access_id)
    persistence = _persistence({}, _Handles({}))
    persistence._store = store  # type: ignore[attr-defined]
    return store, persistence, live, gone


def _count_reads(monkeypatch) -> Counter:
    """Every read of an existing file, by the Card it belongs to and the file's kind."""
    reads: Counter = Counter()

    async def counted(path):
        found = await read_json_or_none(path)
        if found is not None:
            card = next((part for part in path.parts if part.startswith("aut_")), "")
            reads[(card, "revision" if path.parent.name == "revisions" else path.name)] += 1
        return found

    monkeypatch.setattr(store_module, "read_json_or_none", counted)
    monkeypatch.setattr(transaction_store, "read_json_or_none", counted)
    return reads


@pytest.mark.asyncio
async def test_a_revoked_card_is_never_opened_and_a_live_one_once(tmp_path, monkeypatch):
    _, persistence, live, gone = await _owner(tmp_path)
    reads = _count_reads(monkeypatch)

    listed = await persistence.list_current(subject_hash=SUBJECT_HASH)

    assert sorted(card.access_id for card in listed) == sorted(live)
    assert all(card.state == CARD_STATE_ACTIVE for card in listed)
    assert {card: reads[(card, "revision")] for card in live} == {card: 1 for card in live}
    assert [card for card in gone if reads[(card, "revision")]] == []


@pytest.mark.asyncio
async def test_the_identity_lookup_still_sees_revoked_cards(tmp_path):
    _, persistence, live, gone = await _owner(tmp_path)

    listed = {card.access_id: card.state for card in await persistence.list_all_current(subject_hash=SUBJECT_HASH)}

    assert listed == {**{card: CARD_STATE_ACTIVE for card in live}, **{card: CARD_STATE_REVOKED for card in gone}}


class _Rows:
    """The pointer rows of one owner; a single-row read is counted."""

    def __init__(self, documents):
        self.documents, self.owner_reads, self.single_reads = documents, 0, []

    async def read_owner_pointers(self, *, subject_hash):
        assert subject_hash == SUBJECT_HASH
        self.owner_reads += 1
        return dict(self.documents)

    async def read_pointer(self, *, subject_hash, access_id, claim=True):
        assert claim is False
        self.single_reads.append(access_id)
        return self.documents.get(access_id), None

    async def read_marker(self, txn, *, claim=True):
        return None, None


@pytest.mark.asyncio
async def test_pointer_rows_are_one_query_and_the_row_wins_over_the_file(tmp_path):
    store, persistence, live, gone = await _owner(tmp_path)
    documents = {
        card: await read_json_or_none(store.current_path(subject_hash=SUBJECT_HASH, access_id=card))
        for card in [*live, *gone]
    }
    without_row, removed = live[1], live[2]
    del documents[without_row]
    documents[removed] = ABSENT_POINTER
    store.card_rows = rows = _Rows(documents)

    listed = await persistence.list_current(subject_hash=SUBJECT_HASH)

    # A Card nobody wrote since the rows came reads its file; a removed one stays removed although its file is there.
    assert sorted(card.access_id for card in listed) == sorted(card for card in live if card != removed)
    assert (rows.owner_reads, rows.single_reads) == (1, [without_row])


@pytest.mark.asyncio
async def test_unreadable_pointer_rows_make_the_listing_unavailable(tmp_path):
    store, persistence, _, _ = await _owner(tmp_path)

    class _Down(_Rows):
        async def read_owner_pointers(self, *, subject_hash):
            raise CardStorageError("rows_down")

    store.card_rows = _Down({})
    with pytest.raises(CardUnavailable):
        await persistence.list_current(subject_hash=SUBJECT_HASH)


@pytest.mark.asyncio
async def test_the_owner_query_names_the_tenant_the_project_and_the_owner():
    asked = []

    class _Connection:
        async def fetch(self, query, *args):
            asked.append((query, args))
            return [{"access_id": "aut_1", "document": b'{"a":1}'}]

    class _Pool:
        def acquire(self):
            return self

        async def __aenter__(self):
            return _Connection()

        async def __aexit__(self, *exc):
            return False

    rows = PostgresCardRows(_Pool(), schema="kdcube_t_p", tenant="t", project="p")
    assert await rows.read_owner_pointers(subject_hash="s" * 64) == {"aut_1": {"a": 1}}
    [(query, args)] = asked
    assert args == ("t", "p", "s" * 64)
    assert "tenant=$1 AND project=$2 AND subject_hash=$3" in query


@pytest.mark.asyncio
async def test_a_removed_card_stays_listed_with_its_first_date_and_its_session(tmp_path):
    """Earlier Hubs took from it how old an agent is (``services/new_sessions.py`` of the Connection Hub app). Whoever clears removed
    Cards for good makes an old agent look new there: keep the oldest date of each session first."""
    store, service, first, _ = await _setup(tmp_path)
    names = {"kdcube_machine_id": "m1", "kdcube_agent_session_id": "s1"}
    card = replace(first, access_id="aut_old", created_at=1_770_000_000, client_metadata={**first.client_metadata, **names})
    await service.commit(card, subject_hash=SUBJECT_HASH, expected_revision=0, now=1_780_000_000)
    await service.revoke(subject_hash=SUBJECT_HASH, access_id="aut_old", expected_revision=1)
    persistence = _persistence({}, _Handles({}))
    persistence._store = store  # type: ignore[attr-defined]

    [kept] = [one for one in await persistence.list_all_current(subject_hash=SUBJECT_HASH) if one.access_id == "aut_old"]

    assert (kept.state, kept.created_at) == (CARD_STATE_REVOKED, 1_770_000_000)
    assert asserted_session(kept) == ("m1", "s1")
