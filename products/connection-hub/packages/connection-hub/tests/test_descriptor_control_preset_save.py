"""An administrator's screen Save of a shared descriptor Control may change its preset, and only that."""

from __future__ import annotations

import copy

import pytest

from connection_hub.delegated_credentials.agent_capability_policy import (
    AGENT_CAPABILITY_AUTHORITY_PROPERTY,
    AGENT_CAPABILITY_DEFAULTS_PROPERTY,
)
from connection_hub.delegated_credentials.whole_card_save import WholeCardSaveRefused, checked_properties
from test_shared_descriptor_control import ADMIN, HOLDER, POST, READ, _publish, _service


async def _control():
    service, persistence = _service(named_services=True)
    published = await _publish(service, READ, POST)
    return service, persistence, persistence.records[published["control_card"]["access_id"]][0]


def _narrowed_defaults(properties: dict) -> dict:
    edited = copy.deepcopy(properties)
    edited[AGENT_CAPABILITY_DEFAULTS_PROPERTY]["capabilities"]["named_service_operations"] = ["slack/object.list"]
    return edited


@pytest.mark.asyncio
async def test_the_preset_defaults_may_change_within_the_ceiling() -> None:
    _, _, control = await _control()
    edited = _narrowed_defaults(dict(control.properties))
    kept = checked_properties(control, edited, own_my=False, administrator_preset=True)
    assert kept[AGENT_CAPABILITY_DEFAULTS_PROPERTY] == edited[AGENT_CAPABILITY_DEFAULTS_PROPERTY]
    assert kept[AGENT_CAPABILITY_AUTHORITY_PROPERTY] == control.properties[AGENT_CAPABILITY_AUTHORITY_PROPERTY]


@pytest.mark.asyncio
async def test_a_control_that_is_not_a_descriptor_control_still_refuses_a_property_change() -> None:
    _, _, control = await _control()
    with pytest.raises(WholeCardSaveRefused) as refused:
        checked_properties(control, _narrowed_defaults(dict(control.properties)), own_my=False)
    assert refused.value.reason == "managed_card_edit_fields_unsupported"


@pytest.mark.asyncio
async def test_the_descriptor_owned_ceiling_never_changes_in_this_save() -> None:
    _, _, control = await _control()
    edited = copy.deepcopy(dict(control.properties))
    edited[AGENT_CAPABILITY_AUTHORITY_PROPERTY]["capabilities"]["named_service_operations"] = ["slack/object.list"]
    with pytest.raises(WholeCardSaveRefused) as refused:
        checked_properties(control, edited, own_my=False, administrator_preset=True)
    assert refused.value.reason == "managed_card_edit_fields_unsupported"


@pytest.mark.asyncio
async def test_defaults_outside_the_ceiling_are_refused() -> None:
    _, _, control = await _control()
    edited = copy.deepcopy(dict(control.properties))
    edited[AGENT_CAPABILITY_DEFAULTS_PROPERTY]["capabilities"]["named_service_operations"] = [
        "slack/object.list", "slack/object.action.delete_everything"]
    with pytest.raises(WholeCardSaveRefused) as refused:
        checked_properties(control, edited, own_my=False, administrator_preset=True)
    assert refused.value.reason == "agent_capability_defaults_outside_ceiling"


@pytest.mark.asyncio
async def test_an_administrators_screen_save_of_the_preset_passes_the_whole_card_check() -> None:
    service, _, control = await _control()
    answer = await service.update_access(
        ADMIN, access_id=control.access_id, holder_subject=HOLDER,
        resource_grants={key: list(value) for key, value in control.resource_grants.items()},
        resource_operations={key: list(value) for key, value in control.resource_operations.items()},
        named_service_operations=control.named_service_operations.to_stored(), account_scope={},
        expected_card_revision=control.card_revision, expected_catalog_version=control.catalog_version,
        composition_mode="and", properties=_narrowed_defaults(dict(control.properties)), _screen_save=True)
    # Without a Card transaction coordinator the Save stops after the whole-Card check,
    # which is the step that refused the preset before.
    assert answer.get("error") != "managed_card_edit_fields_unsupported", answer


def _with_preset_defaults(control) -> dict:
    """The Control's properties with its preset (capability defaults) widened to the whole ceiling: a preset
    change inside the ceiling (the stored defaults allow less)."""
    edited = copy.deepcopy(dict(control.properties))
    edited[AGENT_CAPABILITY_DEFAULTS_PROPERTY] = copy.deepcopy(edited[AGENT_CAPABILITY_AUTHORITY_PROPERTY])
    return edited


async def _preset_save(service, user, control, properties):
    return await service.update_access(
        user, access_id=control.access_id, holder_subject=HOLDER,
        resource_grants={key: list(value) for key, value in control.resource_grants.items()},
        resource_operations={key: list(value) for key, value in control.resource_operations.items()},
        named_service_operations=control.named_service_operations.to_stored(), account_scope={},
        expected_card_revision=control.card_revision, expected_catalog_version=control.catalog_version,
        composition_mode="and", properties=properties, _screen_save=True, request_id="preset-save")


@pytest.mark.asyncio
async def test_an_owner_who_is_not_an_administrator_cannot_save_the_preset(tmp_path) -> None:
    """The preset is an administrator's: an ordinary owner's Save is refused and nothing changes."""
    from test_descriptor_agent_card_transaction import _current
    from test_descriptor_agent_consent import OWNER, _consent_world

    service, store, _decisions, _resident, control, _, _ = await _consent_world(tmp_path)
    assert _with_preset_defaults(control) != dict(control.properties)
    answer = await _preset_save(service, {"user_id": OWNER}, control, _with_preset_defaults(control))
    assert answer == {"ok": False, "error": "platform_admin_required", "status": 403}, answer
    after = await _current(store, control)
    assert after.card_revision == control.card_revision
    assert after.properties == control.properties


@pytest.mark.asyncio
async def test_an_administrators_preset_save_commits_the_preset_defaults(tmp_path) -> None:
    """Through the Card transaction: one new revision, the preset defaults stored, the ceiling unchanged."""
    from test_descriptor_agent_card_transaction import _current
    from test_descriptor_agent_consent import _consent_world

    service, store, _decisions, _resident, control, _, _ = await _consent_world(tmp_path)
    edited = _with_preset_defaults(control)
    assert edited != dict(control.properties)
    answer = await _preset_save(service, ADMIN, control, edited)
    assert answer.get("ok"), answer
    after = await _current(store, control)
    assert after.card_revision == control.card_revision + 1
    assert after.properties[AGENT_CAPABILITY_DEFAULTS_PROPERTY] == edited[AGENT_CAPABILITY_DEFAULTS_PROPERTY]
    assert after.properties[AGENT_CAPABILITY_AUTHORITY_PROPERTY] == control.properties[AGENT_CAPABILITY_AUTHORITY_PROPERTY]
