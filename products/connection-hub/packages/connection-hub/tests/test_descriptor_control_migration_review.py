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
from connection_hub.delegated_credentials.descriptor_control_migration import _changes, migrate_descriptor_controls
from test_agent_capability_control_sync import OWNER
from test_descriptor_agent_card_transaction import _current
from test_descriptor_control_migration import _with_legacy_copy, card_service_of


def _revoking(service, store, copy, revoked):
    async def revoke(user, *, control_id):
        revoked.append(control_id)
        current = await _current(store, copy)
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
