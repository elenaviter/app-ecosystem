"""An administrator-narrowed Control is what the picker offers, and never what a Card or a conversation forgets.

The descriptor Control holds two parts: the capability ceiling the descriptor
declared, and the standard part an administrator may narrow. What a user can
choose now is the ceiling as the live Control allows it. A choice the
administrator removed reads as not permitted, and the platform's refusal names
the administrator. It is not deleted: the Control applies when a call is made,
so the choice works again once the Control is restored, in every conversation,
with no new Save. Live 2026-12-08 (a two-account window): a conversation
created while the Control excluded an operation never got it back.
"""

from __future__ import annotations

import pytest

from connection_hub.delegated_credentials.agent_capability_policy import (
    AGENT_CAPABILITY_AUTHORITY_PROPERTY,
    CAPABILITY_ALLOWED_SELECTED,
    CAPABILITY_NOT_ALLOWED,
)
from test_agent_capability_control_sync import (
    AGENT, APPLICATION, HOLDER, NAMED_RESOURCE, OWNER, _policy_with_named_operations,
)
from test_agent_grant_check_turn import _world
from test_descriptor_agent_consent import POST, READ, _selection, _sync_arguments

ADMIN = {"user_id": OWNER, "roles": ["kdcube:role:super-admin"]}
BOTH = {NAMED_RESOURCE: ["named_services:use", "slack:read", "slack:post"]}


async def _set_control(service, control_id, operations, grants):
    loaded = await service._load_record_any_state(control_id, grantor_subject=HOLDER)
    control = loaded[0]
    changed = await service.update_access(
        ADMIN, access_id=control.access_id, holder_subject=HOLDER,
        resource_grants={NAMED_RESOURCE: grants}, resource_operations={NAMED_RESOURCE: ["named_services_call"]},
        named_service_operations={NAMED_RESOURCE: {"slack": operations}}, account_scope={},
        expected_card_revision=control.card_revision, expected_catalog_version=control.catalog_version,
        composition_mode="and", properties=control.properties, request_id=f"admin-{'-'.join(operations)}")
    assert changed["ok"], changed
    return changed


async def _narrowed_world(tmp_path):
    """The owner holds both operations; then an administrator removes ``object.list`` from the Control."""
    service, resident, slices = await _world(tmp_path)
    synced = await service.sync_agent_capability_control({"user_id": OWNER}, **_sync_arguments())
    assert synced["ok"], synced
    control_id = synced["control_card"]["access_id"]
    await _set_control(service, control_id, [POST], ["named_services:use", "slack:post"])
    return service, resident, slices, control_id


async def _check(service, resident, operation, conversation):
    return await service.agent_namespace_grant_state(grantor_subject=OWNER, client_id=resident.client_id,
                                                     namespace="slack", operation=operation,
                                                     conversation_id=conversation, turn_id="t1")


@pytest.mark.asyncio
async def test_an_operation_the_administrator_removed_is_not_permitted_in_the_picker(tmp_path) -> None:
    service, _resident, _slices, control_id = await _narrowed_world(tmp_path)
    answer = await service.sync_agent_capability_control({"user_id": OWNER}, **_sync_arguments())
    assert answer["ok"], answer
    offered = set(answer["authority"]["capabilities"]["named_service_operations"])
    assert f"slack/{READ}" not in offered, "the platform reads this as the Control's ceiling"
    assert answer["states"]["named_service_operations"][f"slack/{READ}"] == CAPABILITY_NOT_ALLOWED
    assert answer["states"]["named_service_operations"][f"slack/{POST}"] == CAPABILITY_ALLOWED_SELECTED
    # The stored ceiling keeps the descriptor's choice: restoring the Control needs no publication.
    stored = (await service._load_record_any_state(control_id, grantor_subject=HOLDER))[0]
    assert f"slack/{READ}" in stored.properties[AGENT_CAPABILITY_AUTHORITY_PROPERTY]["capabilities"][
        "named_service_operations"]


@pytest.mark.asyncio
async def test_the_picker_offers_the_operation_again_once_the_control_is_restored(tmp_path) -> None:
    service, _resident, _slices, control_id = await _narrowed_world(tmp_path)
    await _set_control(service, control_id, [READ, POST], BOTH[NAMED_RESOURCE])
    answer = await service.sync_agent_capability_control({"user_id": OWNER}, **_sync_arguments())
    assert answer["ok"], answer
    assert answer["states"]["named_service_operations"][f"slack/{READ}"] == CAPABILITY_ALLOWED_SELECTED


@pytest.mark.asyncio
@pytest.mark.parametrize("sent", [(READ, POST), (POST,)], ids=["picker-sends-held-choice", "picker-omits-it"])
async def test_a_conversation_created_while_narrowed_gets_the_operation_back_when_restored(tmp_path, sent) -> None:
    service, resident, _slices, control_id = await _narrowed_world(tmp_path)
    # The owner saves the Card while the Control is narrowed. The picker shows the removed
    # operation as not permitted, so it may or may not send it; neither is a removal.
    saved = await service.sync_agent_capability_control(
        {"user_id": OWNER}, **_sync_arguments(), selected_capabilities=_policy_with_named_operations(*sent),
        replace_selection=True)
    assert saved["ok"], saved
    # A conversation created now is seeded while the Control excludes the operation.
    narrowed = await _check(service, resident, READ, "created-while-narrowed")
    assert narrowed["granted"] is False
    await _set_control(service, control_id, [READ, POST], BOTH[NAMED_RESOURCE])
    restored = await _check(service, resident, READ, "created-while-narrowed")
    assert restored["granted"] is True, restored
    assert (await _check(service, resident, POST, "created-while-narrowed"))["granted"] is True


@pytest.mark.asyncio
async def test_a_choice_the_card_never_held_is_not_added_outside_the_control(tmp_path) -> None:
    """Keeping a held choice never becomes a way around the Control."""
    from test_descriptor_agent_consent import _consent_world

    service, _store, _decisions, resident, control, _, _ = await _consent_world(tmp_path)
    assert f"slack/{POST}" not in _selection(resident)
    await _set_control(service, control.access_id, [READ], ["named_services:use", "slack:read"])
    refused = await service.sync_agent_capability_control(
        {"user_id": OWNER}, **_sync_arguments(), selected_capabilities=_policy_with_named_operations(READ, POST),
        replace_selection=True)
    assert refused["ok"] is False and refused["error"] == "agent_capability_selection_outside_control"


@pytest.mark.asyncio
async def test_an_owners_card_editor_save_while_narrowed_keeps_new_conversations_whole(tmp_path) -> None:
    """The Agent Card editor never sends a held choice the Control excludes; its Save is not a removal."""
    service, resident, _slices, control_id = await _narrowed_world(tmp_path)
    card = (await service._load_record_any_state(resident.access_id, grantor_subject=OWNER))[0]
    saved = await service.update_access(
        ADMIN, access_id=card.access_id,
        resource_grants={NAMED_RESOURCE: ["named_services:use", "slack:post"]},
        resource_operations={NAMED_RESOURCE: ["named_services_call"]},
        named_service_operations={NAMED_RESOURCE: {"slack": [POST]}},
        expected_card_revision=card.card_revision, expected_catalog_version=card.catalog_version,
        invocation_modes={}, _screen_save=True, request_id="owner-editor-save")
    assert saved["ok"], saved
    assert (await _check(service, resident, READ, "after-editor-save"))["granted"] is False
    await _set_control(service, control_id, [READ, POST], BOTH[NAMED_RESOURCE])
    assert (await _check(service, resident, READ, "after-editor-save"))["granted"] is True
