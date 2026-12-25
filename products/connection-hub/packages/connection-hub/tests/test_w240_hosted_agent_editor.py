"""What a hosted agent's Agent Card editor is told about the user's own connectors (W240).

A user-owned connector is bounded by the descriptor's resource family, never by
the Control's grant list (delegated-cards.md, "Two classes of authority"). The
editor therefore needs three facts from the Hub:

- whether the descriptor's ``user_external_mcp`` family admits the Card's own
  connectors on this chain (``external_mcp_family`` on the linked Control), so a
  connector's tools are not shown as kept inactive by the Control;
- that a new conversation keeps every connector the Card grants, whatever the
  Card's defaults hold, so the editor can seed connectors from the grants;
- who narrowed a choice the Card lost: an administrator's list, or the app's own
  descriptor no longer offering it.
"""

from __future__ import annotations

import dataclasses

import pytest

from connection_hub.delegated_credentials.agent_capability_policy import (
    AGENT_CAPABILITY_AUTHORITY_PROPERTY,
    AGENT_CAPABILITY_METADATA_PROPERTY,
    AGENT_CAPABILITY_SELECTION_PROPERTY,
)
from connection_hub.delegated_credentials.agent_capability_control import AGENT_DESCRIPTOR_CARD_EDIT_PROVENANCE_KEY
from connection_hub.delegated_credentials.automation_access import (
    _outside_control,
    card_authority_from_record,
    record_from_card,
)
from connection_hub.delegated_credentials.controls.effective import (
    descriptor_external_mcp_switch,
    descriptor_family_switch,
    effective_card_authority,
)
from connection_hub.delegated_credentials.slices.guard import card_default_selection, narrow_by_selection
from connection_hub.remote_mcp import EXTERNAL_MCP_GRANT
from test_descriptor_agent_card_transaction import _current
from test_hosted_agent_user_owned_resources import (
    ADMIN,
    CONNECTOR,
    FAMILY,
    NAMED_RESOURCE,
    OWNER,
    READ,
    _bound,
    _family_switch,
    _hosted_agent_world,
    _policy,
)

REGISTERED = {"user_id": OWNER, "roles": ["kdcube:role:registered"]}


async def _saved_with_connector(tmp_path):
    """The owner's Save that adds the connector, as the editor sends it."""
    service, store, decisions, resident, control, card_service, catalog = await _hosted_agent_world(tmp_path)
    answer = await service.update_access(
        REGISTERED, access_id=resident.access_id,
        resource_grants={**{key: list(value) for key, value in resident.resource_grants.items()},
                         CONNECTOR: [EXTERNAL_MCP_GRANT]},
        resource_operations={**{key: list(value) for key, value in resident.resource_operations.items()},
                             CONNECTOR: ["records.search"]},
        expected_card_revision=resident.card_revision, expected_catalog_version=resident.catalog_version,
        _keep_grants=True,
    )
    assert answer["ok"], answer
    return service, store, await _current(store, resident), control


def _selection(card, *, families: bool):
    properties = dict(card.properties)
    properties[AGENT_CAPABILITY_SELECTION_PROPERTY] = _policy(families=families)
    return dataclasses.replace(card, properties=properties)


@pytest.mark.asyncio
async def test_the_descriptor_family_decides_the_cards_own_connectors(tmp_path):
    _service, _store, saved, control = await _saved_with_connector(tmp_path)
    card, ceiling = card_authority_from_record(saved), card_authority_from_record(control)

    # On: declared, in the Control's ceiling and in the Card's own selection.
    assert descriptor_family_switch(card, ceiling, FAMILY) == "on"
    assert descriptor_external_mcp_switch(card, ceiling) == "on"  # the family the editor reads
    assert CONNECTOR in effective_card_authority(card, ceiling).resource_grants

    # Off when the Control's ceiling drops the family ...
    off = _family_switch(ceiling, on=False)
    assert descriptor_family_switch(_bound(card, off), off, FAMILY) == "off"
    assert CONNECTOR not in effective_card_authority(_bound(card, off), off).resource_grants

    # ... or when the Card's own selection does: the verdict follows composition exactly.
    unselected = _selection(card, families=False)
    assert descriptor_family_switch(unselected, ceiling, FAMILY) == "off"
    assert CONNECTOR not in effective_card_authority(unselected, ceiling).resource_grants

    # Not a descriptor Control: the switch says nothing, and the Control's list applies.
    plain = dataclasses.replace(ceiling, properties={})
    assert descriptor_family_switch(card, plain, FAMILY) == ""


@pytest.mark.asyncio
async def test_the_linked_control_tells_the_editor_the_family_admits_the_connector(tmp_path):
    service, _store, saved, control = await _saved_with_connector(tmp_path)

    view = await service._effective_control_view(saved)

    assert view["state"] == "active"
    # The editor's controlKeepsCallerOperation follows this instead of the Control's
    # grant list, which never holds a connector: the connector's tools are in force.
    assert view["external_mcp_family"] == "on"
    assert CONNECTOR not in view["control_authority"]["resource_grants"]
    assert view["authority"]["resource_operations"][CONNECTOR] == ["records.search"]


@pytest.mark.asyncio
async def test_a_new_conversation_keeps_a_granted_connector_whatever_the_defaults_hold(tmp_path):
    _service, _store, saved, control = await _saved_with_connector(tmp_path)
    card, ceiling = card_authority_from_record(saved), card_authority_from_record(control)
    defaults = card_default_selection(card)
    assert defaults is not None

    # Even defaults that never name the connector (every Card saved before W240)
    # leave it in force: the guard keeps a family resource's own grants. So the
    # editor seeds connectors from the Card's grants, and a reopened editor shows
    # what a new conversation actually gets.
    without = {key: ({resource: value for resource, value in rows.items() if resource != CONNECTOR}
                     if isinstance(rows, dict) else rows)
               for key, rows in defaults.items()}
    narrowed = narrow_by_selection(effective_card_authority(card, ceiling), ceiling, without)
    assert narrowed.resource_grants[CONNECTOR] == (EXTERNAL_MCP_GRANT,)
    assert narrowed.resource_operations[CONNECTOR] == ("records.search",)


@pytest.mark.asyncio
async def test_a_choice_the_app_withdrew_is_not_called_an_administrators(tmp_path):
    _service, _store, saved, control = await _saved_with_connector(tmp_path)
    edited = dataclasses.replace(control, provenance={**dict(control.provenance or {}),
                                                      AGENT_DESCRIPTOR_CARD_EDIT_PROVENANCE_KEY: True})

    card = card_authority_from_record(saved)

    def outside_of(control_record):
        ceiling = card_authority_from_record(control_record)
        effective = record_from_card(effective_card_authority(_bound(card, ceiling), ceiling))
        return _outside_control(saved, effective, control_record)

    # An administrator switches the family off: the descriptor still declares it.
    switched_off = record_from_card(_family_switch(card_authority_from_record(edited), on=False))
    outside = outside_of(switched_off)
    assert CONNECTOR in outside["claims"]
    assert outside["by"] == "administrator"

    # The app's next publication drops the family: it replaces the descriptor-owned
    # declaration too, so the same lost connector is the app's.
    properties = dict(switched_off.properties)
    metadata = dict(properties[AGENT_CAPABILITY_METADATA_PROPERTY])
    metadata["entries"] = {**metadata["entries"], "resource_families": {}}
    properties[AGENT_CAPABILITY_METADATA_PROPERTY] = metadata
    withdrawn = dataclasses.replace(switched_off, properties=properties)
    outside = outside_of(withdrawn)
    assert CONNECTOR in outside["claims"]
    assert outside["by"] == "descriptor"

    # An administrator's list that drops an operation the descriptor still offers is the administrator's.
    narrowed = dataclasses.replace(
        edited, named_service_operations=dataclasses.replace(
            edited.named_service_operations, operations={NAMED_RESOURCE: {"slack": ()}}))
    effective = record_from_card(effective_card_authority(card, card_authority_from_record(narrowed)))
    outside = _outside_control(saved, effective, narrowed)
    assert outside["named_service_operations"] == {NAMED_RESOURCE: {"slack": [READ]}}
    assert outside["by"] == "administrator"
    assert dict(narrowed.properties)[AGENT_CAPABILITY_AUTHORITY_PROPERTY]["capabilities"]["named_service_operations"] == [
        f"slack/{READ}"]


@pytest.mark.asyncio
async def test_an_administrators_control_change_leaves_the_owners_save_open(tmp_path):
    service, store, saved, control = await _saved_with_connector(tmp_path)
    admin = await service.update_access(
        ADMIN, access_id=control.access_id, holder_subject=control.grantor_subject,
        resource_grants={key: list(value) for key, value in control.resource_grants.items()},
        resource_operations={key: list(value) for key, value in control.resource_operations.items()},
        named_service_operations=control.named_service_operations.to_stored(),
        expected_card_revision=control.card_revision, expected_catalog_version=control.catalog_version,
        composition_mode="and", properties=control.properties, account_scope={}, label="Administrator's edit")
    assert admin["ok"], admin
    assert saved.control_card.control_revision < (await _current(store, control)).card_revision

    # No agent message in between: the owner's Save pins the Card to the live Control.
    answer = await service.update_access(
        REGISTERED, access_id=saved.access_id,
        resource_grants={key: list(value) for key, value in saved.resource_grants.items()},
        resource_operations={key: list(value) for key, value in saved.resource_operations.items()},
        expected_card_revision=saved.card_revision, expected_catalog_version=saved.catalog_version,
        _keep_grants=True,
    )
    assert answer["ok"], answer
    current = await _current(store, saved)
    assert current.control_card.control_revision == (await _current(store, control)).card_revision
    assert current.resource_grants[CONNECTOR] == (EXTERNAL_MCP_GRANT,)
