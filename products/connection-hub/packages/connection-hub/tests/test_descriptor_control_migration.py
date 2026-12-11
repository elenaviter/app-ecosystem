"""Migration: per-user descriptor Control copies to the one shared Control.

Dry run reads only and lists each copy and how it differs; apply rebinds each
Agent Card still on its owner's copy to the shared Control, then revokes the
copy; a second apply finds nothing. An administrator's override on
their own copy is listed, never carried over.
"""

from __future__ import annotations

import time
from dataclasses import replace

import pytest

from connection_hub.delegated_credentials.agent_capability_control import AGENT_DESCRIPTOR_CARD_EDIT_PROVENANCE_KEY
from connection_hub.delegated_credentials.cards.store import subject_hash_for
from connection_hub.delegated_credentials.controls.model import control_card_id_for_issuer
from connection_hub.delegated_credentials.descriptor_control_migration import migrate_descriptor_controls
from test_agent_capability_control_sync import OWNER, RESOURCE
from test_descriptor_agent_card_transaction import _current, _world


def card_service_of(service):
    from connection_hub.delegated_credentials.cards.card_participant import PARTICIPANT
    return service._card_coordinator[0].participants[PARTICIPANT]._service


async def _with_legacy_copy(tmp_path, *, edited=False, shared_published=True):
    service, store, decisions, resident, shared, card_service, _ = await _world(
        tmp_path, control_published=shared_published)
    legacy_id = control_card_id_for_issuer("kdcube_agent_descriptor", RESOURCE, grantor_subject=OWNER)
    copy = replace(shared, access_id=legacy_id, grantor_subject=OWNER, card_revision=1,
                   label="Administrator's own copy" if edited else shared.label,
                   provenance={AGENT_DESCRIPTOR_CARD_EDIT_PROVENANCE_KEY: True} if edited else {})
    await card_service.commit(copy, subject_hash=subject_hash_for(OWNER), expected_revision=0, now=int(time.time()))
    # The fixture's persistence serves handles per Card id; a Control has empty ones.
    service._persistence.handles[legacy_id] = service._persistence.handles[shared.access_id]
    legacy_card = replace(resident, card_revision=resident.card_revision + 1, control_card=replace(
        resident.control_card, control_id=legacy_id, holder_subject="", control_revision=copy.card_revision))
    await card_service.commit(legacy_card, subject_hash=subject_hash_for(OWNER),
                              expected_revision=resident.card_revision, now=int(time.time()))
    return service, store, legacy_card, copy, shared


@pytest.mark.asyncio
async def test_a_dry_run_lists_each_copy_and_changes_nothing(tmp_path):
    service, store, card, copy, shared = await _with_legacy_copy(tmp_path, edited=True)

    report = await migrate_descriptor_controls(service, store, apply=False)

    assert report["applied"] is False and report["per_user_copies"] == 1 and report["shared_controls"] == 1
    assert report["administrator_edited_copies"] == 1
    [row] = report["copies"]
    assert row == {"agent": RESOURCE, "owner": OWNER, "control_id": copy.access_id, "administrator_edited": True,
                   "differs_from_shared": [], "changes": {}, "bound_agent_cards": 1, "expired_agent_cards": 0,
                   "own_connectors_lost": []}
    assert await _current(store, card) == card and await _current(store, copy) == copy


@pytest.mark.asyncio
async def test_apply_rebinds_the_card_revokes_the_copy_and_is_idempotent(tmp_path):
    service, store, card, copy, shared = await _with_legacy_copy(tmp_path, edited=True)
    revoked = []

    async def revoke(user, *, control_id, expected_card_revision=None, precondition=None):
        # The revocation itself is the ordinary Card lifecycle (tested there);
        # this fixture's persistence does not model it.
        revoked.append((user, control_id))
        current = await _current(store, copy)
        from connection_hub.delegated_credentials.cards.store import subject_hash_for as hash_for
        await card_service_of(service).commit(replace(current, card_revision=current.card_revision + 1,
                                                      state="revoked"),
                                              subject_hash=hash_for(OWNER), expected_revision=current.card_revision,
                                              now=int(time.time()))
        return {"ok": True}

    service.control_card_revoke = revoke

    report = await migrate_descriptor_controls(service, store, apply=True)
    assert revoked == [({"user_id": OWNER}, copy.access_id)]

    assert report["counts"] == {"agent_cards_rebound": 1, "copies_revoked": 1}, report
    rebound = await _current(store, card)
    assert (rebound.control_card.holder_subject, rebound.control_card.control_id) == (
        shared.grantor_subject, shared.access_id)
    assert rebound.control_card.control_revision == shared.card_revision
    assert (await _current(store, copy)).state != "active"
    # The administrator's override was not carried over: the shared Control is unchanged.
    assert await _current(store, shared) == shared

    again = await migrate_descriptor_controls(service, store, apply=True)
    assert again["per_user_copies"] == 0 and again["counts"] == {}


@pytest.mark.asyncio
async def test_the_report_names_a_card_it_could_not_rebind_and_keeps_the_copy(tmp_path):
    from connection_hub.delegated_credentials.descriptor_agent_card import DescriptorAgentCardRefused

    service, store, card, copy, shared = await _with_legacy_copy(tmp_path)

    async def refuse(*args, **kwargs):
        raise DescriptorAgentCardRefused("agent_capability_control_revision_conflict", retryable=True)

    service._persist_descriptor_agent_edit = refuse
    revoked = []

    async def revoke(user, *, control_id, expected_card_revision=None, precondition=None):
        revoked.append(control_id)
        return {"ok": True}

    service.control_card_revoke = revoke

    report = await migrate_descriptor_controls(service, store, apply=True)
    [row] = report["copies"]
    assert row["rebind_failed"] == [{"access_id": card.access_id, "owner": OWNER,
                                     "error": "agent_capability_control_revision_conflict"}]
    assert "revoke_failed" not in row and revoked == []
    assert report["counts"]["copies_kept_still_bound"] == 1


@pytest.mark.asyncio
async def test_the_report_names_a_copy_it_could_not_revoke(tmp_path):
    service, store, card, copy, shared = await _with_legacy_copy(tmp_path)

    async def refused(user, *, control_id, expected_card_revision=None, precondition=None):
        return {"ok": False, "error": "control_card_unavailable", "status": 503}

    service.control_card_revoke = refused

    report = await migrate_descriptor_controls(service, store, apply=True)
    [row] = report["copies"]
    assert row["rebind_failed"] == []
    assert row["revoke_failed"] == "control_card_unavailable"
    assert report["counts"]["revoke_refused"] == 1


async def _upgraded_in_place(tmp_path):
    """The runtime as an in-place upgrade leaves it: a per-user copy, and no shared Control ever published."""

    return await _with_legacy_copy(tmp_path, shared_published=False)


@pytest.mark.asyncio
async def test_a_dry_run_names_the_agents_whose_shared_control_the_apply_publishes(tmp_path):
    service, store, card, copy, shared = await _upgraded_in_place(tmp_path)
    asked = []

    async def publish(issuer_ref):
        asked.append(issuer_ref)
        return "published"

    report = await migrate_descriptor_controls(service, store, apply=False, publish_shared=publish)

    assert asked == [] and report["shared_controls"] == 0
    assert report["shared_to_publish"] == [RESOURCE]
    [row] = report["copies"]
    assert row["differs_from_shared"] == ["shared_control_not_published"] and "shared_publication" not in row


@pytest.mark.asyncio
async def test_apply_publishes_a_missing_shared_control_and_the_next_apply_rebinds_to_it(tmp_path):
    service, store, card, copy, shared = await _upgraded_in_place(tmp_path)
    asked = []

    async def publish(issuer_ref):
        # What the application's first publication does: it creates the shared Control.
        asked.append(issuer_ref)
        await card_service_of(service).commit(shared, subject_hash=subject_hash_for(shared.grantor_subject),
                                              expected_revision=0, now=int(time.time()))
        return "published"

    async def revoke(user, *, control_id, expected_card_revision=None, precondition=None):
        return {"ok": True}

    service.control_card_revoke = revoke

    report = await migrate_descriptor_controls(service, store, apply=True, publish_shared=publish)

    # The run acts only on what it read: the shared Control it just published is not in that read,
    # so the copy and its Agent Card stay for the next run.
    assert asked == [RESOURCE]
    [row] = report["copies"]
    assert row["shared_publication"] == "published" and row["differs_from_shared"] == ["shared_control_not_published"]
    assert report["counts"]["shared_publication_published"] == 1
    assert report["counts"]["skipped_shared_published_this_run"] == 1
    assert "agent_cards_rebound" not in report["counts"]
    assert await _current(store, card) == card

    digest = (await migrate_descriptor_controls(service, store, apply=False))["report_digest"]
    report = await migrate_descriptor_controls(service, store, apply=True, publish_shared=publish,
                                               expected_digest=digest)
    assert asked == [RESOURCE] and report["shared_controls"] == 1
    assert report["counts"]["agent_cards_rebound"] == 1
    published = await _current(store, shared)
    rebound = await _current(store, card)
    assert (rebound.control_card.holder_subject, rebound.control_card.control_id) == (
        published.grantor_subject, published.access_id)
    assert rebound.control_card.control_revision == published.card_revision


@pytest.mark.asyncio
async def test_a_revoked_shared_control_is_refused_and_the_copy_stays(tmp_path):
    from connection_hub.delegated_credentials.cards.store import subject_hash_for as hash_for

    service, store, card, copy, shared = await _with_legacy_copy(tmp_path)
    current = await _current(store, shared)
    await card_service_of(service).commit(replace(current, card_revision=current.card_revision + 1, state="revoked"),
                                          subject_hash=hash_for(shared.grantor_subject),
                                          expected_revision=current.card_revision, now=int(time.time()))

    async def publish(issuer_ref):
        # The Hub refuses to publish onto a Control that is not active.
        return "refused:agent_descriptor_control_not_active"

    report = await migrate_descriptor_controls(service, store, apply=True, publish_shared=publish)

    [row] = report["copies"]
    assert row["shared_publication"] == "refused:agent_descriptor_control_not_active"
    assert report["counts"]["shared_publication_refused"] == 1
    assert report["counts"]["skipped_shared_not_published"] == 1
    assert await _current(store, card) == card and (await _current(store, copy)).state == "active"


@pytest.mark.asyncio
async def test_an_agent_whose_application_cannot_publish_keeps_its_copy_and_says_why(tmp_path):
    service, store, card, copy, shared = await _upgraded_in_place(tmp_path)

    async def publish(issuer_ref):
        return "unavailable"

    report = await migrate_descriptor_controls(service, store, apply=True, publish_shared=publish)

    [row] = report["copies"]
    assert row["shared_publication"] == "unavailable"
    assert report["counts"]["shared_publication_unavailable"] == 1
    assert report["counts"]["skipped_shared_not_published"] == 1
    assert await _current(store, card) == card and (await _current(store, copy)).state == "active"


@pytest.mark.asyncio
async def test_a_publisher_that_raises_is_reported_not_propagated(tmp_path):
    service, store, card, copy, shared = await _upgraded_in_place(tmp_path)

    async def publish(issuer_ref):
        raise RuntimeError("boom")

    report = await migrate_descriptor_controls(service, store, apply=True, publish_shared=publish)

    [row] = report["copies"]
    assert row["shared_publication"] == "failed:RuntimeError"
    assert report["counts"]["shared_publication_failed"] == 1
    assert report["counts"]["skipped_shared_not_published"] == 1


@pytest.mark.asyncio
async def test_nothing_is_read_after_publication(tmp_path):
    service, store, card, copy, shared = await _upgraded_in_place(tmp_path)
    read = store.read_current_authority
    published = []

    async def publish(issuer_ref):
        published.append(issuer_ref)
        await card_service_of(service).commit(shared, subject_hash=subject_hash_for(shared.grantor_subject),
                                              expected_revision=0, now=int(time.time()))
        return "published"

    async def flaky(*, subject_hash, access_id):
        if published and access_id == card.access_id:
            raise OSError("gone")
        return await read(subject_hash=subject_hash, access_id=access_id)

    store.read_current_authority = flaky

    report = await migrate_descriptor_controls(service, store, apply=True, publish_shared=publish)

    # The plan comes from the one read before publication; a store that fails afterwards is never asked.
    assert published == [RESOURCE]
    assert not any(key.startswith("read_error") for key in report["counts"])


async def _expire(service, store, card):
    current = await _current(store, card)
    expired = replace(current, card_revision=current.card_revision + 1, expires_at=int(time.time()) - 5)
    await card_service_of(service).commit(expired, subject_hash=subject_hash_for(OWNER),
                                          expected_revision=current.card_revision, now=int(time.time()))
    return expired


@pytest.mark.asyncio
async def test_an_expired_card_is_left_unrenewed_and_its_copy_is_revoked(tmp_path):
    # A Card transaction never writes an expired Card; the owner's next sync
    # renews it onto the shared Control, even with the copy revoked.
    service, store, card, copy, shared = await _with_legacy_copy(tmp_path)
    expired = await _expire(service, store, card)
    edits, revoked = [], []

    async def edit(*args, **kwargs):
        edits.append(args)

    async def revoke(user, *, control_id, expected_card_revision=None, precondition=None):
        revoked.append(control_id)
        return {"ok": True}

    service._persist_descriptor_agent_edit = edit
    service.control_card_revoke = revoke

    dry = await migrate_descriptor_controls(service, store, apply=False)
    [row] = dry["copies"]
    assert (row["bound_agent_cards"], row["expired_agent_cards"]) == (1, 1)

    report = await migrate_descriptor_controls(service, store, apply=True)

    assert edits == [] and revoked == [copy.access_id]
    assert report["counts"] == {"agent_cards_left_expired": 1, "copies_revoked": 1,
                                "copies_revoked_with_expired_cards": 1}, report
    [row] = report["copies"]
    assert row["rebind_failed"] == [] and "revoke_failed" not in row
    assert await _current(store, card) == expired


@pytest.mark.asyncio
async def test_a_card_whose_expiry_cannot_be_read_is_still_rebound(tmp_path):
    service, store, card, copy, shared = await _with_legacy_copy(tmp_path)

    class Unreadable:
        def __init__(self, cards):
            self._cards = cards

        async def load(self, access_id, *, subject_hash):
            raise OSError("handles unavailable")

        def __getattr__(self, name):
            return getattr(self._cards, name)

    cards = service._cards
    service._cards = lambda: Unreadable(cards())

    async def revoke(user, *, control_id, expected_card_revision=None, precondition=None):
        return {"ok": True}

    service.control_card_revoke = revoke

    report = await migrate_descriptor_controls(service, store, apply=False)
    assert report["counts"] == {"expiry_read_error_OSError": 1}
    [row] = report["copies"]
    assert row["expired_agent_cards"] == 0
