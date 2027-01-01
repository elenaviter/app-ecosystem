# SPDX-License-Identifier: MIT
# Copyright (c) 2026 Elena Viter

"""Apply one optional, credentialless Control Card to a caller Card."""

from __future__ import annotations

import copy
import dataclasses
from fnmatch import fnmatchcase
from typing import Any, Mapping

from connection_hub.agent_account_scope import (
    normalize_account_scope,
)
from connection_hub.delegated_credentials.cards.model import (
    CARD_STATE_ACTIVE,
    CONTROL_COMPOSITION_AND,
    CONTROL_COMPOSITION_OR,
    CardAuthority,
    CardFacts,
    ControlCardBinding,
    NamedServiceSelection,
    authority_is_credentialless,
)
from connection_hub.delegated_credentials.agent_capability_policy import (
    AGENT_CAPABILITY_METADATA_PROPERTY,
    AGENT_CAPABILITY_PROJECTION_PROPERTY,
    AgentCapabilityPolicy,
    AgentCapabilityPolicyError,
    compose_agent_capability_properties,
    descriptor_control,
)
from connection_hub.delegated_credentials.application_operation_policy import (
    APPLICATION_API_RESOURCE,
    APPLICATION_OPERATIONS_PROPERTY,
    ApplicationOperationPolicyError,
    ApplicationOperationRolePolicy,
    application_operation_policy_enabled,
    application_operation_role_policy,
    compose_application_operation_role_policy,
    strongest_platform_role,
)
from connection_hub.delegated_credentials.catalog.drift import (
    selected_named_service_operations,
)
from connection_hub.delegated_credentials.named_service_policy import (
    merge_named_service_configs,
    narrow_named_service_config,
    operation_grants,
)
from connection_hub.delegated_credentials.controls.account_scope_policy import keeps_caller_accounts
from connection_hub.delegated_credentials.agent_capability_control import AGENT_DESCRIPTOR_ISSUER_KIND
from connection_hub.delegated_credentials.controls.descriptor_control import (
    descriptor_edge_matches,
    descriptor_families_admitted,
)
from connection_hub.delegated_credentials.controls.model import (
    ProjectControlCardAuthority,
    control_card_from_legacy,
)
from connection_hub.delegated_credentials.controls.snapshot import (
    control_snapshot_is_exact,
)
from connection_hub.delegated_credentials.conversation_target_policy import (
    CONVERSATION_TARGETS_PROPERTY,
    compose_conversation_targets,
)
from connection_hub.delegated_credentials.resource_operations import operation_union
from connection_hub.delegated_credentials.user_owned_resources import is_user_connector_resource


class ControlCardMismatch(RuntimeError):
    def __init__(self, reason: str) -> None:
        super().__init__(reason)
        self.reason = reason


SERVICE_COMPOSITION_MODES_PROPERTY = "service_composition_modes"


def service_composition_mode(control: CardAuthority, service: str) -> str:
    """Only the upstream Control chooses a service's conjunction."""

    return (control.properties.get(SERVICE_COMPOSITION_MODES_PROPERTY, {}).get(service)
            or control.composition_mode or CONTROL_COMPOSITION_AND)


def control_has_union(control: CardAuthority) -> bool:
    return (control.composition_mode == CONTROL_COMPOSITION_OR
            or CONTROL_COMPOSITION_OR in control.properties.get(
                SERVICE_COMPOSITION_MODES_PROPERTY, {}).values())


def _string_values(value: Any) -> tuple[str, ...]:
    if isinstance(value, str):
        values = (value,)
    elif isinstance(value, (list, tuple, set, frozenset)):
        values = value
    else:
        return ()
    return tuple(
        dict.fromkeys(
            text
            for item in values
            for text in (str(item or "").strip(),)
            if text
        )
    )


def _positive_limit(value: Any) -> int | None:
    try:
        parsed = int(value)
    except (TypeError, ValueError):
        return None
    return parsed if parsed > 0 else None


def _active_resource_families(
    control: CardAuthority,
    projection: AgentCapabilityPolicy,
) -> dict[str, dict[str, Any]]:
    selected = set(projection.capabilities.get("resource_families", ()))
    metadata = dict(control.properties or {}).get(
        AGENT_CAPABILITY_METADATA_PROPERTY
    )
    if not selected or not isinstance(metadata, Mapping):
        return {}
    entries = metadata.get("entries")
    entries = entries if isinstance(entries, Mapping) else {}
    families = entries.get("resource_families")
    if not isinstance(families, Mapping):
        return {}
    return {
        family_id: dict(raw)
        for family_id, raw in families.items()
        if family_id in selected and isinstance(raw, Mapping)
    }


def descriptor_family_switch(card: CardAuthority, control: CardAuthority, family_id: str) -> str:
    """How a descriptor Control's resource family decides ``card``'s own connectors.

    ``"on"`` when ``family_id`` is declared by the descriptor, selected on both
    the Control's ceiling and the Card's own selection, and admitted on this
    edge (``descriptor_families_admitted``), exactly as composition admits it;
    ``"off"`` otherwise; ``""`` when ``control`` is not a descriptor Control.
    The Agent Card editor reads it to show a connector the family admits as in
    force, instead of comparing it with the Control's grant list, which never
    holds one (delegated-cards.md, "Two classes of authority").
    """

    try:
        if descriptor_control(control.properties) is None:
            return ""
        composed = compose_agent_capability_properties(
            card.properties, control.properties, mode=control.composition_mode or CONTROL_COMPOSITION_AND)
        projection = AgentCapabilityPolicy.from_property(composed[AGENT_CAPABILITY_PROJECTION_PROPERTY])
    except (AgentCapabilityPolicyError, KeyError):
        return "off"
    if not descriptor_families_admitted(card, control):
        return "off"
    return "on" if family_id in _active_resource_families(control, projection) else "off"


def descriptor_external_mcp_switch(card: CardAuthority, control: CardAuthority) -> str:
    """``descriptor_family_switch`` for the user's own MCP connectors (``user_external_mcp``)."""
    from connection_hub.delegated_credentials.controls.project_mcp_family import EXTERNAL_MCP_FAMILY_ID

    return descriptor_family_switch(card, control, EXTERNAL_MCP_FAMILY_ID)


def _family_resource_authority(
    card: CardAuthority,
    families: Mapping[str, Mapping[str, Any]],
    *,
    exact_control_resources: set[str],
) -> tuple[dict[str, tuple[str, ...]], dict[str, tuple[str, ...]]]:
    """Resolve exact caller resources through selected descriptor families."""

    assignment: dict[str, tuple[str, Mapping[str, Any]]] = {}
    for resource in sorted(card.resource_grants):
        if resource in exact_control_resources:
            continue
        for family_id, family in sorted(families.items()):
            patterns = _string_values(family.get("resource_patterns"))
            if any(fnmatchcase(resource, pattern) for pattern in patterns):
                assignment[resource] = (family_id, family)
                break

    return bounded_family_authority(
        card.resource_grants, card.resource_operations, assignment, families,
        resource_limit_reason="agent_resource_family_resource_limit",
        tool_limit_reason="agent_resource_family_tool_limit",
    )


def bounded_family_authority(
    resource_grants: Mapping[str, tuple[str, ...]],
    resource_operations: Mapping[str, tuple[str, ...]],
    assignment: Mapping[str, tuple[str, Mapping[str, Any]]],
    families: Mapping[str, Mapping[str, Any]],
    *,
    resource_limit_reason: str,
    tool_limit_reason: str,
) -> tuple[dict[str, tuple[str, ...]], dict[str, tuple[str, ...]]]:
    """The caller's own grants for each assigned resource, tools bounded by its family.

    Shared by descriptor families and the project External MCP family:
    per-family ``max_resources``, ``allowed_tools`` (``*`` keeps the caller's
    selection) and ``max_tools_per_resource``; a limit refuses with the
    caller's reason, never truncates.
    """
    counts: dict[str, int] = {}
    for family_id, _family in assignment.values():
        counts[family_id] = counts.get(family_id, 0) + 1
    for family_id, family in families.items():
        limit = _positive_limit(family.get("max_resources"))
        if limit is not None and counts.get(family_id, 0) > limit:
            raise ControlCardMismatch(resource_limit_reason)

    grants: dict[str, tuple[str, ...]] = {}
    operations: dict[str, tuple[str, ...]] = {}
    for resource, (_family_id, family) in assignment.items():
        allowed = set(_string_values(family.get("allowed_tools")))
        selected = tuple(resource_operations.get(resource, ()))
        bounded = selected if "*" in allowed else tuple(
            operation for operation in selected if operation in allowed
        )
        limit = _positive_limit(family.get("max_tools_per_resource"))
        if limit is not None and len(set(bounded)) > limit:
            raise ControlCardMismatch(tool_limit_reason)
        grants[resource] = tuple(resource_grants.get(resource, ()))
        operations[resource] = tuple(sorted(set(bounded)))
    return grants, operations


def _intersect_values(left: tuple[str, ...], right: tuple[str, ...]) -> tuple[str, ...]:
    left_values = set(left)
    right_values = set(right)
    if "*" in left_values:
        return tuple(sorted(right_values))
    if "*" in right_values:
        return tuple(sorted(left_values))
    return tuple(sorted(left_values & right_values))


def _union_values(left: tuple[str, ...], right: tuple[str, ...]) -> tuple[str, ...]:
    values = set(left) | set(right)
    if "*" in values:
        return ("*",)
    return tuple(sorted(values))


def _selection_map(value: Any) -> dict[str, dict[str, set[str]]]:
    selection = value.named_service_operations
    if selection.is_none:
        return {}
    if selection.is_exact:
        return {
            resource: {
                namespace: set(operations)
                for namespace, operations in namespaces.items()
            }
            for resource, namespaces in selection.operations.items()
        }
    if isinstance(value, CardFacts):
        return selected_named_service_operations(value)
    raise ControlCardMismatch("control_card_named_service_selection_invalid")


def _intersect_named_services(
    card: CardAuthority,
    control: Any,
    resources: Mapping[str, tuple[str, ...]],
) -> tuple[NamedServiceSelection, dict[str, Any]]:
    card_map = _selection_map(card)
    control_map = _selection_map(control)
    selected: dict[str, dict[str, list[str]]] = {}
    for resource in resources:
        card_namespaces = card_map.get(resource, {})
        control_namespaces = control_map.get(resource, {})
        for namespace in set(card_namespaces) & set(control_namespaces):
            operations = sorted(
                set(card_namespaces[namespace]) & set(control_namespaces[namespace])
            )
            if operations:
                selected.setdefault(resource, {})[namespace] = operations

    # ``card.named_services`` is already the catalog tree bounded when the Card
    # was saved. Filtering that tree must not collapse provider operations just
    # because their claims live in ``account_scope`` instead of the door's
    # ``resource_grants``. Supply the requirements declared by this already-
    # bounded tree while selecting operations; live account enforcement remains
    # a separate, independently intersected decision.
    materialized_claims = _materialized_claims(card.named_services)
    materialized: dict[str, Any] = {}
    for resource, namespaces in selected.items():
        narrowed = narrow_named_service_config(
            config=card.named_services,
            selected=namespaces,
            grants=set(resources.get(resource, ())) | materialized_claims,
            resource=resource,
        )
        materialized = merge_named_service_configs(materialized, narrowed)
    return NamedServiceSelection.exact(selected), materialized


def _union_named_services(
    card: CardAuthority,
    control: CardAuthority,
    resources: Mapping[str, tuple[str, ...]],
) -> tuple[NamedServiceSelection, dict[str, Any]]:
    card_map = _selection_map(card)
    control_map = _selection_map(control)
    selected: dict[str, dict[str, list[str]]] = {}
    for resource in resources:
        for source in (card_map, control_map):
            for namespace, operations in source.get(resource, {}).items():
                target = selected.setdefault(resource, {}).setdefault(namespace, [])
                for operation in sorted(operations):
                    if operation not in target:
                        target.append(operation)

    materialized: dict[str, Any] = {}
    for authority, selection in ((card, card_map), (control, control_map)):
        claims = _materialized_claims(authority.named_services)
        for resource, namespaces in selection.items():
            if resource not in resources:
                continue
            narrowed = narrow_named_service_config(
                config=authority.named_services,
                selected={
                    namespace: sorted(operations)
                    for namespace, operations in namespaces.items()
                },
                grants=set(resources.get(resource, ())) | claims,
                resource=resource,
            )
            materialized = merge_named_service_configs(materialized, narrowed)
    return NamedServiceSelection.exact(selected), materialized


def _materialized_claims(config: Mapping[str, Any]) -> set[str]:
    claims: set[str] = set()
    namespaces = config.get("namespaces") if isinstance(config, Mapping) else None
    if not isinstance(namespaces, Mapping):
        return claims
    for raw_namespace in namespaces.values():
        if not isinstance(raw_namespace, Mapping):
            continue
        tools = raw_namespace.get("tools")
        if not isinstance(tools, Mapping):
            continue
        for raw_tool in tools.values():
            if not isinstance(raw_tool, Mapping):
                continue
            operations = raw_tool.get("operations")
            if isinstance(operations, Mapping) and operations:
                for raw_operation in operations.values():
                    claims.update(
                        operation_grants(
                            raw_operation if isinstance(raw_operation, Mapping) else {},
                            raw_tool,
                        )
                    )
                continue
            claims.update(operation_grants(raw_tool, {}))
    return claims


def _intersect_accounts(
    card_scope: Mapping[str, Any],
    control_scope: Mapping[str, Any],
) -> dict[str, dict[str, tuple[str, ...]]]:
    card = normalize_account_scope(card_scope)
    control = normalize_account_scope(control_scope)
    result: dict[str, dict[str, tuple[str, ...]]] = {}
    for provider, card_accounts in card.items():
        control_accounts = control.get(provider) or control.get("*")
        if not control_accounts:
            continue
        for account_id, card_claims in card_accounts.items():
            if account_id == "*" and "*" not in control_accounts:
                candidates = control_accounts.items()
            else:
                held = control_accounts.get(account_id) or control_accounts.get("*")
                candidates = ((account_id, held),) if held is not None else ()
            for effective_account, control_claims in candidates:
                if control_claims is None:
                    continue
                claims = _intersect_values(tuple(card_claims), tuple(control_claims))
                if claims:
                    result.setdefault(provider, {})[effective_account] = claims
    return result


def _is_the_persons_own(control: Any, card: Any) -> bool:
    owner = str(getattr(control, "grantor_subject", "") or "")
    return bool(owner) and owner == str(getattr(card, "grantor_subject", "") or "")


def _union_accounts(
    card_scope: Mapping[str, Any],
    control_scope: Mapping[str, Any],
) -> dict[str, dict[str, tuple[str, ...]]]:
    result = normalize_account_scope(card_scope)
    for provider, accounts in normalize_account_scope(control_scope).items():
        target = result.setdefault(provider, {})
        for account_id, claims in accounts.items():
            target[account_id] = _union_values(
                tuple(target.get(account_id, ())),
                tuple(claims),
            )
    return result


def _application_policy(authority: CardAuthority):
    try:
        return application_operation_role_policy(
            authority.properties,
            resource_grants=authority.resource_grants,
        )
    except ApplicationOperationPolicyError as exc:
        raise ControlCardMismatch(exc.reason) from exc


def _legacy_application_policy(authority: CardAuthority) -> ApplicationOperationRolePolicy:
    """Represent one pre-policy application row without narrowing its operations.

    Before the explicit marker existed, the ``"*"`` resource row carried a
    role but its operation list was display data rather than an exact allow
    list. The strongest historical role is the same default used by the v1
    policy migration. Callers use this adapter only while composing against an
    exact policy on the other Card; they never persist it back to the legacy
    Card.
    """

    default_role = strongest_platform_role(
        authority.resource_grants.get(APPLICATION_API_RESOURCE, ())
    )
    if not default_role:
        raise ControlCardMismatch("application_default_role_missing")
    return ApplicationOperationRolePolicy(default_role=default_role)


def intersect_card_authority_selection(
    card: CardAuthority,
    ceiling: CardAuthority,
) -> CardAuthority:
    """Return ``card`` with only selection fields intersected by ``ceiling``.

    Cross-owner project identity Cards cannot use ordinary Control Card
    composition because that contract intentionally requires one grantor. This
    helper shares the same resource, named-service, and account intersection
    semantics without composing identity, properties, or credential lifetime.
    """

    resource_grants: dict[str, tuple[str, ...]] = {}
    for resource, card_grants in card.resource_grants.items():
        ceiling_grants = ceiling.resource_grants.get(resource)
        if ceiling_grants is None:
            continue
        resource_grants[resource] = _intersect_values(
            tuple(card_grants),
            tuple(ceiling_grants),
        )
    resource_operations = {
        resource: _intersect_values(
            tuple(card.resource_operations.get(resource, ())),
            tuple(ceiling.resource_operations.get(resource, ())),
        )
        for resource in resource_grants
    }
    try:
        named_selection, named_services = _intersect_named_services(
            card,
            ceiling,
            resource_grants,
        )
        # A ceiling Control with the caller account policy leaves the caller's accounts as they are.
        account_scope = (
            normalize_account_scope(card.account_scope)
            if keeps_caller_accounts(ceiling.properties)
            else _intersect_accounts(card.account_scope, ceiling.account_scope)
        )
    except ControlCardMismatch:
        raise
    except Exception as exc:
        raise ControlCardMismatch("control_card_authority_invalid") from exc
    return dataclasses.replace(
        card,
        operations=operation_union(resource_operations),
        resource_grants=resource_grants,
        resource_operations=resource_operations,
        named_service_operations=named_selection,
        named_services=copy.deepcopy(named_services),
        account_scope=account_scope,
    )


def effective_card_authority(
    card: CardAuthority,
    control: CardAuthority | ProjectControlCardAuthority,
) -> CardAuthority:
    """Compose the caller Card with its current Control Card revision.

    ``and`` is the default and narrows authority. ``or`` contributes authority.
    The result always preserves the caller Card identity and credential life.
    """

    legacy_control = isinstance(control, ProjectControlCardAuthority)
    if legacy_control:
        control = control_card_from_legacy(control)
    binding = card.control_card
    if not authority_is_credentialless(control):
        raise ControlCardMismatch("control_card_has_credential")
    if not control_snapshot_is_exact(control):
        raise ControlCardMismatch("control_card_exact_snapshot_required")
    if binding is None or binding.control_id != control.access_id:
        raise ControlCardMismatch("control_card_binding_mismatch")
    if binding.issuer_ref != control.issuer_ref:
        raise ControlCardMismatch("control_card_issuer_mismatch")
    if not legacy_control and binding.issuer_kind and binding.issuer_kind != control.issuer_kind:
        raise ControlCardMismatch("control_card_issuer_mismatch")
    # The Control Card is the Card grantor's own, or the one the
    # binding names as its holder: a project Control Card another person
    # created, attached through the project path. Nothing else.
    holder = str(getattr(binding, "holder_subject", "") or "").strip()
    if control.grantor_subject != (holder or card.grantor_subject):
        raise ControlCardMismatch("control_card_grantor_mismatch")
    if (
        holder
        and holder != card.grantor_subject
        and AGENT_DESCRIPTOR_ISSUER_KIND in (binding.issuer_kind, control.issuer_kind)
        and not descriptor_edge_matches(card, control)
    ):
        # An Agent Card reaches another holder's descriptor Control only
        # through the exact edge (holder and id computed from its issuer_ref).
        raise ControlCardMismatch("descriptor_control_edge_invalid")
    if (
        holder
        and holder != card.grantor_subject
        and control_has_union(control)
    ):
        # Another person's Control Card may only narrow this Card, never
        # contribute authority to it.
        raise ControlCardMismatch("control_card_foreign_holder_requires_and")
    card_identity_scope = str(card.identity_scope or "grantor").strip() or "grantor"
    control_identity_scope = (
        str(control.identity_scope or "grantor").strip() or "grantor"
    )
    if card_identity_scope != control_identity_scope:
        raise ControlCardMismatch("control_card_identity_scope_mismatch")
    if control.state != CARD_STATE_ACTIVE:
        raise ControlCardMismatch("control_card_not_active")

    return compose_card_authority_selection(card, control)


def compose_card_authority_selection(
    card: CardAuthority, control: CardAuthority,
) -> CardAuthority:
    """Compose validated selections without changing caller identity or lifetime.

    Binding/ownership checks belong to the ordinary or exact-identity adapter.
    """

    binding = card.control_card
    mode = control.composition_mode or CONTROL_COMPOSITION_AND
    try:
        agent_descriptor = descriptor_control(control.properties)
    except AgentCapabilityPolicyError as exc:
        raise ControlCardMismatch(exc.reason) from exc
    if agent_descriptor is not None and control_has_union(control):
        raise ControlCardMismatch("agent_descriptor_control_requires_and")
    try:
        capability_properties = compose_agent_capability_properties(
            card.properties,
            control.properties,
            mode=mode,
        )
        projection = (
            AgentCapabilityPolicy.from_property(
                capability_properties[AGENT_CAPABILITY_PROJECTION_PROPERTY]
            )
            if agent_descriptor is not None
            else None
        )
    except AgentCapabilityPolicyError as exc:
        raise ControlCardMismatch(exc.reason) from exc
    resource_grants = {}
    resource_operations = {}
    # Two classes of authority (delegated-cards.md): a descriptor Control bounds
    # application capability; a user-owned resource (an exact custom MCP or A2A
    # connector) is bounded only by the descriptor's resource family below,
    # never by the Control's grant list, which never contributes one.
    user_owned = is_user_connector_resource if agent_descriptor is not None else (lambda _resource: False)
    for resource in set(card.resource_grants) | set(control.resource_grants):
        if user_owned(resource):
            continue
        resource_mode = service_composition_mode(control, resource)
        if resource_mode == CONTROL_COMPOSITION_OR:
            combine = _union_values
        else:
            if resource not in card.resource_grants or resource not in control.resource_grants:
                continue
            combine = _intersect_values
        resource_grants[resource] = combine(
            tuple(card.resource_grants.get(resource, ())),
            tuple(control.resource_grants.get(resource, ())),
        )
        resource_operations[resource] = combine(
            tuple(card.resource_operations.get(resource, ())),
            tuple(control.resource_operations.get(resource, ())),
        )
    if mode != CONTROL_COMPOSITION_OR:
        # A descriptor family admits resources the Control does not list,
        # so it is honoured only on the owner's own Control or the exact
        # shared descriptor edge, never on another cross-owner edge.
        if projection is not None and descriptor_families_admitted(card, control):
            family_grants, family_operations = _family_resource_authority(
                card,
                _active_resource_families(control, projection),
                exact_control_resources={
                    resource for resource in control.resource_grants if not user_owned(resource)},
            )
            resource_grants.update(family_grants)
            resource_operations.update(family_operations)
    properties = copy.deepcopy(
        {**dict(control.properties or {}), **dict(card.properties or {})}
        if authority_is_credentialless(card)
        else {**dict(card.properties or {}), **dict(control.properties or {})}
    )
    if authority_is_credentialless(card):
        # A derived Control keeps its OWN policy for its children. Ancestor
        # policy affects its authority, never overwrites its downstream mode.
        properties.pop(SERVICE_COMPOSITION_MODES_PROPERTY, None)
        if SERVICE_COMPOSITION_MODES_PROPERTY in card.properties:
            properties[SERVICE_COMPOSITION_MODES_PROPERTY] = copy.deepcopy(
                card.properties[SERVICE_COMPOSITION_MODES_PROPERTY])
    # A Control's External MCP switch is that Control's own policy. It is
    # never inherited by composition (a C keeps only its own value; a caller
    # never carries one); the hierarchy reads it from the raw validated chain.
    # The project's A2A switch (a2a_family) is the same kind of policy.
    # So is a Control's account policy; each link of a chain applies its own.
    for switch_property in ("external_mcp_family", "a2a_family", "account_scope_policy"):
        properties.pop(switch_property, None)
        if authority_is_credentialless(card) and switch_property in card.properties:
            properties[switch_property] = card.properties[switch_property]
    # Target authority is a finite set, not an ordinary last-writer-wins Card
    # property. An absent side contributes no cross-application reads.
    properties[CONVERSATION_TARGETS_PROPERTY] = list(
        compose_conversation_targets(card.properties, control.properties, mode=mode)
    )
    properties.update(capability_properties)
    if projection is not None:
        # Conversation admission consumes this established Card property. For
        # descriptor-controlled agents it is derived from the same projection.
        properties[CONVERSATION_TARGETS_PROPERTY] = list(
            projection.capabilities.get("conversation_targets", ())
        )
    if APPLICATION_API_RESOURCE in resource_grants:
        application_mode = service_composition_mode(control, APPLICATION_API_RESOURCE)
        card_has_resource = APPLICATION_API_RESOURCE in card.resource_grants
        control_has_resource = APPLICATION_API_RESOURCE in control.resource_grants
        card_policy = _application_policy(card) if card_has_resource else None
        control_policy = _application_policy(control) if control_has_resource else None
        policy_enabled = (
            card_has_resource
            and application_operation_policy_enabled(card.properties)
        ) or (
            control_has_resource
            and application_operation_policy_enabled(control.properties)
        )
        effective_policy = None
        effective_operations: tuple[str, ...] = ()
        if card_policy is not None and control_policy is not None:
            effective_policy, effective_operations = (
                compose_application_operation_role_policy(
                    card_policy,
                    control_policy,
                    card_operations=card.resource_operations.get(
                        APPLICATION_API_RESOURCE, ()
                    ),
                    control_operations=control.resource_operations.get(
                        APPLICATION_API_RESOURCE, ()
                    ),
                    composition_mode=application_mode,
                )
            )
        elif (
            application_mode == CONTROL_COMPOSITION_AND
            and card_has_resource
            and card_policy is None
            and control_policy is not None
        ):
            # A pre-policy caller did not make an exact operation selection.
            # AND therefore lets the exact Control Card supply the finite set,
            # while the historical caller role still narrows each projection.
            control_operations = tuple(
                control.resource_operations.get(APPLICATION_API_RESOURCE, ())
            )
            effective_policy, effective_operations = (
                compose_application_operation_role_policy(
                    _legacy_application_policy(card),
                    control_policy,
                    card_operations=control_operations,
                    control_operations=control_operations,
                    composition_mode=application_mode,
                )
            )
        elif application_mode == CONTROL_COMPOSITION_OR and card_policy is not None and not control_has_resource:
            effective_policy = card_policy
            effective_operations = tuple(
                card.resource_operations.get(APPLICATION_API_RESOURCE, ())
            )
        elif application_mode == CONTROL_COMPOSITION_OR and control_policy is not None and not card_has_resource:
            effective_policy = control_policy
            effective_operations = tuple(
                control.resource_operations.get(APPLICATION_API_RESOURCE, ())
            )
        elif policy_enabled:
            raise ControlCardMismatch("application_operation_policy_required")

        if effective_policy is not None:
            resource_grants[APPLICATION_API_RESOURCE] = (
                effective_policy.default_role,
            )
            resource_operations[APPLICATION_API_RESOURCE] = tuple(
                sorted(set(effective_operations))
            )
            properties[APPLICATION_OPERATIONS_PROPERTY] = (
                effective_policy.to_property()
            )
        else:
            # A property on a Card that contributes no application resource is
            # inert metadata, not application authority. Do not let it become
            # an effective policy merely because the two property maps merge.
            properties.pop(APPLICATION_OPERATIONS_PROPERTY, None)
    else:
        properties.pop(APPLICATION_OPERATIONS_PROPERTY, None)
    try:
        and_resources = {r: g for r, g in resource_grants.items()
                         if service_composition_mode(control, r) == CONTROL_COMPOSITION_AND}
        or_resources = {r: g for r, g in resource_grants.items() if r not in and_resources}
        and_selection, and_services = _intersect_named_services(card, control, and_resources)
        or_selection, or_services = _union_named_services(
            card, control, or_resources)
        named_selection = NamedServiceSelection.exact({
            **and_selection.operations, **or_selection.operations})
        named_services = merge_named_service_configs(and_services, or_services)
        if mode == CONTROL_COMPOSITION_OR:
            # A person's accounts are given only by that person: a Control of their own may add one, a Control
            # that is somebody else's never does.
            account_scope = (_union_accounts(card.account_scope, control.account_scope)
                             if _is_the_persons_own(control, card) else normalize_account_scope(card.account_scope))
        else:
            # Descriptor control owns application capability, not the user's
            # provider-account choice. That choice remains on the caller Card
            # and is still enforced by the selected operation's live grants.
            # Any Control that declares the caller account policy says the same.
            account_scope = (
                normalize_account_scope(card.account_scope)
                if agent_descriptor is not None or keeps_caller_accounts(control.properties)
                else _intersect_accounts(card.account_scope, control.account_scope)
            )
    except ControlCardMismatch:
        raise
    except Exception as exc:
        raise ControlCardMismatch("control_card_authority_invalid") from exc
    effective_binding = ControlCardBinding(
        control_id=binding.control_id,
        issuer_ref=binding.issuer_ref,
        issuer_kind=binding.issuer_kind,
        issuer_label=control.issuer_label or binding.issuer_label,
        manage_url=control.manage_url or binding.manage_url,
        control_revision=control.card_revision,
        holder_subject=str(getattr(binding, "holder_subject", "") or ""),
    ) if binding is not None else binding
    joined = dataclasses.replace(
        card,
        operations=(),
        resource_grants=resource_grants,
        resource_operations=resource_operations,
        named_service_operations=named_selection,
        named_services=copy.deepcopy(named_services),
        account_scope=account_scope,
        control_card=effective_binding,
        properties=properties,
        # Only a whole Card carries all that was accepted; what decides a call is joined below, for both.
        **({"resource_acceptance": {**card.resource_acceptance, **control.resource_acceptance}}
           if mode == CONTROL_COMPOSITION_OR and isinstance(card, CardAuthority) else {}),
    )
    own, added = card.accepted_access, control.accepted_access
    if not own and not added:
        return joined
    # A tool ticked on the Card has the yes of the Card; one that only the Control adds has the Control's.
    return joined.with_accepted_access({
        resource: {name: source[resource][name] for name in names
                   for source in (own if name in card.resource_operations.get(resource, ()) else added,)
                   if name in source.get(resource, {})}
        for resource, names in resource_operations.items()})


__all__ = [
    "ControlCardMismatch",
    "effective_card_authority",
    "intersect_card_authority_selection",
]
