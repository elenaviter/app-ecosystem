"""Two classes of authority on a hosted (descriptor) Agent Card.

Application capability (named services, tools, models, skills) is bounded by
the application's descriptor Control. User-owned resources (an exact custom MCP
connector ``urn:connection-hub:remote-mcp:<id>``, connected provider accounts)
are bounded by the descriptor's resource-family ceiling and its on/off switch,
and only the user's own Card grants them; a Control never contributes one.

The discovery container ("My MCP connectors", a selection route) only lists the
owner's connectors for the editor and is never Card authority, and an
application's descriptor Control takes no connected accounts.
"""

from __future__ import annotations

import dataclasses

import pytest

from connection_hub.delegated_credentials.agent_capability_policy import (
    AGENT_CAPABILITY_AUTHORITY_PROPERTY,
    AGENT_CAPABILITY_METADATA_PROPERTY,
    AGENT_CAPABILITY_METADATA_SCHEMA,
    AGENT_CAPABILITY_POLICY_SCHEMA,
    AGENT_CAPABILITY_SELECTION_PROPERTY,
    AgentCapabilityPolicy,
)
from connection_hub.delegated_credentials.automation_access import (
    AutomationAccessService,
    card_authority_from_record,
)
from connection_hub.delegated_credentials.catalog.models import CatalogDocument
from connection_hub.delegated_credentials.controls.effective import effective_card_authority
from connection_hub.delegated_credentials.controls.snapshot import materialize_control_snapshot
from connection_hub.delegated_credentials.descriptor_agent_card import (
    DescriptorAgentCardRefused,
    validate_descriptor_agent_additions,
)
from connection_hub.delegated_credentials.oauth.config import oauth_delegated_config_from_connections
from connection_hub.remote_mcp import EXTERNAL_MCP_GRANT, RemoteMCPConnector, RemoteMCPDiscovery, remote_mcp_resource_rows
from test_agent_capability_control_sync import (
    AGENT,
    APPLICATION,
    HOLDER,
    NAMED_RESOURCE,
    OWNER,
    RESOURCE,
    _GrantStore,
    _Persistence,
    publish_then_sync,
)
from test_descriptor_agent_card_transaction import _current, _world

ROUTE = "*/api/integrations/bundles/*/*/connection-hub@1-0/public/mcp/remote_mcp_proxy*"
CONNECTOR_ID = "mcp_0123456789abcdef01234567"
CONNECTOR = f"urn:connection-hub:remote-mcp:{CONNECTOR_ID}"
FAMILY = "user_external_mcp"
READ = "object.list"
ADMIN = {"user_id": OWNER, "roles": ["kdcube:role:super-admin"]}


def _connector() -> RemoteMCPConnector:
    discovery = RemoteMCPDiscovery.build(
        connector_id=CONNECTOR_ID,
        tools=[{"name": "records.search", "description": "Search records", "input_schema": {"type": "object"}}],
    )
    return RemoteMCPConnector(
        connector_id=CONNECTOR_ID, owner_subject=OWNER, label="Records", endpoint="https://mcp.example.test/mcp",
        transport="streamable-http", resource=CONNECTOR, revision=1, state="active", credential_mode="none",
        tools=discovery.tools, descriptor_digest=discovery.descriptor_digest, descriptor_revision=1,
        descriptor_state="accepted", created_at=1, updated_at=1, last_checked_at=1,
    )


def _policy(*, families: bool) -> dict:
    return {
        "schema": AGENT_CAPABILITY_POLICY_SCHEMA,
        "resource": RESOURCE,
        "capabilities": {
            "named_services": ["slack"],
            "named_service_operations": [f"slack/{READ}"],
            **({"resource_families": [FAMILY]} if families else {}),
        },
    }


def _metadata() -> dict:
    return {
        "schema": AGENT_CAPABILITY_METADATA_SCHEMA,
        "resource": RESOURCE,
        "entries": {"resource_families": {FAMILY: {
            "title": "My MCP connectors",
            "resource_patterns": ["urn:connection-hub:remote-mcp:*"],
            "allowed_tools": ["*"],
            "max_resources": 8,
            "max_tools_per_resource": 64,
        }}},
    }


def _service() -> tuple[AutomationAccessService, _Persistence]:
    """A deployment that declares the user's MCP family and serves its discovery container."""
    resources = [
        {
            "resource": NAMED_RESOURCE, "label": "Named services",
            "grants": ["named_services:use", "slack:read"],
            "named_services": {"namespaces": {"slack": {"tools": {"objects": {
                "grants": ["named_services:use"],
                "operations": {READ: {"grants": ["named_services:use", "slack:read"]}},
            }}}}},
            "tools": [{"name": "named_services_call", "grants": ["named_services:use"]}],
        },
        {
            "resource": ROUTE, "label": "My MCP connectors", "identity_scope": "grantor",
            "grants": [EXTERNAL_MCP_GRANT], "resource_selection": True,
        },
    ]
    grants = sorted({grant for resource in resources for grant in resource["grants"]})
    document = CatalogDocument.build({"delegated_credentials": {"oauth": {
        "enabled": True,
        "capabilities": [{"grant": grant, "label": grant, "delegable_roles": ["kdcube:role:registered"]}
                         for grant in grants],
        "resources": resources,
    }}})

    class _Resolver:
        async def resolve_active(self):
            return document

    async def overlay(owner_subject: str):
        return remote_mcp_resource_rows([_connector()]) if owner_subject == OWNER else []

    persistence, grant_store = _Persistence(), _GrantStore()

    async def _mint(_subject, _grants, **kwargs):
        number = len(grant_store.bindings) + 1
        return {"access_token": f"resident-token-{number}", "expires_in": kwargs["ttl_seconds"],
                "session_id": f"resident-session-{number}"}

    service = AutomationAccessService(
        redis=None, tenant="tenant-a", project="project-a",
        config=oauth_delegated_config_from_connections(document.connections), grant_store=grant_store,
        authority=object(), minter=_mint, catalog_resolver=_Resolver(), card_persistence=persistence,
        resource_overlay_provider=overlay,
    )
    publish_then_sync(service)
    return service, persistence


async def _hosted_agent_world(tmp_path):
    service, persistence = _service()
    synced = await service.sync_agent_capability_control(
        {"user_id": OWNER}, application=APPLICATION, agent_id=AGENT, descriptor_revision="descriptor-r1",
        descriptor_payload={"revision": "descriptor-r1"},
        capability_authority=_policy(families=True), capability_metadata=_metadata(),
        selected_capabilities=_policy(families=True),
        resource_grants={NAMED_RESOURCE: ["named_services:use", "slack:read"]},
        resource_operations={NAMED_RESOURCE: ["named_services_call"]},
        named_service_operations={NAMED_RESOURCE: {"slack": [READ]}},
        selected_resource_grants={NAMED_RESOURCE: ["named_services:use", "slack:read"]},
        selected_resource_operations={NAMED_RESOURCE: ["named_services_call"]},
        selected_named_service_operations={NAMED_RESOURCE: {"slack": [READ]}},
    )
    assert synced["ok"], synced
    resident = persistence.records[synced["card"]["access_id"]][0]
    control = persistence.records[synced["control_card"]["access_id"]][0]
    assert CONNECTOR not in control.resource_grants and ROUTE not in control.resource_grants
    return await _world(tmp_path, pair=(service, resident, control))


@pytest.mark.asyncio
async def test_a_hosted_agent_save_selecting_a_family_connector_succeeds_and_stores_no_route(tmp_path):
    service, store, decisions, resident, control, _, _ = await _hosted_agent_world(tmp_path)

    # What the editor sent before the fix: the connector AND its discovery container.
    answer = await service.update_access(
        {"user_id": OWNER, "roles": ["kdcube:role:registered"]}, access_id=resident.access_id,
        resource_grants={**{key: list(value) for key, value in resident.resource_grants.items()},
                         ROUTE: [EXTERNAL_MCP_GRANT], CONNECTOR: [EXTERNAL_MCP_GRANT]},
        resource_operations={**{key: list(value) for key, value in resident.resource_operations.items()},
                             ROUTE: [], CONNECTOR: ["records.search"]},
        expected_card_revision=resident.card_revision, expected_catalog_version=resident.catalog_version,
        _keep_grants=True,  # the owner's Save (delegated_access_update) passes it
    )

    assert answer["ok"], answer
    # Decided in the descriptor Card transaction, where the Control check runs.
    assert decisions.decisions == ["committed"] and service._persistence.direct == []
    saved = await _current(store, resident)
    assert saved.card_revision == resident.card_revision + 1
    assert saved.resource_grants[CONNECTOR] == (EXTERNAL_MCP_GRANT,)
    assert saved.resource_operations[CONNECTOR] == ("records.search",)
    assert not any("remote_mcp_proxy" in resource for resource in saved.resource_grants)
    assert not any("remote_mcp_proxy" in resource for resource in saved.resource_operations)
    # The Control is reserved, never written, and admits no route or connector.
    current_control = await _current(store, control)
    assert current_control == control
    assert ROUTE not in current_control.resource_grants and CONNECTOR not in current_control.resource_grants
    # The connector is effective through the family, not through the Control.
    effective = effective_card_authority(card_authority_from_record(saved), card_authority_from_record(control))
    assert effective.resource_grants[CONNECTOR] == (EXTERNAL_MCP_GRANT,)
    assert effective.resource_operations[CONNECTOR] == ("records.search",)


def _family_switch(control, *, on: bool):
    """The descriptor Control with the user's MCP family in its ceiling (on) or not (off)."""
    properties = dict(control.properties)
    properties[AGENT_CAPABILITY_AUTHORITY_PROPERTY] = _policy(families=on)
    return materialize_control_snapshot(
        dataclasses.replace(control, properties=properties, card_revision=control.card_revision + 1),
        basis_catalog_version=control.catalog_version, origin="agent_descriptor",
    )


def _bound(card, control):
    return dataclasses.replace(card, control_card=dataclasses.replace(
        card.control_card, control_revision=control.card_revision))


@pytest.mark.asyncio
async def test_user_owned_connectors_are_bounded_by_the_family_never_by_the_control_grant_list():
    service, persistence = _service()
    synced = await service.sync_agent_capability_control(
        {"user_id": OWNER}, application=APPLICATION, agent_id=AGENT, descriptor_revision="descriptor-r1",
        descriptor_payload={"revision": "descriptor-r1"},
        capability_authority=_policy(families=True), capability_metadata=_metadata(),
        selected_capabilities=_policy(families=True),
        resource_grants={NAMED_RESOURCE: ["named_services:use", "slack:read"]},
        named_service_operations={NAMED_RESOURCE: {"slack": [READ]}},
    )
    assert synced["ok"], synced
    resident = card_authority_from_record(persistence.records[synced["card"]["access_id"]][0])
    control = card_authority_from_record(persistence.records[synced["control_card"]["access_id"]][0])
    original = resident
    candidate = dataclasses.replace(
        resident,
        resource_grants={**resident.resource_grants, CONNECTOR: (EXTERNAL_MCP_GRANT,)},
        resource_operations={**resident.resource_operations, CONNECTOR: ("records.search",)},
    )

    # Family on: the exact connector the Control does not list is admitted by the family.
    validate_descriptor_agent_additions(original, candidate, control)

    # Family off: the same connector is outside, by the family's switch.
    off = _family_switch(control, on=False)
    with pytest.raises(DescriptorAgentCardRefused) as refused:
        validate_descriptor_agent_additions(_bound(original, off), _bound(candidate, off), off)
    assert refused.value.reason == "agent_capability_selection_outside_control"
    assert {"resource": CONNECTOR, "grant": EXTERNAL_MCP_GRANT} in refused.value.outside

    # A Control that lists the connector never contributes it: with the family
    # off it stays outside, and with the family on the family bounds its tools.
    listing = dataclasses.replace(
        off, resource_grants={**off.resource_grants, CONNECTOR: (EXTERNAL_MCP_GRANT,)},
        resource_operations={**off.resource_operations, CONNECTOR: ("records.search",)})
    listing = materialize_control_snapshot(listing, basis_catalog_version=off.catalog_version,
                                           origin="agent_descriptor")
    with pytest.raises(DescriptorAgentCardRefused):
        validate_descriptor_agent_additions(_bound(original, listing), _bound(candidate, listing), listing)
    assert CONNECTOR not in effective_card_authority(_bound(candidate, listing), listing).resource_grants


@pytest.mark.asyncio
async def test_the_family_switch_gates_a_held_connector_without_deleting_it_and_on_returns_it():
    service, persistence = _service()
    synced = await service.sync_agent_capability_control(
        {"user_id": OWNER}, application=APPLICATION, agent_id=AGENT, descriptor_revision="descriptor-r1",
        descriptor_payload={"revision": "descriptor-r1"},
        capability_authority=_policy(families=True), capability_metadata=_metadata(),
        selected_capabilities=_policy(families=True),
        resource_grants={NAMED_RESOURCE: ["named_services:use", "slack:read"]},
        named_service_operations={NAMED_RESOURCE: {"slack": [READ]}},
    )
    assert synced["ok"], synced
    control = card_authority_from_record(persistence.records[synced["control_card"]["access_id"]][0])
    card = card_authority_from_record(persistence.records[synced["card"]["access_id"]][0])
    card = dataclasses.replace(
        card,
        resource_grants={**card.resource_grants, CONNECTOR: (EXTERNAL_MCP_GRANT,)},
        resource_operations={**card.resource_operations, CONNECTOR: ("records.search",)},
    )

    off = _family_switch(control, on=False)
    gated = effective_card_authority(_bound(card, off), off)
    assert CONNECTOR not in gated.resource_grants
    # The Card itself still holds the connector: off gates, it never deletes.
    assert card.resource_grants[CONNECTOR] == (EXTERNAL_MCP_GRANT,)

    on = _family_switch(off, on=True)
    restored = effective_card_authority(_bound(card, on), on)
    assert restored.resource_grants[CONNECTOR] == (EXTERNAL_MCP_GRANT,)
    assert restored.resource_operations[CONNECTOR] == ("records.search",)

    # The Agent Card's own family choice is the other half of the switch.
    selection = dict(card.properties)
    selection[AGENT_CAPABILITY_SELECTION_PROPERTY] = _policy(families=False)
    unselected = dataclasses.replace(card, properties=selection)
    assert CONNECTOR not in effective_card_authority(_bound(unselected, on), on).resource_grants
    assert AgentCapabilityPolicy.from_property(on.properties[AGENT_CAPABILITY_AUTHORITY_PROPERTY]).capabilities[
        "resource_families"] == (FAMILY,)


@pytest.mark.asyncio
async def test_a_descriptor_control_save_with_connected_accounts_is_refused():
    service, persistence = _service()
    published = await service.publish_agent_descriptor_control(
        {"bundle_id": APPLICATION}, application=APPLICATION, agent_id=AGENT, descriptor_revision="descriptor-r1",
        descriptor_payload={"revision": "descriptor-r1"},
        capability_authority=_policy(families=True), capability_metadata=_metadata(),
        selected_capabilities=_policy(families=True),
        resource_grants={NAMED_RESOURCE: ["named_services:use", "slack:read"]},
        named_service_operations={NAMED_RESOURCE: {"slack": [READ]}},
    )
    assert published["ok"], published
    control = persistence.records[published["control_card"]["access_id"]][0]
    save = dict(
        access_id=control.access_id, holder_subject=HOLDER,
        resource_grants={NAMED_RESOURCE: ["named_services:use", "slack:read"]}, resource_operations={},
        named_service_operations={NAMED_RESOURCE: {"slack": [READ]}},
        expected_card_revision=control.card_revision, expected_catalog_version=control.catalog_version,
        composition_mode="and", properties=control.properties,
    )

    refused = await service.update_access(ADMIN, account_scope={"slack": {"workspace-1": ["slack:read"]}}, **save)

    assert refused["ok"] is False
    assert refused["error"] == "agent_descriptor_control_account_scope_not_allowed"
    assert refused["status"] == 400
    assert persistence.records[control.access_id][0] == control
    # Without accounts the same Save is accepted.
    accepted = await service.update_access(ADMIN, account_scope={}, **save)
    assert accepted["ok"], accepted
    assert persistence.records[control.access_id][0].account_scope == {}


def test_the_hubs_one_connector_predicate_covers_every_family_kind():
    from connection_hub.delegated_credentials.controls.project_mcp_family import FAMILY_KINDS
    from connection_hub.delegated_credentials.user_owned_resources import (
        USER_CONNECTOR_PREDICATES, is_user_connector_resource,
    )

    assert {predicate for _prefix, predicate, _property in FAMILY_KINDS.values()} == set(USER_CONNECTOR_PREDICATES)
    assert is_user_connector_resource(CONNECTOR)
    assert is_user_connector_resource("urn:connection-hub:remote-a2a:a2a_0123456789abcdef01234567")
    assert not is_user_connector_resource(ROUTE) and not is_user_connector_resource(NAMED_RESOURCE)
