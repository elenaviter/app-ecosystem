"""The migration's apply acts only on the dry run an administrator reviewed.

A dry run carries ``report_digest``; an apply given ``expected_digest`` reads the
same state again first and refuses with ``migration_state_changed``, writing
nothing, when it changed. Each row says what the owner gains or loses.
"""

from __future__ import annotations

import time
from dataclasses import replace
from types import SimpleNamespace

import pytest

from connection_hub.delegated_credentials.cards.store import subject_hash_for
from connection_hub.delegated_credentials.controls.model import control_card_id_for_issuer
import connection_hub.delegated_credentials.descriptor_control_migration as migration
from connection_hub.delegated_credentials.descriptor_control_migration import _changes, migrate_descriptor_controls
from test_agent_capability_control_sync import OWNER, RESOURCE
from test_descriptor_agent_card_transaction import _current
from test_descriptor_control_migration import _with_legacy_copy, card_service_of


def _real_revoke(service):
    """The production persistence's revoke (cards/persistence.py) over this fixture's real CardService,
    which checks the revision and runs before_commit inside the Card's mutation section."""
    cards = card_service_of(service)

    async def forget(authority, *, subject_hash, revoked_authority=None, before_commit=None):
        guard = {"before_commit": before_commit} if before_commit is not None else {}
        await cards.revoke(subject_hash=subject_hash, access_id=authority.access_id,
                           expected_revision=authority.card_revision, revoked_authority=revoked_authority, **guard)

    async def forget_guarded(authority, *, subject_hash, before_commit):
        await forget(authority, subject_hash=subject_hash, before_commit=before_commit)

    service._persistence.forget = forget
    service._persistence.forget_guarded = forget_guarded


def _revoking(service, store, copy, revoked):
    # As revoke_access does: with an expected revision, a Card that moved is refused, not revoked.
    # The precondition runs as CardService.revoke runs it: after the revision check, before the commit.
    async def revoke(user, *, control_id, expected_card_revision=None, precondition=None):
        from connection_hub.delegated_credentials.cards.service import CardConflict

        current = await _current(store, copy)
        if expected_card_revision is not None and current.card_revision != expected_card_revision:
            return {"ok": False, "error": "delegated_card_revision_conflict", "reason": "card_revision_moved",
                    "status": 409}
        if precondition is not None:
            try:
                await precondition()
            except CardConflict as exc:
                return {"ok": False, "error": exc.reason, "status": 409}
        revoked.append(control_id)
        await card_service_of(service).commit(replace(current, card_revision=current.card_revision + 1,
                                                      state="revoked"),
                                              subject_hash=subject_hash_for(OWNER),
                                              expected_revision=current.card_revision, now=int(time.time()))
        return {"ok": True}
    return revoke


@pytest.mark.asyncio
async def test_a_dry_run_carries_a_digest_that_holds_while_nothing_changes(tmp_path):
    service, store, card, copy, shared = await _with_legacy_copy(tmp_path)

    first = await migrate_descriptor_controls(service, store, apply=False)
    second = await migrate_descriptor_controls(service, store, apply=False)

    assert first["report_digest"].startswith("sha256:") and first["report_digest"] == second["report_digest"]


@pytest.mark.asyncio
async def test_an_apply_with_the_reviewed_digest_migrates(tmp_path):
    service, store, card, copy, shared = await _with_legacy_copy(tmp_path)
    revoked = []
    service.control_card_revoke = _revoking(service, store, copy, revoked)
    digest = (await migrate_descriptor_controls(service, store, apply=False))["report_digest"]

    report = await migrate_descriptor_controls(service, store, apply=True, expected_digest=digest)

    assert report["ok"] is True and report["reviewed_digest"] == digest
    assert report["counts"] == {"agent_cards_rebound": 1, "copies_revoked": 1} and revoked == [copy.access_id]


@pytest.mark.asyncio
async def test_an_apply_after_the_state_changed_refuses_and_writes_nothing(tmp_path):
    service, store, card, copy, shared = await _with_legacy_copy(tmp_path)
    revoked = []
    service.control_card_revoke = _revoking(service, store, copy, revoked)
    digest = (await migrate_descriptor_controls(service, store, apply=False))["report_digest"]
    # After the review, the copy's owner edits it: the reviewed report no longer describes it.
    edited = replace(copy, card_revision=copy.card_revision + 1, label="Edited after the review")
    await card_service_of(service).commit(edited, subject_hash=subject_hash_for(OWNER),
                                          expected_revision=copy.card_revision, now=int(time.time()))

    refused = await migrate_descriptor_controls(service, store, apply=True, expected_digest=digest)

    assert refused["ok"] is False and refused["error"] == "migration_state_changed" and refused["applied"] is False
    assert refused["expected_digest"] == digest and refused["report_digest"] != digest
    assert revoked == [] and await _current(store, card) == card and await _current(store, edited) == edited


@pytest.mark.asyncio
async def test_an_unknown_digest_refuses_and_writes_nothing(tmp_path):
    service, store, card, copy, shared = await _with_legacy_copy(tmp_path)
    revoked = []
    service.control_card_revoke = _revoking(service, store, copy, revoked)

    refused = await migrate_descriptor_controls(service, store, apply=True, expected_digest="sha256:0")

    assert refused["error"] == "migration_state_changed" and revoked == []
    assert await _current(store, card) == card and await _current(store, copy) == copy


async def _bump(service, store, card, owner=OWNER, **changes):
    current = await _current(store, card)
    moved = replace(current, card_revision=current.card_revision + 1, **changes)
    await card_service_of(service).commit(moved, subject_hash=subject_hash_for(owner),
                                          expected_revision=current.card_revision, now=int(time.time()))
    return moved


# After the digest is validated, the state moves. Each case injects the change at a seam inside the
# run (the host read before a write, the write before the revoke, the store read itself), never by timing.

@pytest.mark.asyncio
async def test_an_agent_card_that_moves_after_validation_is_not_rebound(tmp_path):
    service, store, card, copy, shared = await _with_legacy_copy(tmp_path)
    revoked = []
    service.control_card_revoke = _revoking(service, store, copy, revoked)
    digest = (await migrate_descriptor_controls(service, store, apply=False))["report_digest"]
    load = service._load_record_any_state
    moved = []

    async def load_after_owner_edit(access_id, *, grantor_subject):
        if access_id == card.access_id and not moved:
            moved.append(await _bump(service, store, card, label="Edited by its owner"))
        return await load(access_id, grantor_subject=grantor_subject)

    service._load_record_any_state = load_after_owner_edit

    report = await migrate_descriptor_controls(service, store, apply=True, expected_digest=digest)

    assert report["ok"] is True and report["counts"]["rebind_skipped_changed"] == 1
    assert "agent_cards_rebound" not in report["counts"] and revoked == []
    [row] = report["copies"]
    assert row["rebind_failed"] == [{"access_id": card.access_id, "owner": OWNER,
                                     "error": "card_changed_since_review"}]
    # Nothing was written for it: the owner's edit is the current Card, still on the copy.
    assert await _current(store, card) == moved[0]


@pytest.mark.asyncio
async def test_a_source_copy_edited_after_validation_keeps_its_bindings(tmp_path):
    service, store, card, copy, shared = await _with_legacy_copy(tmp_path)
    revoked = []
    service.control_card_revoke = _revoking(service, store, copy, revoked)
    digest = (await migrate_descriptor_controls(service, store, apply=False))["report_digest"]
    load = service._load_record_any_state
    moved = []

    async def load_after_copy_edit(access_id, *, grantor_subject):
        # Between the validation and the rebind's commit, the copy's owner edits the copy.
        if access_id == card.access_id and not moved:
            moved.append(await _bump(service, store, copy, label="Edited after the review"))
        return await load(access_id, grantor_subject=grantor_subject)

    service._load_record_any_state = load_after_copy_edit

    report = await migrate_descriptor_controls(service, store, apply=True, expected_digest=digest)

    assert "agent_cards_rebound" not in report["counts"] and report["counts"]["rebind_skipped_changed"] == 1
    assert report["copies"][0]["rebind_failed"] == [{"access_id": card.access_id, "owner": OWNER,
                                                     "error": "source_copy_changed_since_review"}]
    # The Agent Card still names the copy, and the copy is not revoked.
    assert await _current(store, card) == card and revoked == []
    assert (await _current(store, moved[0])).state == "active"


@pytest.mark.asyncio
async def test_an_agent_card_bound_to_the_copy_after_validation_stops_its_revoke(tmp_path):
    service, store, card, copy, shared = await _with_legacy_copy(tmp_path)
    # The real control_card_revoke, down to CardService.revoke's mutation section.
    _real_revoke(service)
    digest = (await migrate_descriptor_controls(service, store, apply=False))["report_digest"]
    persist = service._persist_descriptor_agent_edit
    late = replace(card, access_id="agent-card-bound-later", card_revision=1)

    async def persist_then_a_new_binding(*args, **kwargs):
        result = await persist(*args, **kwargs)
        # After the reviewed Card moved, another Agent Card binds to the copy.
        await card_service_of(service).commit(late, subject_hash=subject_hash_for(OWNER), expected_revision=0,
                                              now=int(time.time()))
        return result

    service._persist_descriptor_agent_edit = persist_then_a_new_binding

    report = await migrate_descriptor_controls(service, store, apply=True, expected_digest=digest)

    assert report["counts"]["agent_cards_rebound"] == 1 and report["counts"]["revoke_skipped_bound"] == 1
    assert "copies_revoked" not in report["counts"]
    assert report["copies"][0]["revoke_failed"] == "copy_bound_since_review"
    assert (await _current(store, copy)).state == "active"
    assert (await _current(store, late)).control_card.control_id == copy.access_id


@pytest.mark.asyncio
async def test_a_copy_edited_between_its_rebinds_and_its_revoke_is_not_revoked(tmp_path):
    service, store, card, copy, shared = await _with_legacy_copy(tmp_path)
    revoked = []
    service.control_card_revoke = _revoking(service, store, copy, revoked)
    digest = (await migrate_descriptor_controls(service, store, apply=False))["report_digest"]
    persist = service._persist_descriptor_agent_edit
    moved = []

    async def persist_then_copy_edited(*args, **kwargs):
        result = await persist(*args, **kwargs)
        moved.append(await _bump(service, store, copy, label="Edited after the review"))
        return result

    service._persist_descriptor_agent_edit = persist_then_copy_edited

    report = await migrate_descriptor_controls(service, store, apply=True, expected_digest=digest)

    assert report["counts"]["agent_cards_rebound"] == 1 and report["counts"]["revoke_skipped_changed"] == 1
    assert "copies_revoked" not in report["counts"] and revoked == []
    assert report["copies"][0]["revoke_failed"] == "copy_changed_since_review"
    assert (await _current(store, moved[0])).state == "active"


@pytest.mark.asyncio
async def test_a_copy_that_appears_after_validation_is_not_acted_on(tmp_path, monkeypatch):
    service, store, card, copy, shared = await _with_legacy_copy(tmp_path)
    revoked = []
    service.control_card_revoke = _revoking(service, store, copy, revoked)
    digest = (await migrate_descriptor_controls(service, store, apply=False))["report_digest"]
    other = "user-arrived-later"
    late = replace(copy, access_id=control_card_id_for_issuer("kdcube_agent_descriptor", RESOURCE,
                                                              grantor_subject=other),
                   grantor_subject=other, card_revision=1)
    read = migration._active_cards
    reads = []

    async def read_then_a_copy_appears(store_, counts):
        cards = await read(store_, counts)
        reads.append(len(cards))
        if len(reads) == 1:
            await card_service_of(service).commit(late, subject_hash=subject_hash_for(other), expected_revision=0,
                                                  now=int(time.time()))
        return cards

    monkeypatch.setattr(migration, "_active_cards", read_then_a_copy_appears)

    report = await migrate_descriptor_controls(service, store, apply=True, expected_digest=digest)

    assert report["ok"] is True and report["per_user_copies"] == 1
    assert [row["control_id"] for row in report["copies"]] == [copy.access_id]
    assert revoked == [copy.access_id] and (await _current(store, late)).state == "active"


@pytest.mark.asyncio
async def test_the_real_revoke_runs_the_precondition_under_the_cards_lock_after_its_revision_check(tmp_path):
    from connection_hub.delegated_credentials.cards.service import CardConflict

    service, store, card, copy, shared = await _with_legacy_copy(tmp_path)
    _real_revoke(service)
    calls = []

    async def still_bound():
        calls.append("checked")
        raise CardConflict("control_card_still_bound")

    stale = await service.control_card_revoke({"user_id": OWNER}, control_id=copy.access_id,
                                              expected_card_revision=copy.card_revision + 5, precondition=still_bound)
    assert stale["error"] == "delegated_card_revision_conflict" and calls == []

    refused = await service.control_card_revoke({"user_id": OWNER}, control_id=copy.access_id,
                                                expected_card_revision=copy.card_revision, precondition=still_bound)
    assert refused["ok"] is False and refused["error"] == "control_card_still_bound" and calls == ["checked"]
    assert (await _current(store, copy)) == copy

    async def unbound():
        calls.append("clear")

    revoked = await service.control_card_revoke({"user_id": OWNER}, control_id=copy.access_id,
                                                expected_card_revision=copy.card_revision, precondition=unbound)
    assert revoked["ok"] is True and calls[-1] == "clear"
    assert (await _current(store, copy)).state != "active"


def test_a_rebind_bound_to_a_reviewed_control_is_not_retried_against_a_newer_one():
    import asyncio

    from connection_hub.delegated_credentials.automation_access import AutomationAccessService
    from connection_hub.delegated_credentials.descriptor_agent_card import DescriptorAgentCardRefused

    attempts = []

    class Host:
        async def _persist_descriptor_agent_edit_once(self, original, record, *, control, **kwargs):
            attempts.append(control.card_revision)
            if len(attempts) == 1:
                raise DescriptorAgentCardRefused("agent_capability_control_revision_conflict", retryable=True)
            return record

        async def _load_record_any_state(self, access_id, *, grantor_subject):
            return SimpleNamespace(card_revision=9), "active"

        async def _active_catalog(self):
            return None

    original = SimpleNamespace(control_card=SimpleNamespace(holder_subject="holder"))
    control = SimpleNamespace(access_id="control", grantor_subject="holder", card_revision=3)
    edit = AutomationAccessService._persist_descriptor_agent_edit

    with pytest.raises(DescriptorAgentCardRefused):
        asyncio.run(edit(Host(), original, "record", control=control, active_catalog=None, actor_subject="o",
                         retry_on_control_move=False))
    assert attempts == [3]
    attempts.clear()
    assert asyncio.run(edit(Host(), original, "record", control=control, active_catalog=None,
                            actor_subject="o")) == "record"
    assert attempts == [3, 9]


def test_each_differing_field_says_what_the_owner_gains_and_loses():
    copy = SimpleNamespace(
        resource_grants={"slack": ("read",), "github": ("read", "write")},
        resource_operations={"slack": ("chat.post",)},
        named_service_operations={"memory": {"notes": ("read", "write")}},
        properties={"limit": 1, "mode": "a"},
    )
    shared = SimpleNamespace(
        resource_grants={"slack": ("read",), "github": ("read",), "linkedin": ("read",)},
        resource_operations={"slack": ("chat.post", "chat.delete")},
        named_service_operations={"memory": {"notes": ("read",)}},
        properties={"limit": 2, "mode": "a"},
    )
    fields = ["resource_grants", "resource_operations", "named_service_operations", "properties"]

    assert _changes(copy, shared, fields) == {
        "resource_grants": {"gains": ["linkedin/read"], "loses": ["github/write"]},
        "resource_operations": {"gains": ["slack/chat.delete"], "loses": []},
        "named_service_operations": {"gains": [], "loses": ["memory/notes/write"]},
        # Property values are never shown: a value can be a policy document.
        "properties": {"changed": ["limit"]},
    }
    assert _changes(copy, None, fields) == {}
