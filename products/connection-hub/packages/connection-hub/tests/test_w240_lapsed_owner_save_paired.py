"""An owner's Save of a lapsed hosted Agent Card after an administrator changed its Control (W240).

A Card whose capability lease lapsed shows AWAITING SYNC, and its binding still
names the Control revision of its last sync. Its owner's Save renews the lease
through resident issuance; before W240 that branch kept the old binding and
answered 503 ``agent_capability_control_revision_conflict`` until the agent sent
a message, and so did the selection Save. The live Card's Save already pins the
Card to the live Control; resident issuance now does the same for every caller.

Paired with the platform SDK and a PostgreSQL/Redis pair, like the other
resident-issuance tests (CONNECTION_HUB_TEST_POSTGRES_DSN, REDIS_URL).
"""

from __future__ import annotations

import pytest

pytest.importorskip("kdcube_ai_app", reason="the paired SDK source must be installed on the test worker")

from test_descriptor_resident_issuance_paired import (  # noqa: E402
    EXPIRY_TEST_LEASE_SECONDS,
    OWNER,
    USER,
    _paired,
    _past_expiry,
    _request,
    _usable,
)
from connection_hub.delegated_credentials.descriptor_resident_issuance import issue_descriptor_resident  # noqa: E402


async def _lapsed_after_an_administrators_change(w):
    """A Card bound to the Control's revision N, the Control at N+1, the lease lapsed."""
    old = await issue_descriptor_resident(w.service, USER, **_request(w, lease_seconds=EXPIRY_TEST_LEASE_SECONDS))
    control = (await w.service._load_record_any_state(
        w.control.access_id, grantor_subject=w.control.grantor_subject))[0]
    assert old.control_card.control_revision == control.card_revision

    # An administrator saves the shared Control while the Card is unused.
    admin = await w.service.update_access(
        USER, access_id=control.access_id, holder_subject=control.grantor_subject,
        resource_grants={key: list(value) for key, value in control.resource_grants.items()},
        resource_operations={key: list(value) for key, value in control.resource_operations.items()},
        named_service_operations=control.named_service_operations.to_stored(),
        expected_card_revision=control.card_revision, expected_catalog_version=control.catalog_version,
        composition_mode="and", properties=control.properties, account_scope={}, label="Administrator's edit")
    assert admin["ok"], admin
    changed = (await w.service._load_record_any_state(
        control.access_id, grantor_subject=control.grantor_subject))[0]
    assert changed.card_revision > old.control_card.control_revision

    # The lease lapses: the editor shows AWAITING SYNC.
    await _past_expiry(w, old.expires_at)
    return old, changed


async def _renewed_on_the_live_control(w, old, changed):
    saved = (await w.service._load_record_any_state(old.access_id, grantor_subject=OWNER))[0]
    assert saved.control_card.control_revision == changed.card_revision
    assert saved.expires_at > old.expires_at and saved.session_id != old.session_id
    assert await _usable(w, saved.access_token) is not None and w.service._minter.await_count == 0


@pytest.mark.asyncio
async def test_a_lapsed_cards_owner_save_after_a_control_change_needs_no_agent_message(tmp_path):
    async with _paired(tmp_path) as w:
        old, changed = await _lapsed_after_an_administrators_change(w)

        # The owner opens Edit and saves, with no agent message in between.
        # (USER is the owner; this fixture's catalog lets only its role delegate these grants.)
        answer = await w.service.update_access(
            USER, access_id=old.access_id,
            resource_grants={key: list(value) for key, value in old.resource_grants.items()},
            resource_operations={key: list(value) for key, value in old.resource_operations.items()},
            expected_card_revision=old.card_revision, expected_catalog_version=old.catalog_version,
            _keep_grants=True,
        )

        assert answer["ok"], answer
        await _renewed_on_the_live_control(w, old, changed)


@pytest.mark.asyncio
async def test_a_lapsed_cards_selection_save_after_a_control_change_needs_no_agent_message(tmp_path):
    from test_descriptor_agent_consent import READ, _policy_with_named_operations

    async with _paired(tmp_path) as w:
        old, changed = await _lapsed_after_an_administrators_change(w)

        # The same dead end on the editor's other Save: the agent's capability selection.
        choice = {**_policy_with_named_operations(READ), "resource": w.arguments["capability_authority"]["resource"]}
        answer = await w.service.update_agent_capability_selection(
            USER, access_id=old.access_id, expected_card_revision=old.card_revision, selected_capabilities=choice)

        assert answer["ok"], answer
        await _renewed_on_the_live_control(w, old, changed)
