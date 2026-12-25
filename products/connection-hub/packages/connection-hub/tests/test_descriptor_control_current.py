"""Another application moves the catalog: the Hub keeps an agent's descriptor Control current.

| The Control                                        | After a catalog move                                  |
| no ``object.action`` parent, or administrator-saved | re-pinned: same authority, ``catalog_version = active`` |
| an ``object.action`` parent, descriptor defaults    | re-expanded: the new action joins both parts          |
| an entry the catalog removed                        | refused retryably (needs publication), not written    |

No path here asks the agent's application to publish.
"""

from __future__ import annotations

import asyncio
import copy
import dataclasses
from datetime import datetime, timedelta, timezone

import pytest

from connection_hub.delegated_credentials.agent_capability_policy import (
    AGENT_CAPABILITY_AUTHORITY_PROPERTY, AGENT_CAPABILITY_SELECTION_PROPERTY, CAPABILITY_ALLOWED_UNSELECTED,
)
from connection_hub.delegated_credentials.catalog.drift import DRIFT_CURRENT
from connection_hub.delegated_credentials.catalog.models import CatalogDocument
from connection_hub.delegated_credentials.descriptor_agent_card import DescriptorAgentCardRefused
from connection_hub.delegated_credentials.descriptor_control_current import (
    HUB_CATALOG_REPIN_PROVENANCE_KEY, NEEDS_PUBLICATION, drift_baseline_record, ensure_descriptor_control_current,
)
from test_agent_capability_control_sync import HOLDER, NAMED_RESOURCE, OWNER, _policy_with_named_operations, _service
from test_object_action_ceiling import LIST, PARENT, POST, _arguments, _sync

ARCHIVE = "object.action.archive_channel"
ADMIN = {"user_id": OWNER, "roles": ["kdcube:role:super-admin"]}


def _plain(value):
    if isinstance(value, dict) or hasattr(value, "items"):
        return {key: _plain(item) for key, item in value.items()}
    if isinstance(value, (list, tuple)):
        return [_plain(item) for item in value]
    return value


class _Catalogs:
    """The active catalog and every earlier version, as the registry keeps them."""

    def __init__(self, document) -> None:
        self.active = document
        self.versions = {document.version: document}

    async def resolve_active(self):
        return self.active

    async def resolve_version(self, version):
        return self.versions.get(version)

    def publish(self, document) -> str:
        self.versions[document.version] = document
        self.active = document
        return document.version


def _with_slack_operations(document, change) -> CatalogDocument:
    connections = _plain(document.connections)
    for resource in connections["delegated_credentials"]["oauth"]["resources"]:
        if resource.get("resource") == NAMED_RESOURCE:
            change(resource["named_services"]["namespaces"]["slack"]["tools"]["objects"]["operations"])
    return CatalogDocument.build(connections)


async def _catalogs(service) -> _Catalogs:
    catalogs = _Catalogs(await service._catalog_resolver.resolve_active())
    service._catalog_resolver = catalogs
    return catalogs


def _add_archive(operations) -> None:
    operations[ARCHIVE] = {"grants": ["named_services:use", "slack:post"]}


def _remove_post(operations) -> None:
    operations.pop(POST)


_MOVES = {"n": 0}


def _version_only(document) -> CatalogDocument:
    """Another application's deployment published a catalog that changes nothing for this agent."""
    _MOVES["n"] += 1
    later = datetime.now(timezone.utc) + timedelta(seconds=_MOVES["n"])
    return CatalogDocument.build(_plain(document.connections), created_at=later)


def _named(record) -> set[str]:
    return set(record.named_service_operations.operations.get(NAMED_RESOURCE, {}).get("slack", ()))


def _ceiling(record) -> set[str]:
    return set(record.properties[AGENT_CAPABILITY_AUTHORITY_PROPERTY]["capabilities"]["named_service_operations"])


async def _user_sync(service, *declared):
    return await service.user_sync_only({"user_id": OWNER}, **_arguments(*declared),
                                        selected_capabilities=_policy_with_named_operations(*declared))


@pytest.mark.asyncio
async def test_an_unrelated_catalog_move_repins_the_same_authority_with_its_provenance():
    service, persistence = _service(named_services=True)
    answer = await _sync(service, LIST, POST)
    control = persistence.records[answer["control_card"]["access_id"]][0]
    catalogs = await _catalogs(service)
    before_version = control.catalog_version
    active = catalogs.publish(_version_only(catalogs.active))

    current = await ensure_descriptor_control_current(service, control)

    assert current.catalog_version == active and current.card_revision == control.card_revision + 1
    assert persistence.records[control.access_id][0].card_revision == current.card_revision
    # Never widened, never pruned.
    assert (current.resource_grants, current.resource_operations, _named(current), _ceiling(current)) == (
        control.resource_grants, control.resource_operations, _named(control), _ceiling(control))
    marker = current.provenance[HUB_CATALOG_REPIN_PROVENANCE_KEY]
    assert marker == {"actor": "hub_catalog_repin", "from": before_version, "to": active, "expanded": [],
                      "revision": current.card_revision, "acknowledged_catalog_version": before_version}
    # Current already: nothing is written again.
    assert await ensure_descriptor_control_current(service, current) is current


@pytest.mark.asyncio
async def test_a_new_action_under_a_descriptor_parent_joins_both_parts_and_is_usable_at_once():
    service, persistence = _service(named_services=True)
    answer = await _sync(service, LIST, PARENT)
    control = persistence.records[answer["control_card"]["access_id"]][0]
    assert ARCHIVE not in _named(control)
    catalogs = await _catalogs(service)
    catalogs.publish(_with_slack_operations(catalogs.active, _add_archive))

    synced = await _user_sync(service, LIST, PARENT)  # no publication, no turn

    assert synced["ok"], synced
    current = persistence.records[control.access_id][0]
    assert ARCHIVE in _named(current) and f"slack/{ARCHIVE}" in _ceiling(current)
    assert "slack:post" in current.resource_grants[NAMED_RESOURCE]
    assert current.provenance[HUB_CATALOG_REPIN_PROVENANCE_KEY]["expanded"] == [f"slack/{ARCHIVE}"]
    # The picker shows it permitted; the user's earlier choice is not widened by itself.
    assert synced["states"]["named_service_operations"].get(f"slack/{ARCHIVE}") == CAPABILITY_ALLOWED_UNSELECTED
    # Usable at once: the owner selects it and the agent's own Card carries it, with no publication.
    resident = persistence.records[synced["card"]["access_id"]][0]
    chosen = await service.update_agent_capability_selection(
        {"user_id": OWNER}, access_id=resident.access_id,
        selected_capabilities=_policy_with_named_operations(LIST, PARENT, ARCHIVE),
        expected_card_revision=resident.card_revision)
    assert chosen["ok"], chosen
    resident = persistence.records[resident.access_id][0]
    selection = resident.properties[AGENT_CAPABILITY_SELECTION_PROPERTY]["capabilities"]
    assert f"slack/{ARCHIVE}" in selection["named_service_operations"]
    assert persistence.records[control.access_id][0].card_revision == current.card_revision


@pytest.mark.asyncio
async def test_an_administrators_list_is_repinned_only_and_drift_still_shows_the_addition():
    service, persistence = _service(named_services=True)
    answer = await _sync(service, LIST, PARENT)
    control = persistence.records[answer["control_card"]["access_id"]][0]
    saved = await service.update_access(
        ADMIN, access_id=control.access_id, holder_subject=HOLDER,
        resource_grants={key: list(value) for key, value in control.resource_grants.items()},
        resource_operations={key: list(value) for key, value in control.resource_operations.items()},
        named_service_operations=control.named_service_operations.to_stored(), account_scope={},
        expected_card_revision=control.card_revision, expected_catalog_version=control.catalog_version,
        composition_mode="and", properties=control.properties)
    assert saved["ok"], saved
    edited = persistence.records[control.access_id][0]
    acknowledged = edited.catalog_version
    catalogs = await _catalogs(service)
    catalogs.publish(_with_slack_operations(catalogs.active, _add_archive))

    current = await ensure_descriptor_control_current(service, edited)
    assert current.catalog_version == catalogs.active.version
    assert ARCHIVE not in _named(current) and f"slack/{ARCHIVE}" not in _ceiling(current)

    # A second, unrelated move re-pins again; the baseline stays where the administrator left it.
    catalogs.publish(_version_only(catalogs.active))
    again = await ensure_descriptor_control_current(service, current)
    assert again.card_revision == current.card_revision + 1
    assert drift_baseline_record(again).catalog_version == acknowledged
    drift = (await service._catalog_drift([again]))[again.access_id]
    assert drift["status"] != DRIFT_CURRENT, drift


@pytest.mark.asyncio
async def test_a_removed_action_is_refused_retryably_and_the_control_is_not_written():
    service, persistence = _service(named_services=True)
    answer = await _sync(service, LIST, POST)
    control = persistence.records[answer["control_card"]["access_id"]][0]
    catalogs = await _catalogs(service)
    catalogs.publish(_with_slack_operations(catalogs.active, _remove_post))

    with pytest.raises(DescriptorAgentCardRefused) as refused:
        await ensure_descriptor_control_current(service, control)
    assert refused.value.reason == NEEDS_PUBLICATION and refused.value.retryable
    assert persistence.records[control.access_id][0] == control
    # A user's sync keeps asking the application to publish, as before.
    stale = await _user_sync(service, LIST, POST)
    assert stale["ok"] is False and stale["error"] == "agent_descriptor_control_not_current"
    assert persistence.records[control.access_id][0] == control


@pytest.mark.asyncio
async def test_a_removed_action_under_a_parent_is_refused_too():
    service, persistence = _service(named_services=True)
    answer = await _sync(service, LIST, PARENT)
    control = persistence.records[answer["control_card"]["access_id"]][0]
    catalogs = await _catalogs(service)
    catalogs.publish(_with_slack_operations(catalogs.active, _remove_post))

    with pytest.raises(DescriptorAgentCardRefused) as refused:
        await ensure_descriptor_control_current(service, control)
    assert refused.value.reason == NEEDS_PUBLICATION
    assert persistence.records[control.access_id][0] == control


@pytest.mark.asyncio
async def test_two_concurrent_ensures_write_one_revision():
    service, persistence = _service(named_services=True)
    answer = await _sync(service, LIST, PARENT)
    control = persistence.records[answer["control_card"]["access_id"]][0]
    catalogs = await _catalogs(service)
    catalogs.publish(_with_slack_operations(catalogs.active, _add_archive))

    first, second = await asyncio.gather(ensure_descriptor_control_current(service, control),
                                         ensure_descriptor_control_current(service, control))

    stored = persistence.records[control.access_id][0]
    assert stored.card_revision == control.card_revision + 1
    assert first.card_revision == second.card_revision == stored.card_revision


@pytest.mark.asyncio
async def test_a_catalog_that_moves_again_during_the_write_refuses_retryably():
    service, persistence = _service(named_services=True)
    answer = await _sync(service, LIST, POST)
    control = persistence.records[answer["control_card"]["access_id"]][0]
    catalogs = await _catalogs(service)
    catalogs.publish(_version_only(catalogs.active))
    moved = _with_slack_operations(catalogs.active, _add_archive)
    reads = {"n": 0}
    resolve = catalogs.resolve_active

    async def moving():
        reads["n"] += 1
        return moved if reads["n"] > 1 else await resolve()

    catalogs.resolve_active = moving
    with pytest.raises(DescriptorAgentCardRefused) as refused:
        await ensure_descriptor_control_current(service, control)
    assert refused.value.reason == "agent_capability_catalog_revision_conflict" and refused.value.retryable
    assert persistence.records[control.access_id][0] == control


@pytest.mark.asyncio
async def test_opening_the_control_editor_shows_the_new_action_at_once():
    service, persistence = _service(named_services=True)
    answer = await _sync(service, LIST, PARENT)
    control = persistence.records[answer["control_card"]["access_id"]][0]
    catalogs = await _catalogs(service)
    catalogs.publish(_with_slack_operations(catalogs.active, _add_archive))

    opened = await service.control_card_get(ADMIN, control_id=control.access_id, holder_subject=HOLDER)

    assert opened["ok"] is not False, opened
    stored = persistence.records[control.access_id][0]
    assert ARCHIVE in _named(stored) and stored.catalog_version == catalogs.active.version
    assert opened["access"]["card_revision"] == stored.card_revision


@pytest.mark.asyncio
async def test_a_later_publication_ends_the_repin_baseline():
    service, persistence = _service(named_services=True)
    answer = await _sync(service, LIST, POST)
    control = persistence.records[answer["control_card"]["access_id"]][0]
    catalogs = await _catalogs(service)
    catalogs.publish(_version_only(catalogs.active))
    repinned = await ensure_descriptor_control_current(service, control)
    assert drift_baseline_record(repinned).catalog_version == control.catalog_version

    # Any later writer advances the revision; the re-pin's record no longer applies.
    later = dataclasses.replace(repinned, card_revision=repinned.card_revision + 1,
                                provenance=copy.deepcopy(repinned.provenance))
    assert drift_baseline_record(later) is later


@pytest.mark.asyncio
async def test_the_owners_save_after_a_catalog_move_passes_with_no_turn(tmp_path):
    """The owner's Save in a transactional Hub: the Control is re-pinned first, in its own decision."""
    from test_descriptor_agent_card_transaction import _current
    from test_descriptor_agent_consent import READ as CONSENT_READ, POST as CONSENT_POST, _consent_world

    service, store, decisions, resident, control, _, catalog_store = await _consent_world(tmp_path)
    catalogs = await _catalogs(service)
    active = catalogs.publish(_version_only(catalogs.active))
    await catalog_store.write_version(catalogs.active)  # the other application's deployment
    await catalog_store.publish_active(catalogs.active)

    answer = await service.update_access(
        ADMIN, access_id=resident.access_id,
        resource_grants={NAMED_RESOURCE: ["named_services:use", "slack:read", "slack:post"]},
        resource_operations={NAMED_RESOURCE: []},
        named_service_operations={NAMED_RESOURCE: {"slack": [CONSENT_READ, CONSENT_POST]}},
        # The owner's editor loaded the active catalog.
        expected_card_revision=resident.card_revision, expected_catalog_version=active,
        invocation_modes={}, _screen_save=True, request_id="owner-save-after-catalog-move")

    assert answer["ok"], answer
    repinned = await _current(store, control)
    assert repinned.catalog_version == active and repinned.card_revision == control.card_revision + 1
    assert repinned.provenance[HUB_CATALOG_REPIN_PROVENANCE_KEY]["to"] == active
    saved = await _current(store, resident)
    assert saved.control_card.control_revision == repinned.card_revision
    assert decisions.decisions == ["committed", "committed"]  # the re-pin, then the owner's Save
