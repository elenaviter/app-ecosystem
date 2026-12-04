# SPDX-License-Identifier: MIT
# Copyright (c) 2026 Elena Viter
"""Non-writing whole-Card comparison and exact added-operation mode checks.

The caller loads the durable current Card, checks its pin FIRST, then reads
the active catalog and checks the render pin. No policy is prepared here;
the real CardVersion STAGE owns every effect and its one change identity.
"""
from __future__ import annotations

import copy
from typing import Any, Mapping

from .managed_card_edit_forward import ManagedCardEditError, invocation_modes_part
from .managed_grants import managed_operations
from .cards.model import NamedServiceSelection
from .named_service_policy import configured_named_service_operations
from .resource_operations import normalize_resource_grants, normalize_resource_operations


class WholeCardSaveRefused(ManagedCardEditError):
    def __init__(self, reason: str, status: int = 409, message: str = "", **details: Any):
        super().__init__(reason, status, message)
        self.details = details

    def to_dict(self) -> dict[str, Any]:
        return {**super().to_dict(), **copy.deepcopy(self.details)}


def check_card_pin(original: Any, expected: Any) -> None:
    if type(expected) is not int or expected < 1:
        raise WholeCardSaveRefused("managed_card_edit_revision_required", message=
                                  "Reload the Card before saving; your draft is kept.")
    if original.card_revision != expected:
        raise WholeCardSaveRefused("managed_card_edit_revision_changed", message=
                                  "The Card changed. Reload it before saving; your draft is kept.")


def check_catalog_pin(expected: Any, active: str) -> None:
    if type(expected) is not str or not expected or expected != expected.strip():
        raise WholeCardSaveRefused("consent_catalog_version_required", message=
                                  "Reload the catalog before saving; your draft is kept.")
    if expected != active:
        raise WholeCardSaveRefused("consent_catalog_changed", message=
            "The catalog changed. Reload it before saving; your draft is kept.",
            expected_catalog_version=expected, active_catalog_version=active)


def normalize_selection(original: Any, selection: Mapping[str, Any], *, config: Any) -> dict[str, Any]:
    """Freeze supplied dimensions; expand All under this exact active catalog.

    Missing dimensions stay missing (the candidate builder retains them).
    A wildcard with no enumerable catalog operations refuses rather than
    persisting a permission that would silently grow with a later catalog.
    """
    result = copy.deepcopy(dict(selection))
    try:
        grants = normalize_resource_grants(result.get("resource_grants", original.resource_grants))
        if "resource_grants" in result:
            result["resource_grants"] = {key: list(value) for key, value in grants.items()}
        if "resource_operations" in result:
            operations = normalize_resource_operations(result["resource_operations"])
            concrete = {}
            for resource, names in operations.items():
                if "*" in names:
                    offered = {tool.name for tool in config.tools_for_scopes(
                        list(grants.get(resource, ())), resource=resource) if tool.name and tool.name != "*"}
                    if not offered:
                        raise WholeCardSaveRefused("card_selection_wildcard_unavailable")
                    names = tuple(sorted((set(names) - {"*"}) | offered))
                concrete[resource] = list(names)
            result["resource_operations"] = concrete
        if "named_service_operations" in result:
            named = NamedServiceSelection.from_stored(result["named_service_operations"], present=True)
            if named.is_unknown:
                raise WholeCardSaveRefused("managed_card_edit_request_invalid", 400)
            # A screen's All is consent to the pinned catalog, not a durable
            # wildcard which could grow later. The managed carrier stays the
            # existing concrete resource/namespace/operation map.
            selected = {resource: {} for resource in grants} if named.is_all else named.operations
            concrete_named = {}
            for resource, namespaces in selected.items():
                if named.is_all or any("*" in names for names in namespaces.values()):
                    row = config.card_selector_config(resource)
                    if row is None:
                        raise WholeCardSaveRefused("card_selection_wildcard_unavailable")
                    offered = configured_named_service_operations(
                        row.named_services, grants=grants.get(resource, ()))
                if named.is_all:
                    namespaces = offered
                concrete_namespaces = {}
                for namespace, names in namespaces.items():
                    if "*" in names:
                        available = offered.get(namespace, set())
                        if not available:
                            raise WholeCardSaveRefused("card_selection_wildcard_unavailable")
                        names = (set(names) - {"*"}) | available
                    concrete_namespaces[namespace] = sorted(set(names))
                if concrete_namespaces:
                    concrete_named[resource] = concrete_namespaces
            result["named_service_operations"] = concrete_named
    except (TypeError, ValueError) as exc:
        if isinstance(exc, WholeCardSaveRefused):
            raise
        raise WholeCardSaveRefused("managed_card_edit_request_invalid", 400) from None
    return result


def added_invocation_modes(*, original: Any, candidate: Any, config: Any, modes: Any,
                           policy_bearing: bool, held_modes: bool = False) -> dict[str, dict[str, str]]:
    """Exactly one choice per net added policy-governed outer operation.

    Controls, the all-application API resource, and catalog application-owned
    operations carry no invocation modes. Removed and unknown operation keys
    refuse. A held operation's key refuses too, unless ``held_modes``: W872
    (operator, 2026-10-15: "when i click through the card during edit THIS MUST
    NOT CAUSE NO ANY CALLS! ... only when i press save someting can be asked"),
    the Card editor sends the mode the person switched on a held operation with
    the Save, and it is written as that save's own policy effect. The editor
    sends only the held operations whose mode the person changed.
    """
    try:
        submitted = invocation_modes_part(modes)
    except ManagedCardEditError as exc:
        raise WholeCardSaveRefused(exc.reason, exc.status) from None
    added = {}
    held = set()
    if policy_bearing:
        for resource, names in candidate.resource_operations.items():
            if resource == "*":  # APPLICATION_API_RESOURCE: the application decides the role
                continue
            row = config.card_selector_config(resource)
            owned = managed_operations(row)
            kept = set(original.resource_operations.get(resource, ()))
            new = sorted(set(names) - kept - owned)
            if new:
                added[resource] = new
            if held_modes:
                held |= {(resource, name) for name in set(names) & kept - owned}
    expected = {(resource, name) for resource, names in added.items() for name in names} | held
    supplied = {(resource, name) for resource, names in submitted.items() for name in names}
    if supplied - expected:
        raise WholeCardSaveRefused("invocation_modes_invalid", 400)
    missing = {resource: [name for name in names if (resource, name) not in supplied]
               for resource, names in added.items()}
    missing = {resource: names for resource, names in missing.items() if names}
    if missing:
        raise WholeCardSaveRefused("invocation_mode_required", message=
            "Choose Once or Every time beside every added permission; your draft is kept.",
            missing_invocation_modes=missing)
    return submitted


def held_mode_changes(original: Any, modes: Mapping[str, Any]) -> bool:
    """W872: a submitted mode for an operation the Card already holds is a change of its own (a mode-only Save is
    not "Nothing to save"). Pass modes through ``without_same_held_modes`` first."""
    return any(name in set(original.resource_operations.get(resource, ()))
               for resource, names in (modes or {}).items() for name in names)


def without_same_held_modes(original: Any, modes: Mapping[str, Any],
                            current: Mapping[tuple[str, str], tuple[str, str]]) -> dict[str, dict[str, str]]:
    """W872 (Mint's review): drop a held operation's submitted mode that equals its stored policy, so the server never
    builds a revision or re-arms Once from an entry that changes nothing. ``current`` maps (resource, operation) to
    the stored (mode, state); no stored policy means Every time. Once on a consumed Once is a re-arm, kept."""
    kept: dict[str, dict[str, str]] = {}
    for resource, names in (modes or {}).items():
        held = set(original.resource_operations.get(resource, ()))
        for name, mode in names.items():
            if name in held:
                stored_mode, stored_state = current.get((resource, name), ("always", "available"))
                if mode == stored_mode and not (mode == "once" and stored_state == "consumed"):
                    continue
            kept.setdefault(resource, {})[name] = mode
    return kept


def same_selection(original: Any, selection: Mapping[str, Any], *, label: Any = None,
                   composition_mode: Any = None) -> bool:
    """Compare visible fields only; no catalog/audit timestamp is restamped to make a change."""
    def unordered(value: Any) -> Any:
        if isinstance(value, Mapping):
            return {key: unordered(item) for key, item in value.items()}
        if isinstance(value, (tuple, list)) and all(type(item) is str for item in value):
            return sorted(set(value))
        return value

    for field, value in selection.items():
        stored = getattr(original, field)
        if field == "named_service_operations":
            if stored.is_all or stored.is_unknown:
                # Compare with the stored expansion, never re-read today's
                # catalog to redefine the permission the original Card held.
                stored = {
                    resource: {namespace: sorted(names) for namespace, names in
                               configured_named_service_operations(
                                   original.named_services, grants=grants).items()}
                    for resource, grants in original.resource_grants.items()
                }
                stored = {resource: namespaces for resource, namespaces in stored.items() if namespaces}
            else:
                stored = stored.to_stored()
        if (value != stored if field == "properties" else unordered(value) != unordered(stored)):
            return False
    return ((label is None or label == original.label)
            and (composition_mode is None or (composition_mode or "and") == (original.composition_mode or "and")))


def checked_properties(
    original: Any, submitted: Any, *, own_my: bool, own_conversation_targets: bool = False,
    administrator_preset: bool = False,
) -> dict[str, Any]:
    """The properties a whole-Card Save may carry.

    ``own_conversation_targets``: the owner's Save of their own Card that no
    Control governs may change exactly ``kdcube.conversation_targets`` (the
    applications whose conversation history the Card permits). Every other
    property stays as stored.

    ``administrator_preset``: a Save of a shared descriptor Control may change
    the preset an administrator edits, its capability defaults and its
    conversation applications, within the descriptor's capability ceiling.
    Who may save it is decided by the Control's own write path.
    """
    if administrator_preset:
        return _checked_administrator_preset(original, submitted)
    if own_my:
        from .my_card_person_properties_plan import whole_person_properties_patch
        try:
            whole_person_properties_patch(dict(original.properties or {}), submitted)
        except ValueError:
            raise WholeCardSaveRefused("project_person_my_card_property_invalid", 400) from None
        return copy.deepcopy(dict(submitted))
    stored = dict(original.properties or {})
    if submitted == stored:
        return copy.deepcopy(dict(submitted))
    if not own_conversation_targets or not isinstance(submitted, Mapping):
        raise WholeCardSaveRefused("managed_card_edit_fields_unsupported")
    fixed = ("Only this Card's conversation applications can change in this Save; "
             "its other settings stay as stored. Nothing was saved.")
    from .conversation_target_policy import CONVERSATION_TARGETS_PROPERTY, conversation_targets
    changed = {key for key in set(stored) | set(submitted) if stored.get(key) != submitted.get(key)}
    if changed != {CONVERSATION_TARGETS_PROPERTY}:
        raise WholeCardSaveRefused("managed_card_edit_fields_unsupported", message=fixed)
    raw = submitted.get(CONVERSATION_TARGETS_PROPERTY)
    if raw is None:
        targets: tuple[str, ...] = ()
    else:
        targets = conversation_targets(submitted)
        if not isinstance(raw, (list, tuple)) or len(targets) != len(set(raw)):
            raise WholeCardSaveRefused("conversation_targets_invalid", 400, message=(
                "A conversation application in this Save is not a valid application id. Nothing was saved."))
    out = copy.deepcopy(stored)
    if targets:
        out[CONVERSATION_TARGETS_PROPERTY] = list(targets)
    else:
        out.pop(CONVERSATION_TARGETS_PROPERTY, None)
    return out


def _checked_administrator_preset(original: Any, submitted: Any) -> dict[str, Any]:
    """The preset fields of a descriptor Control, bounded by its stored ceiling; nothing else changes."""
    from .agent_capability_policy import (
        AGENT_CAPABILITY_AUTHORITY_PROPERTY, AGENT_CAPABILITY_DEFAULTS_PROPERTY, AgentCapabilityPolicy,
        AgentCapabilityPolicyError,
    )
    from .conversation_target_policy import CONVERSATION_TARGETS_PROPERTY

    stored = dict(original.properties or {})
    if submitted == stored:
        return copy.deepcopy(dict(submitted))
    if not isinstance(submitted, Mapping):
        raise WholeCardSaveRefused("managed_card_edit_fields_unsupported")
    editable = {AGENT_CAPABILITY_DEFAULTS_PROPERTY, CONVERSATION_TARGETS_PROPERTY}
    changed = {key for key in set(stored) | set(submitted) if stored.get(key) != submitted.get(key)}
    if not changed <= editable:
        raise WholeCardSaveRefused("managed_card_edit_fields_unsupported", message=(
            "Only this Control's preset (capability defaults and conversation applications) can change "
            "in this Save; its descriptor-owned settings stay as stored. Nothing was saved."))
    out = copy.deepcopy(stored)
    if AGENT_CAPABILITY_DEFAULTS_PROPERTY in changed:
        try:
            ceiling = AgentCapabilityPolicy.from_property(stored.get(AGENT_CAPABILITY_AUTHORITY_PROPERTY))
            defaults = AgentCapabilityPolicy.from_property(submitted.get(AGENT_CAPABILITY_DEFAULTS_PROPERTY))
        except AgentCapabilityPolicyError:
            raise WholeCardSaveRefused("agent_capability_defaults_invalid", 400) from None
        if defaults.intersection(ceiling).to_property() != defaults.to_property():
            raise WholeCardSaveRefused("agent_capability_defaults_outside_ceiling", 409, message=(
                "A preset choice is outside the agent's descriptor ceiling. Nothing was saved."))
        out[AGENT_CAPABILITY_DEFAULTS_PROPERTY] = copy.deepcopy(submitted[AGENT_CAPABILITY_DEFAULTS_PROPERTY])
    if CONVERSATION_TARGETS_PROPERTY in changed:
        return checked_properties(original, {**stored, CONVERSATION_TARGETS_PROPERTY:
                                             submitted.get(CONVERSATION_TARGETS_PROPERTY)},
                                  own_my=False, own_conversation_targets=True) | {
            key: value for key, value in out.items() if key != CONVERSATION_TARGETS_PROPERTY}
    return out
