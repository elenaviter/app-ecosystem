# SPDX-License-Identifier: MIT
# Copyright (c) 2026 Elena Viter

"""Keep an agent's shared descriptor Control current when another application moves the catalog.

A descriptor Control is pinned to the catalog version it was written under.
Any application's deployment that changes the catalog's content moves the
active version without touching this agent's descriptor. Before this helper,
every path that reads the Control then refused it until the agent's own
application published again (usually on the agent's next turn).

The Hub is the Control's third writer (after the application's publication
and the platform administrator's Save). Before any Card key, a reader of the
Control calls :func:`ensure_descriptor_control_current`, which:

- returns the Control as it is when its catalog version is the active one;
- **re-pins** it when it holds no ``object.action`` parent, or when an
  administrator saved it (an explicit list): the same authority, validated
  strictly under the active catalog, written as a new revision under
  ``catalog_version = active``. Nothing is widened or pruned;
- **re-expands** it when its ceiling holds an ``object.action`` parent and no
  administrator saved it: every action the active catalog now offers under
  that namespace joins the standard part (with the door grants and bridge
  operations the catalog names, exactly as a publication resolves them) and
  the capability ceiling, both in one revision;
- otherwise refuses with the retryable ``agent_descriptor_control_needs_publication``
  and leaves the Control untouched: an action or entry the Control holds was
  removed, the namespace no longer resolves to one resource, an issuer or a
  caller writer governs the Control, or its stored ceiling is unreadable.
  Only the application's publication (or a platform administrator's Save)
  writes such a Control; enforcement still clamps against the active catalog
  meanwhile.

Every re-pin and re-expansion records ``hub_catalog_repin`` provenance. Drift
reads that record and keeps its baseline at the last revision a person or the
application wrote, so an addition under an administrator's list stays shown
as newly available after any number of re-pins.
"""

from __future__ import annotations

import copy
import dataclasses
import logging
from typing import Any, Mapping
from urllib.parse import unquote

from connection_hub.delegated_credentials.agent_capability_control import (
    AGENT_DESCRIPTOR_CARD_EDIT_PROVENANCE_KEY,
    AGENT_DESCRIPTOR_ISSUER_KIND,
)
from connection_hub.delegated_credentials.agent_capability_policy import (
    AGENT_CAPABILITY_AUTHORITY_PROPERTY,
    AgentCapabilityPolicy,
    AgentCapabilityPolicyError,
)
from connection_hub.delegated_credentials.catalog.reservations import catalog_version_digest
from connection_hub.delegated_credentials.controls.descriptor_publication import card_key_held
from connection_hub.delegated_credentials.controls.snapshot import CONTROL_SNAPSHOT_PROPERTY
from connection_hub.delegated_credentials.descriptor_agent_card import DescriptorAgentCardRefused
from connection_hub.delegated_credentials.named_service_policy import configured_named_service_operations

LOGGER = logging.getLogger(__name__)

HUB_CATALOG_REPIN_PROVENANCE_KEY = "hub_catalog_repin"
HUB_CATALOG_REPIN_ACTOR = "hub_catalog_repin"
NEEDS_PUBLICATION = "agent_descriptor_control_needs_publication"

_OBJECT_ACTION = "object.action"
_NAMED_SERVICE_OPERATIONS = "named_service_operations"


def needs_publication(reason: str) -> DescriptorAgentCardRefused:
    """The retryable refusal: only the application's publication can make this Control current."""
    LOGGER.info("[descriptor-control-current] needs publication: %s", reason)
    return DescriptorAgentCardRefused(NEEDS_PUBLICATION, retryable=True, status=409)


def object_action_parents(policy: AgentCapabilityPolicy | None) -> set[str]:
    """Namespaces whose capability ceiling holds the bare ``object.action`` parent."""
    if policy is None:
        return set()
    parents: set[str] = set()
    for value in policy.capabilities.get(_NAMED_SERVICE_OPERATIONS, ()):
        namespace, separator, operation = str(value or "").partition("/")
        if separator and unquote(operation) == _OBJECT_ACTION:
            parents.add(unquote(namespace).strip().lower().rstrip(":"))
    return parents


def drift_baseline_record(record: Any) -> Any:
    """The record drift compares with: a Hub re-pin keeps the last acknowledged catalog as the baseline.

    Only the revision the re-pin itself wrote carries its record; any later
    writer (a publication, an administrator Save) advances the revision, and
    the record no longer applies.
    """
    marker = dict(getattr(record, "provenance", None) or {}).get(HUB_CATALOG_REPIN_PROVENANCE_KEY)
    if not isinstance(marker, Mapping) or marker.get("revision") != getattr(record, "card_revision", None):
        return record
    acknowledged = str(marker.get("acknowledged_catalog_version") or "").strip()
    if not acknowledged or acknowledged == getattr(record, "catalog_version", ""):
        return record
    return dataclasses.replace(record, catalog_version=acknowledged)


def _is_action(operation: str) -> bool:
    return operation == _OBJECT_ACTION or operation.startswith(f"{_OBJECT_ACTION}.")


def _as_sets(mapping: Mapping[str, Any]) -> dict[str, frozenset[str]]:
    return {str(key): frozenset(str(v) for v in values or ()) for key, values in dict(mapping or {}).items()
            if values}


def _named_as_sets(stored: Any) -> Any:
    if not isinstance(stored, Mapping):
        return stored
    return {str(resource): {str(namespace): frozenset(ops or ()) for namespace, ops in dict(namespaces or {}).items()
                            if ops}
            for resource, namespaces in stored.items() if namespaces}


def _ceiling_sets(policy: Any) -> dict[str, frozenset[str]]:
    capabilities = getattr(policy, "capabilities", None) or {}
    return {str(category): frozenset(str(v) for v in values or ()) for category, values in capabilities.items()
            if values}


def control_matches_resolution(control: Any, resolved: Any, *, authority: Any) -> bool:
    """Whether the stored Control is exactly what a descriptor resolves to now.

    ``resolved`` and ``authority`` are a sync's resolution of the same
    descriptor revision under the active catalog: both parts must be equal.
    An administrator-saved Control, a narrowed one or a stale one is not.
    """
    if getattr(control, "named_service_operations", None) is None or resolved is None:
        return False
    try:
        stored = AgentCapabilityPolicy.from_property(
            dict(control.properties or {}).get(AGENT_CAPABILITY_AUTHORITY_PROPERTY))
    except AgentCapabilityPolicyError:
        return False
    return (_as_sets(control.resource_grants) == _as_sets(resolved.resource_grants)
            and _as_sets(control.resource_operations) == _as_sets(resolved.resource_operations)
            and _named_as_sets(control.named_service_operations.to_stored())
            == _named_as_sets(resolved.named_service_operations.to_stored())
            and _ceiling_sets(stored) == _ceiling_sets(authority))


async def ensure_descriptor_control_current(service: Any, control: Any) -> Any:
    """Return the Control current under the active catalog: as it is, re-pinned or re-expanded.

    Called before any Card key. Raises ``DescriptorAgentCardRefused`` with
    ``agent_descriptor_control_needs_publication`` (retryable) when only the
    application's publication can make it current, and
    ``agent_capability_catalog_revision_conflict`` (retryable) when the catalog
    moved again during the write.
    """
    from connection_hub.delegated_credentials.agent_capability_sync import (
        _named_operation_grants, _named_service_outer_operations, resolve_descriptor_control_ceiling,
    )
    from connection_hub.delegated_credentials.automation_access import (
        _record_is_credentialless, card_authority_from_record, record_from_card,
    )
    from connection_hub.delegated_credentials.caller_writer_gate import CallerWriteRefused
    from connection_hub.delegated_credentials.cards.service import CardConflict
    from connection_hub.delegated_credentials.catalog.descriptors import next_resource_acceptance
    from connection_hub.delegated_credentials.cards.model import NamedServiceSelection
    from connection_hub.delegated_credentials.object_action_ceiling import expand_object_action_ceiling

    active = await service._active_catalog()
    version = str(getattr(active, "version", "") or "").strip()
    if not version or str(control.catalog_version or "").strip() == version:
        return control
    if card_key_held():
        # Never take a Card key under another one; the caller's own retryable refusal stands.
        return control
    if control.issuer_kind != AGENT_DESCRIPTOR_ISSUER_KIND or not _record_is_credentialless(control):
        return control
    if service._issuer_managed(control):
        raise needs_publication("issuer-managed Control")

    provenance = copy.deepcopy(dict(control.provenance or {}))
    edited = provenance.get(AGENT_DESCRIPTOR_CARD_EDIT_PROVENANCE_KEY) is True
    properties = copy.deepcopy(dict(control.properties or {}))
    try:
        ceiling = AgentCapabilityPolicy.from_property(properties.get(AGENT_CAPABILITY_AUTHORITY_PROPERTY))
    except AgentCapabilityPolicyError:
        raise needs_publication("unreadable ceiling") from None
    config = await service._catalog_config(active)

    grants = {resource: sorted(values) for resource, values in control.resource_grants.items()}
    operations = {resource: sorted(values) for resource, values in control.resource_operations.items()}
    named = control.named_service_operations
    named_stored = named.to_stored()
    expanded: list[str] = []
    parents = object_action_parents(ceiling) if not edited else set()
    if parents and getattr(named, "is_exact", False):
        named_map = {resource: {namespace: sorted(ops) for namespace, ops in namespaces.items()}
                     for resource, namespaces in named.operations.items()}
        for namespace in sorted(parents):
            candidates = []
            for configured in getattr(config, "resources", ()) or ():
                named_services = getattr(configured, "named_services", None)
                if not isinstance(named_services, Mapping):
                    continue
                offered = configured_named_service_operations(named_services)
                if namespace in offered:
                    candidates.append((configured, set(offered[namespace])))
            if len(candidates) != 1:
                raise needs_publication(f"namespace {namespace!r} resolves to {len(candidates)} resources")
            configured, offered = candidates[0]
            resource = str(configured.resource or "").strip()
            stored = set(named_map.get(resource, {}).get(namespace, ()))
            actions = {operation for operation in offered if _is_action(operation)}
            if {operation for operation in stored if _is_action(operation)} - actions:
                raise needs_publication(f"an action of {namespace!r} was removed")
            added = sorted(actions - stored)
            if not added:
                continue
            by_operation = _named_operation_grants(configured.named_services, namespace)
            resource_grants = set(grants.get(resource, ()))
            for operation in added:
                resource_grants.update(by_operation.get(operation, ()))
            grants[resource] = sorted(resource_grants)
            operations[resource] = sorted(set(operations.get(resource, ())) | _named_service_outer_operations(
                added, (tool.name for tool in configured.tools or ())))
            named_map.setdefault(resource, {})[namespace] = sorted(stored | set(added))
            expanded.extend(f"{namespace}/{operation}" for operation in added)
        if expanded:
            named_stored = NamedServiceSelection.exact(named_map).to_stored()
        widened = expand_object_action_ceiling(ceiling, config)
        if widened is not None:
            properties[AGENT_CAPABILITY_AUTHORITY_PROPERTY] = widened.to_property()

    resolved = await resolve_descriptor_control_ceiling(
        service, active=active, owner_subject="", resource_grants=grants, resource_operations=operations,
        named_service_operations=named_stored, properties=properties)
    if resolved.error is not None:
        raise needs_publication(f"the resolver refused: {resolved.error.get('error')}")
    # Strict: the active catalog backs every entry as written; nothing was pruned.
    if (_as_sets(resolved.resource_grants) != _as_sets(grants)
            or _as_sets(resolved.resource_operations) != _as_sets(operations)
            or _named_as_sets(resolved.named_service_operations.to_stored()) != _named_as_sets(named_stored)):
        raise needs_publication("an entry the Control holds is no longer in the catalog")

    written = copy.deepcopy(dict(resolved.properties or properties))
    snapshot = written.get(CONTROL_SNAPSHOT_PROPERTY)
    if isinstance(snapshot, Mapping):
        written[CONTROL_SNAPSHOT_PROPERTY] = {**dict(snapshot), "basis_catalog_version": version}
    acceptance = dict(control.resource_acceptance or {})
    unseen = [resource for resource in resolved.resource_grants if resource not in acceptance]
    if unseen:
        acceptance.update(next_resource_acceptance(
            resources=unseen, row_for=lambda resource: service._configured_resource(resource, config=config),
            catalog_version=version, selected_operations=resolved.resource_operations))
    prior = provenance.get(HUB_CATALOG_REPIN_PROVENANCE_KEY)
    acknowledged = (str(prior.get("acknowledged_catalog_version") or "")
                    if isinstance(prior, Mapping) and prior.get("revision") == control.card_revision
                    else "") or str(control.catalog_version or "")
    provenance[HUB_CATALOG_REPIN_PROVENANCE_KEY] = {
        "actor": HUB_CATALOG_REPIN_ACTOR, "from": str(control.catalog_version or ""), "to": version,
        "expanded": expanded, "revision": control.card_revision + 1,
        "acknowledged_catalog_version": acknowledged,
    }
    authority = card_authority_from_record(control)
    candidate = dataclasses.replace(
        authority, card_revision=control.card_revision + 1, catalog_version=version,
        resource_grants={resource: tuple(values) for resource, values in resolved.resource_grants.items()},
        resource_operations={resource: tuple(values) for resource, values in resolved.resource_operations.items()},
        named_service_operations=resolved.named_service_operations,
        named_services=copy.deepcopy(resolved.named_services) or authority.named_services,
        resource_acceptance=acceptance, provenance=provenance, properties=written)
    try:
        await service._enlisted_gate(candidate, expected_revision=control.card_revision, caller_write=None)
    except CallerWriteRefused:
        raise needs_publication("a caller writer governs the Control") from None

    digest = catalog_version_digest(version, str(getattr(active, "content_hash", "") or ""))

    async def gate() -> None:
        fresh = await service._active_catalog()
        if catalog_version_digest(str(getattr(fresh, "version", "") or ""),
                                  str(getattr(fresh, "content_hash", "") or "")) != digest:
            raise DescriptorAgentCardRefused("agent_capability_catalog_revision_conflict", retryable=True)

    record = record_from_card(candidate)
    try:
        coordinated = await service._coordinated_write(
            record, candidate, expected_revision=control.card_revision, caller_write=None, gate=gate, witness="",
            catalog_version_digest=digest)
        if not coordinated:
            if getattr(service, "_card_coordinator", None) is not None:
                raise DescriptorAgentCardRefused("agent_capability_transaction_unavailable", retryable=True,
                                                 status=503)
            await gate()
            await service._persist_record(record, expected_revision=control.card_revision)
    except CardConflict:
        # Another writer won (a publication, an administrator, another re-pin): read what it wrote.
        loaded = await service._load_record_any_state(control.access_id, grantor_subject=control.grantor_subject)
        if loaded is not None and str(loaded[0].catalog_version or "").strip() == version:
            return loaded[0]
        raise DescriptorAgentCardRefused("agent_capability_control_revision_conflict", retryable=True) from None
    LOGGER.info("[descriptor-control-current] %s control=%s revision=%s catalog %s -> %s expanded=%s",
                "re-expanded" if expanded else "re-pinned", control.access_id, record.card_revision,
                control.catalog_version, version, expanded)
    return record


__all__ = [
    "HUB_CATALOG_REPIN_PROVENANCE_KEY",
    "NEEDS_PUBLICATION",
    "control_matches_resolution",
    "drift_baseline_record",
    "ensure_descriptor_control_current",
    "needs_publication",
    "object_action_parents",
]
