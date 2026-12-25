# SPDX-License-Identifier: MIT
# Copyright (c) 2026 Elena Viter

"""Materialize administrator Control Card presets from KDCube agent descriptors."""

from __future__ import annotations

import copy
import dataclasses
import logging
import time
from typing import Any, Iterable, Mapping
from urllib.parse import unquote

from connection_hub.delegated_credentials.agent_capability_control import (
    AGENT_DESCRIPTOR_CARD_EDIT_PROVENANCE_KEY,
    AGENT_DESCRIPTOR_ACCEPTANCE_KIND,
    AGENT_DESCRIPTOR_ISSUER_KIND,
    descriptor_acceptance,
    descriptor_control_properties,
    preserve_descriptor_acceptance,
    resident_selection_properties,
)
from connection_hub.delegated_credentials.agent_capability_policy import (
    AGENT_CAPABILITY_AUTHORITY_PROPERTY,
    AGENT_CAPABILITY_DEFAULTS_PROPERTY,
    AGENT_CAPABILITY_PROJECTION_PROPERTY,
    AGENT_CAPABILITY_SELECTION_PROPERTY,
    AgentCapabilityPolicy,
    AgentCapabilityPolicyError,
    capability_states,
    replace_visible_selection,
)
from connection_hub.delegated_credentials.application_operation_policy import (
    APPLICATION_API_RESOURCE,
    APPLICATION_OPERATIONS_PROPERTY,
    ApplicationOperationPolicyError,
    application_operation_role_policy,
    validate_application_operation_role_policy,
)
from connection_hub.delegated_credentials.application_resources import (
    application_resource,
)
from connection_hub.delegated_credentials.automation_access import (
    ACCESS_SOURCE_AGENT,
    ACCESS_SOURCE_CONTROL,
    AutomationAccessRecord,
    ResolvedCardAuthority,
    _application_policy_refusal,
    _clean,
    _delegate_mutation_refusal,
    _effective_named_service_grants,
    _record_is_credentialless,
    _selection_policy_argument,
    _serving_state_unavailable,
    _subject_from_user,
    card_authority_from_record,
    record_from_card,
)
from connection_hub.delegated_credentials.cards.identity import (
    CARD_KIND_AGENT,
    CARD_KIND_CONTROL,
    is_resident_client_id,
    resident_client_id,
    stable_resident_access_id,
)
from connection_hub.delegated_credentials.cards.model import (
    CARD_STATE_ACTIVE,
    CONTROL_COMPOSITION_AND,
    CardAuthority,
    CardRecordError,
    ControlCardBinding,
    NamedServiceSelection,
)
from connection_hub.delegated_credentials.cards.resolver import CardUnavailable
from connection_hub.delegated_credentials.cards.service import (
    CardCommitFailed,
    CardConflict,
    CardServingUnavailable,
)
from connection_hub.delegated_credentials.catalog.descriptors import (
    next_resource_acceptance,
)
from connection_hub.delegated_credentials.catalog.reconcile import reconcile_selection
from connection_hub.delegated_credentials.catalog.resolver import CatalogUnavailable
from connection_hub.delegated_credentials.caller_writer_gate import CallerWriteRefused
from connection_hub.delegated_credentials.descriptor_agent_card import DescriptorAgentCardRefused
from connection_hub.delegated_credentials.issuer_gate import IssuerWriteRefused
from connection_hub.delegated_credentials.controls.effective import (
    ControlCardMismatch,
    effective_card_authority,
)
from connection_hub.delegated_credentials.conversation_target_policy import (
    CONVERSATION_TARGETS_PROPERTY,
)
from connection_hub.delegated_credentials.controls.descriptor_control import descriptor_control_coordinates
from connection_hub.delegated_credentials.controls.model import (
    control_card_id_for_issuer,
)
from connection_hub.delegated_credentials.controls.snapshot import (
    control_snapshot_refusal,
    reviewed_control_snapshot_properties,
)
from connection_hub.delegated_credentials.conversation_target_policy import (
    CONVERSATION_TARGETS_PROPERTY,
)
from connection_hub.delegated_credentials.object_action_ceiling import (
    bound_ceiling_to_standard_part,
    expand_object_action_ceiling,
    expand_selected_object_action,
    selection_matches,
)
from connection_hub.delegated_credentials.named_service_policy import (
    configured_named_service_operations,
    named_service_policy_for_resource,
    operation_grants,
)
from connection_hub.delegated_credentials.oauth.grants import integration_subject
from connection_hub.delegated_credentials.resource_operations import (
    normalize_resource_operations,
    operation_union,
    resolve_declared_resource_keys,
)


_LOGGER = logging.getLogger(__name__)


def _transaction_refusal(exc: Any) -> dict[str, Any]:
    answer = exc.to_dict()
    answer.setdefault("retryable", False)
    return answer


# A descriptor-synchronized Agent Card is the same portable caller Card used by
# a demand-driven hosted or external agent. Its credential and Card share this
# bounded lifetime. The first agent message after expiry reissues the credential
# on the same Card id and preserves the user's selection in a new revision.
AGENT_CAPABILITY_CARD_LEASE_SECONDS = 7 * 24 * 60 * 60

_STANDARD_CAPABILITY_PARENT_CATEGORIES = (
    "mcp_servers",
    "named_services",
    "resources",
)
_STANDARD_CAPABILITY_CHILD_CATEGORIES = (
    "mcp_tools",
    "named_service_operations",
    "resource_operations",
)


async def _ensure_resident_card_credential(
    service: Any,
    user: Mapping[str, Any],
    record: AutomationAccessRecord,
    *,
    now: int,
) -> tuple[AutomationAccessRecord, bool]:
    """Issue the resident Card's portable credential when it has none live."""

    if record.access_token and record.expires_at > now:
        return record, False
    grants = sorted(
        {
            str(grant).strip()
            for selected in record.resource_grants.values()
            for grant in selected
            if str(grant or "").strip()
        }
    )
    minted = await service._mint_card_credential(
        user,
        grantor_subject=record.grantor_subject,
        client_id=record.client_id,
        access_id=record.access_id,
        grants=grants,
        operations=list(record.operations),
        resource_grants=record.resource_grants,
        resource_operations=record.resource_operations,
        account_scope=record.account_scope,
        identity_scope=record.identity_scope,
        named_services=record.named_services,
        ttl=AGENT_CAPABILITY_CARD_LEASE_SECONDS,
        now=now,
    )
    access_token = _clean(minted.get("access_token"))
    expires_in = int(
        minted.get("expires_in") or AGENT_CAPABILITY_CARD_LEASE_SECONDS
    )
    return (
        dataclasses.replace(
            record,
            access_token=access_token,
            session_id=_clean(minted.get("session_id")),
            expires_at=now + expires_in,
            last_four=access_token[-4:],
            last_issued_at=now,
        ),
        True,
    )


def _strings(value: Any) -> list[str]:
    if isinstance(value, str):
        values = [value]
    elif isinstance(value, (list, tuple, set, frozenset)):
        values = value
    else:
        return []
    return sorted({str(item or "").strip() for item in values if str(item or "").strip()})


def _capability_children(
    policy: AgentCapabilityPolicy | None,
    category: str,
    parent: str,
) -> set[str]:
    if policy is None:
        return set()
    prefix = f"{parent}/"
    return {
        unquote(value[len(prefix) :])
        for value in policy.capabilities.get(category, ())
        if value.startswith(prefix)
    }


def _operation_matches(declared: str, operation: str) -> bool:
    return declared == "*" or operation == declared or operation.startswith(
        f"{declared}."
    )


_NAMED_SERVICE_OUTER_OPERATION = {
    "provider.about": "named_services_about",
    "provider.capabilities": "named_services_capabilities",
    "object.list": "named_services_list",
    "object.search": "named_services_search",
    "object.get": "named_services_get",
    "object.schema": "named_services_schema",
    "object.upsert": "named_services_upsert",
    "object.host_file": "named_services_host_file",
    "object.action": "named_services_action",
    "object.delete": "named_services_delete",
}


def _named_service_outer_operations(
    inner_operations: Iterable[str],
    offered_operations: Iterable[str],
) -> set[str]:
    """Map selected inner operations to their exact MCP bridge operations."""

    offered = {
        str(operation or "").strip()
        for operation in offered_operations
        if str(operation or "").strip()
    }
    selected: set[str] = set()
    for operation in sorted({
        str(value or "").strip()
        for value in inner_operations
        if str(value or "").strip()
    }):
        family = "object.action" if operation.startswith("object.action.") else operation
        bridge = _NAMED_SERVICE_OUTER_OPERATION.get(family)
        if bridge in offered:
            selected.add(bridge)
        elif "named_services_call" in offered:
            # Some providers expose only the generic bridge. The inner Card
            # boundary still carries the exact operation it may invoke.
            selected.add("named_services_call")
    return selected


def _named_operation_grants(
    named_services: Mapping[str, Any],
    namespace: str,
) -> dict[str, set[str]]:
    namespaces = named_services.get("namespaces")
    if not isinstance(namespaces, Mapping):
        return {}
    raw_namespace = next(
        (
            value
            for name, value in namespaces.items()
            if str(name or "").strip().lower().rstrip(":") == namespace
            and isinstance(value, Mapping)
        ),
        None,
    )
    if not isinstance(raw_namespace, Mapping):
        return {}
    result: dict[str, set[str]] = {}
    tools = raw_namespace.get("tools")
    if not isinstance(tools, Mapping):
        return result
    for tool_name, raw_tool in tools.items():
        if not isinstance(raw_tool, Mapping):
            continue
        nested = raw_tool.get("operations")
        if isinstance(nested, Mapping) and nested:
            for operation, raw_policy in nested.items():
                name = str(operation or "").strip()
                if name:
                    result[name] = operation_grants(
                        raw_policy if isinstance(raw_policy, Mapping) else {},
                        raw_tool,
                    )
            continue
        name = str(raw_tool.get("operation") or tool_name or "").strip()
        if name:
            result[name] = operation_grants(raw_tool, {})
    return result


def _merge_authority_map(
    base: Mapping[str, Iterable[str]],
    extra: Mapping[str, Iterable[str]],
) -> dict[str, list[str]]:
    merged = {key: set(_strings(values)) for key, values in dict(base or {}).items()}
    for key, values in dict(extra or {}).items():
        merged.setdefault(str(key), set()).update(_strings(values))
    return {key: sorted(values) for key, values in merged.items() if values}


def _merge_named_authority(
    base: Mapping[str, Any] | str | None,
    extra: Mapping[str, Any],
) -> Mapping[str, Any] | str:
    if base == "*":
        return "*"
    merged: dict[str, dict[str, list[str]]] = {}
    for source in (base or {}, extra or {}):
        if not isinstance(source, Mapping):
            continue
        for resource, namespaces in source.items():
            if not isinstance(namespaces, Mapping):
                continue
            for namespace, operations in namespaces.items():
                selected = merged.setdefault(str(resource), {}).setdefault(
                    str(namespace), []
                )
                raw_operations = (
                    [operations]
                    if isinstance(operations, str)
                    else operations
                    if isinstance(operations, (list, tuple, set, frozenset))
                    else ()
                )
                for operation in raw_operations:
                    value = str(operation or "").strip()
                    if value and value not in selected:
                        selected.append(value)
    return {
        resource: {
            namespace: operations
            for namespace, operations in namespaces.items()
            if operations
        }
        for resource, namespaces in merged.items()
        if any(namespaces.values())
    }


def _resolved_from_card(authority: CardAuthority) -> ResolvedCardAuthority:
    """Use a live Control Card as the preset for a newly attached Agent Card."""

    return ResolvedCardAuthority(
        resource_grants={
            resource: list(grants)
            for resource, grants in authority.resource_grants.items()
        },
        resource_operations={
            resource: list(operations)
            for resource, operations in authority.resource_operations.items()
        },
        operations=list(authority.operations),
        named_service_operations=authority.named_service_operations,
        named_services=copy.deepcopy(dict(authority.named_services or {})),
        account_scope={},
        identity_scope=authority.identity_scope,
        properties=copy.deepcopy(dict(authority.properties or {})),
    )


def _bound_standard_authority_to_control(
    *,
    selected: ResolvedCardAuthority,
    selection: AgentCapabilityPolicy,
    control: CardAuthority,
    binding: ControlCardBinding,
    access_id: str,
    client_id: str,
    delegate_subject: str,
) -> ResolvedCardAuthority:
    """Cap a positive Agent selection with the current live Control Card."""

    candidate = CardAuthority(
        access_id=access_id,
        client_id=client_id,
        grantor_subject=control.grantor_subject,
        delegate_subject=delegate_subject,
        source=ACCESS_SOURCE_AGENT,
        card_kind=CARD_KIND_AGENT,
        resource_grants={
            resource: tuple(grants)
            for resource, grants in selected.resource_grants.items()
        },
        resource_operations={
            resource: tuple(operations)
            for resource, operations in selected.resource_operations.items()
        },
        named_service_operations=selected.named_service_operations,
        named_services=copy.deepcopy(selected.named_services),
        identity_scope=selected.identity_scope or control.identity_scope or "grantor",
        control_card=binding,
        properties=resident_selection_properties({}, selection=selection),
    )
    bounded = effective_card_authority(candidate, control)
    return ResolvedCardAuthority(
        resource_grants={
            resource: list(grants)
            for resource, grants in bounded.resource_grants.items()
        },
        resource_operations={
            resource: list(operations)
            for resource, operations in bounded.resource_operations.items()
        },
        operations=list(operation_union(bounded.resource_operations)),
        named_service_operations=bounded.named_service_operations,
        named_services=copy.deepcopy(dict(bounded.named_services or {})),
        account_scope={},
        identity_scope=bounded.identity_scope or "grantor",
    )


def _defaults_cover_control_standard_authority(
    *,
    authority: AgentCapabilityPolicy,
    defaults: AgentCapabilityPolicy,
) -> bool:
    """Whether Control defaults select its complete standard Card authority."""

    if authority.resource != defaults.resource:
        raise AgentCapabilityPolicyError("agent_capability_resource_mismatch")
    for category in _STANDARD_CAPABILITY_PARENT_CATEGORIES:
        if set(defaults.capabilities.get(category, ())) != set(
            authority.capabilities.get(category, ())
        ):
            return False
    for category in _STANDARD_CAPABILITY_CHILD_CATEGORIES:
        if category in defaults.capabilities and set(
            defaults.capabilities.get(category, ())
        ) != set(authority.capabilities.get(category, ())):
            return False
    return True


def _reset_standard_authority(
    *,
    resident: AutomationAccessRecord,
    control: AutomationAccessRecord,
    materialize_control: bool,
) -> dict[str, Any]:
    """Replace Control-managed resources while preserving user-owned state."""

    managed_resource_keys = (
        set(control.resource_grants)
        | set(control.resource_operations)
        | set(control.named_service_operations.operations)
    )
    resource_grants = {
        resource: tuple(grants)
        for resource, grants in resident.resource_grants.items()
        if resource not in managed_resource_keys
    }
    resource_operations = {
        resource: tuple(operations)
        for resource, operations in resident.resource_operations.items()
        if resource not in managed_resource_keys
    }
    if materialize_control:
        resource_grants.update(
            {
                resource: tuple(grants)
                for resource, grants in control.resource_grants.items()
            }
        )
        resource_operations.update(
            {
                resource: tuple(operations)
                for resource, operations in control.resource_operations.items()
            }
        )

    resident_named = resident.named_service_operations.to_stored()
    preserved_named = (
        {
            resource: copy.deepcopy(namespaces)
            for resource, namespaces in resident_named.items()
            if resource not in managed_resource_keys
        }
        if isinstance(resident_named, Mapping)
        else {}
    )
    if materialize_control:
        control_named = control.named_service_operations.to_stored()
        if isinstance(control_named, Mapping):
            preserved_named.update(copy.deepcopy(dict(control_named)))
            named_service_operations = NamedServiceSelection.exact(preserved_named)
        elif control_named == "*":
            named_service_operations = NamedServiceSelection.all()
        else:
            named_service_operations = NamedServiceSelection.exact(preserved_named)
    else:
        named_service_operations = NamedServiceSelection.exact(preserved_named)

    acceptance = {
        resource: evidence
        for resource, evidence in dict(resident.resource_acceptance or {}).items()
        if resource not in managed_resource_keys
    }
    if materialize_control:
        acceptance.update(
            {
                resource: evidence
                for resource, evidence in dict(control.resource_acceptance or {}).items()
                if resource in resource_grants
            }
        )
    return {
        "operations": operation_union(resource_operations),
        "resource_grants": resource_grants,
        "resource_operations": resource_operations,
        "named_service_operations": named_service_operations,
        "named_services": (
            copy.deepcopy(dict(control.named_services or {}))
            if materialize_control
            else {}
        ),
        "resource_acceptance": acceptance,
    }


def _descriptor_standard_maps(
    *,
    catalog_config: Any,
    descriptor_payload: Mapping[str, Any],
    selection: AgentCapabilityPolicy | None,
) -> tuple[dict[str, list[str]], dict[str, list[str]], dict[str, Any]]:
    """Resolve consumer requests through the active provider-owned catalog.

    The descriptor's standard part always counts. An administrator's narrowing
    lives only in the stored Control Card; a descriptor payload marked
    ``standard_authority_overridden`` (sent by an SDK that still read a bundle
    props override) no longer replaces it.
    """

    request = descriptor_payload.get("standard_authority")
    if request is None:
        return {}, {}, {}
    if not isinstance(request, Mapping):
        raise ValueError("agent_descriptor_standard_authority_invalid")

    grants: dict[str, set[str]] = {}
    operations: dict[str, set[str]] = {}
    named: dict[str, dict[str, set[str]]] = {}

    selected_servers = (
        set(selection.capabilities.get("mcp_servers", ()))
        if selection is not None
        else None
    )
    for raw in request.get("resources") or ():
        if not isinstance(raw, Mapping):
            raise ValueError("agent_descriptor_resource_request_invalid")
        server_id = str(raw.get("server_id") or "").strip()
        resource = str(raw.get("resource") or "").strip()
        if not server_id or not resource:
            raise ValueError("agent_descriptor_resource_request_invalid")
        if selected_servers is not None and server_id not in selected_servers:
            continue
        configured = catalog_config.card_selector_config(resource)
        if configured is None:
            raise ValueError(f"unknown delegated resource: {resource}")
        resource_key = str(configured.resource or "").strip()
        offered_tools = {
            str(tool.name or "").strip(): tool
            for tool in configured.tools or ()
            if str(tool.name or "").strip()
        }
        requested = _strings(raw.get("operations"))
        if selection is not None and "mcp_tools" in selection.capabilities:
            selected_tools = _capability_children(selection, "mcp_tools", server_id)
            requested = [name for name in requested if name == "*" or name in selected_tools]
            if "*" in _strings(raw.get("operations")):
                requested = sorted(selected_tools)
        selected_operations = (
            sorted(offered_tools)
            if "*" in requested
            else requested
        )
        unknown = sorted(set(selected_operations) - set(offered_tools))
        if unknown:
            raise ValueError(
                f"unknown delegated operation(s) for {resource_key!r}: "
                + ", ".join(unknown)
            )
        selected_grants = set(_strings(raw.get("grants")))
        for operation in selected_operations:
            selected_grants.update(offered_tools[operation].grants or ())
        allowed_grants = set(catalog_config.resource_grants(resource_key))
        if not selected_grants.issubset(allowed_grants):
            raise ValueError(f"delegated resource grants invalid for {resource_key!r}")
        if selected_grants:
            grants.setdefault(resource_key, set()).update(selected_grants)
        if selected_operations:
            operations.setdefault(resource_key, set()).update(selected_operations)

    requested_namespaces = request.get("named_services") or ()
    selected_namespaces = (
        set(selection.capabilities.get("named_services", ()))
        if selection is not None
        else None
    )
    for raw in requested_namespaces:
        if not isinstance(raw, Mapping):
            raise ValueError("agent_descriptor_named_service_request_invalid")
        namespace = str(raw.get("namespace") or "").strip().lower().rstrip(":")
        if not namespace:
            raise ValueError("agent_descriptor_named_service_request_invalid")
        if selected_namespaces is not None and namespace not in selected_namespaces:
            continue
        declared = _strings(raw.get("operations"))
        selected_inner = (
            _capability_children(
                selection, "named_service_operations", namespace
            )
            if selection is not None
            and "named_service_operations" in selection.capabilities
            else None
        )
        candidates: list[tuple[Any, set[str], dict[str, set[str]]]] = []
        for configured in catalog_config.resources:
            if not isinstance(configured.named_services, Mapping):
                continue
            offered = configured_named_service_operations(configured.named_services)
            if namespace not in offered:
                continue
            matched = {
                operation
                for operation in offered[namespace]
                if any(_operation_matches(wanted, operation) for wanted in declared)
                and (
                    selected_inner is None
                    or any(
                        selection_matches(selected_inner)(wanted, operation)
                        for wanted in selected_inner
                    )
                )
            }
            if matched:
                candidates.append(
                    (
                        configured,
                        matched,
                        _named_operation_grants(configured.named_services, namespace),
                    )
                )
        if len(candidates) != 1:
            raise ValueError(
                f"named-service namespace {namespace!r} resolves to "
                f"{len(candidates)} catalog resources"
            )
        configured, matched, grants_by_operation = candidates[0]
        resource_key = str(configured.resource or "").strip()
        resource_grants = grants.setdefault(resource_key, set())
        for operation in matched:
            resource_grants.update(grants_by_operation.get(operation, ()))
        operations.setdefault(resource_key, set()).update(
            _named_service_outer_operations(
                matched,
                (tool.name for tool in configured.tools or ()),
            )
        )
        named.setdefault(resource_key, {}).setdefault(namespace, set()).update(matched)

    return (
        {resource: sorted(values) for resource, values in grants.items() if values},
        {resource: sorted(values) for resource, values in operations.items() if values},
        {
            resource: {
                namespace: sorted(values)
                for namespace, values in namespaces.items()
                if values
            }
            for resource, namespaces in named.items()
            if any(namespaces.values())
        },
    )


async def resolve_descriptor_control_ceiling(
    service: Any,
    *,
    active: Any,
    owner_subject: str,
    resource_grants: Mapping[str, Any],
    resource_operations: Mapping[str, Any] | None,
    named_service_operations: Mapping[str, Any] | str | None,
    properties: Mapping[str, Any],
) -> "ResolvedCardAuthority":
    """Resolve the descriptor Control ceiling: a credentialless Card.

    A Control Card has no credential and no account binding, so a named-service
    operation is backed only by the door grants it names. This entry point has
    no account parameter on purpose: an account binding never widens a ceiling.
    The agent's own Card resolves through ``resolve_agent_card_standard_authority``.
    """

    return await _resolve_descriptor_standard_authority(
        service, active=active, owner_subject=owner_subject, resource_grants=resource_grants,
        resource_operations=resource_operations, named_service_operations=named_service_operations,
        properties=properties, operation_grants=lambda resource, door, config: list(door),
    )


async def resolve_agent_card_standard_authority(
    service: Any,
    *,
    active: Any,
    owner_subject: str,
    resource_grants: Mapping[str, Any],
    resource_operations: Mapping[str, Any] | None,
    named_service_operations: Mapping[str, Any] | str | None,
    properties: Mapping[str, Any],
    account_scope: Mapping[str, Any],
) -> "ResolvedCardAuthority":
    """Resolve a descriptor agent's own Card, which carries an account binding.

    A named-service operation is backed by its door grants or by a
    provider-backed grant bound on ``account_scope``, exactly as a Card Save
    decides it (``_effective_named_service_grants``; delegated-cards.md,
    "Projection into a saved card"). ``account_scope`` is required: pass the
    Card's binding, or ``{}`` when it binds no account. The ceiling has its own
    entry point, which counts door grants only: a ceiling resolved like a Card
    would refuse Cards that Save and consent accept.
    """

    return await _resolve_descriptor_standard_authority(
        service, active=active, owner_subject=owner_subject, resource_grants=resource_grants,
        resource_operations=resource_operations, named_service_operations=named_service_operations,
        properties=properties,
        operation_grants=lambda resource, door, config: _effective_named_service_grants(
            door, account_scope=account_scope, required=config.resource_grants(resource)),
    )


async def _resolve_descriptor_standard_authority(
    service: Any,
    *,
    active: Any,
    owner_subject: str,
    resource_grants: Mapping[str, Any],
    resource_operations: Mapping[str, Any] | None,
    named_service_operations: Mapping[str, Any] | str | None,
    properties: Mapping[str, Any],
    operation_grants: Any,
) -> "ResolvedCardAuthority":
    """The shared primitive: resolve and check descriptor standard authority.

    It knows nothing about whose Card this is. ``operation_grants(resource,
    door_grants, catalog_config)`` returns the grants that back a named-service
    operation on that resource; the two entry points above decide it.

    A Control Card only narrows a participant Card. Its exact ceiling may
    therefore name authority the current user does not hold; intersection
    can never contribute that authority. The catalog still validates every
    resource, claim, operation, role, and named-service entry.
    """

    catalog_config = await service._catalog_config(
        active,
        owner_subject=owner_subject,
    )
    selected_grants = service._resource_grants(resource_grants)
    selected_grants, _host_pinned = service._declared_resource_keys(
        catalog_config,
        selected_grants,
    )
    if not selected_grants:
        return ResolvedCardAuthority(
            named_service_operations=NamedServiceSelection.none(),
            properties=copy.deepcopy(dict(properties)),
        )

    try:
        selected_operations = normalize_resource_operations(resource_operations or {})
        selected_operations, _rewritten = resolve_declared_resource_keys(
            catalog_config,
            selected_operations,
        )
        selection = service._named_service_operation_selection(named_service_operations)
        if selection is None or selection.is_unknown:
            selection = NamedServiceSelection.none()
        selection = service._declared_named_service_selection(
            catalog_config,
            selection,
        )
    except (CardRecordError, ValueError) as exc:
        return ResolvedCardAuthority(
            error={
                "ok": False,
                "error": "agent_descriptor_authority_invalid",
                "message": str(exc),
                "status": 400,
            }
        )

    reconciled = reconcile_selection(
        resource_grants=selected_grants,
        resource_operations=selected_operations,
        named_service_operations=selection,
        active=active,
        config=catalog_config,
    )
    selected_grants = reconciled.resource_grants
    selected_operations = reconciled.resource_operations
    selection = reconciled.named_service_operations
    selected_resources = list(selected_grants)
    try:
        resource_pairs = service._configured_resource_pairs(
            selected_resources,
            config=catalog_config,
        )
    except ValueError as exc:
        return ResolvedCardAuthority(
            error={
                "ok": False,
                "error": "agent_descriptor_authority_invalid",
                "message": str(exc),
                "status": 400,
            }
        )

    try:
        if APPLICATION_API_RESOURCE in selected_grants:
            application_policy = application_operation_role_policy(
                properties,
                resource_grants=selected_grants,
            )
            if application_policy is None:
                raise ApplicationOperationPolicyError(
                    "application_operation_policy_required"
                )
            validate_application_operation_role_policy(
                application_policy,
                selected_operations=selected_operations.get(
                    APPLICATION_API_RESOURCE,
                    (),
                ),
                allowed_roles=catalog_config.resource_grants(APPLICATION_API_RESOURCE),
            )
    except ApplicationOperationPolicyError as exc:
        return ResolvedCardAuthority(error=_application_policy_refusal(exc))

    identity_scopes = {
        _clean(getattr(row, "identity_scope", "") or "grantor")
        for _, row in resource_pairs
    }
    if len(identity_scopes) > 1:
        return ResolvedCardAuthority(
            error={
                "ok": False,
                "error": "agent_descriptor_identity_scope_conflict",
                "identity_scopes": sorted(identity_scopes),
                "status": 400,
            }
        )

    named_services: dict[str, Any] = {}
    for resource, row in resource_pairs:
        row_named_services = getattr(row, "named_services", None)
        if not isinstance(row_named_services, Mapping):
            continue
        try:
            selected_policy = named_service_policy_for_resource(
                named_services=row_named_services,
                resource=resource,
                selection=_selection_policy_argument(selection),
                grants=operation_grants(resource, selected_grants.get(resource, ()), catalog_config),
            )
        except ValueError as exc:
            return ResolvedCardAuthority(
                error={
                    "ok": False,
                    "error": "agent_descriptor_authority_invalid",
                    "message": str(exc),
                    "status": 400,
                }
            )
        named_services = service._merge_named_service_configs(
            named_services,
            selected_policy,
        )

    return ResolvedCardAuthority(
        resource_grants=selected_grants,
        resource_operations=selected_operations,
        operations=list(operation_union(selected_operations)),
        named_service_operations=selection,
        named_services=named_services,
        account_scope={},
        identity_scope=next(iter(identity_scopes), "grantor"),
        properties=copy.deepcopy(dict(properties)),
        reconciled=reconciled,
    )


_SINGLE_CHOICE_DEFAULT_CATEGORIES = ("models", "instruction_profiles")


def _fill_missing_single_choice_defaults(
    current: AgentCapabilityPolicy,
    defaults: AgentCapabilityPolicy,
) -> AgentCapabilityPolicy:
    """Inherit a missing singleton default without replacing a user choice."""

    if current.resource != defaults.resource:
        raise AgentCapabilityPolicyError("agent_capability_resource_mismatch")
    capabilities = dict(current.capabilities)
    for category in _SINGLE_CHOICE_DEFAULT_CATEGORIES:
        if capabilities.get(category):
            continue
        values = defaults.capabilities.get(category, ())
        if len(values) > 1:
            raise AgentCapabilityPolicyError(
                "agent_capability_single_choice_default_invalid"
            )
        if values:
            capabilities[category] = values
    return AgentCapabilityPolicy(
        resource=current.resource,
        capabilities=capabilities,
    )


async def _commit_publication(
    service: Any, control: CardAuthority, *, existing_control: Any, resolved: Any,
) -> dict[str, Any]:
    """Write the shared descriptor Control alone, compare-and-set on its revision.

    The caller re-read the descriptor authority under the deployment's shared
    lock, so the publication that commits last carries the newest descriptor.
    A concurrent publication of the same revision makes this one a no-op. The
    write is the application's own (its holder is the actor) and meets every
    configured issuer and caller gate, as the sync's Control write did before.
    """

    import secrets

    from connection_hub.delegated_credentials.caller_writer_gate import (
        caller_write_outcome, caller_writer_before_commit,
    )

    record = record_from_card(control)
    holder = {"user_id": control.grantor_subject}
    request_id = secrets.token_urlsafe(18)
    expected = existing_control.card_revision if existing_control is not None else 0
    issuer_request = caller_request = None
    before_commit = None
    try:
        if existing_control is None:
            if service._issuer_managed(record):
                raise DescriptorAgentCardRefused("agent_descriptor_control_creation_authority_unsupported")
        else:
            before_commit, issuer_request = await service._issuer_before_commit(
                existing_control, holder, action="update", candidate=control.to_dict(), request_id=request_id,
                context_ref="", decision=None)
            if before_commit is None:
                before_commit, caller_request = await caller_writer_before_commit(
                    getattr(service, "_caller_writers", None), card_authority_from_record(existing_control),
                    actor_subject=control.grantor_subject, action="update", candidate=control.to_dict(),
                    request_id=request_id, context_ref="")
    except DescriptorAgentCardRefused as exc:
        return _transaction_refusal(exc)
    except (CallerWriteRefused, IssuerWriteRefused) as exc:
        return {"retryable": False, **exc.to_dict()}
    gate = (issuer_request or caller_request)

    async def outcome(state: str, revision: int) -> None:
        await service._issuer_outcome(issuer_request, state=state, card_revision=revision)
        await caller_write_outcome(getattr(service, "_caller_writers", None), caller_request,
                                   state=state, card_revision=revision)

    try:
        guard = ({"before_commit": before_commit, "expected_issuer_digest": gate.change_digest}
                 if before_commit is not None else {})
        await service._persist_record(record, expected_revision=expected, **guard)
    except CardServingUnavailable as exc:
        await outcome("committed", control.card_revision)
        return _serving_state_unavailable(exc)
    except (CallerWriteRefused, IssuerWriteRefused) as exc:
        await outcome("refused", expected)
        return {"retryable": False, **exc.to_dict()}
    except CardConflict as exc:
        await outcome("refused", expected)
        current = await service._load_record_any_state(control.access_id, grantor_subject=control.grantor_subject)
        evidence = (dict(current[0].resource_acceptance or {}).get(control.issuer_ref)
                    if current is not None else None)
        wanted = dict(control.resource_acceptance or {}).get(control.issuer_ref)
        if evidence is not None and wanted is not None and (evidence.revision, evidence.digest) == (
                wanted.revision, wanted.digest):
            return {"ok": True, "resource": control.issuer_ref, "control_changed": False,
                    "control_card": current[0].to_public_dict()}
        return {"ok": False, "error": "agent_descriptor_control_publication_conflict",
                "reason": getattr(exc, "reason", ""), "retryable": True, "status": 409}
    except (CardUnavailable, CardCommitFailed) as exc:
        await outcome("refused", expected)
        return {"ok": False, "error": "agent_descriptor_control_not_committed",
                "reason": getattr(exc, "reason", ""), "retryable": True, "status": 503}
    await outcome("committed", control.card_revision)
    return {"ok": True, "resource": control.issuer_ref, "control_changed": True,
            "control_card": record.to_public_dict(),
            "pruned": (resolved.reconciled.to_public_dict() if resolved.reconciled is not None
                       else {"resources": [], "claims": [], "named_service_operations": []})}


async def publish_agent_descriptor_control(service: Any, **descriptor: Any) -> dict[str, Any]:
    """Publish one agent's descriptor Control for every user of the agent.

    Called by the application's deployment (never on a user's behalf) with the
    same descriptor arguments a sync carries. It writes only the shared Control
    under the application holder; it never touches any Agent Card.
    """

    # A descriptor without its own capability_defaults seeds the Control's
    # defaults from the default selection it carries; no Agent Card is written.
    for key in ("replace_selection", "selected_resource_grants",
                "selected_resource_operations", "selected_named_service_operations"):
        descriptor.pop(key, None)
    return await sync_agent_capability_control(service, {}, _publication=True, **descriptor)


async def sync_agent_capability_control(
    service: Any,
    user: Mapping[str, Any],
    *,
    application: str,
    agent_id: str,
    descriptor_revision: str,
    descriptor_payload: Mapping[str, Any],
    capability_authority: Mapping[str, Any],
    capability_metadata: Mapping[str, Any] | None = None,
    capability_catalog: Mapping[str, Any] | None = None,
    selected_capabilities: Mapping[str, Any] | None = None,
    replace_selection: bool = False,
    conversation_target_resources: Iterable[str] = (),
    resource_grants: Mapping[str, Any] | None = None,
    resource_operations: Mapping[str, Any] | None = None,
    named_service_operations: Mapping[str, Any] | str | None = None,
    selected_resource_grants: Mapping[str, Any] | None = None,
    selected_resource_operations: Mapping[str, Any] | None = None,
    selected_named_service_operations: Mapping[str, Any] | str | None = None,
    properties: Mapping[str, Any] | None = None,
    issuer_label: str = "",
    manage_url: str = "",
    _publication: bool = False,
) -> dict[str, Any]:
    """Materialize one descriptor as an administrator Control Card preset.

    The Control Card and per-user Agent Card have stable ids. A new descriptor
    revision rematerializes the preset; repeated sync of the same revision
    preserves administrator edits. The Agent Card changes only on first
    attachment or explicit replacement, so new capabilities stay unselected.
    """

    # The Control is one per agent, under its application holder. Only the
    # publication writes it; a user's sync reads it and writes only that user's
    # Agent Card.
    grantor_subject = "" if _publication else _subject_from_user(user)
    if not _publication:
        if not grantor_subject:
            return {
                "ok": False,
                "error": "delegated_access_requires_authenticated_user",
            }
        refusal = _delegate_mutation_refusal(user)
        if refusal is not None:
            return refusal
    if not isinstance(descriptor_payload, Mapping):
        return {
            "ok": False,
            "error": "agent_descriptor_payload_invalid",
            "status": 400,
        }

    try:
        agent_resource = application_resource(
            tenant=service._tenant,
            project=service._project,
            application=application,
            agent=agent_id,
        )
        authority = AgentCapabilityPolicy.from_property(capability_authority)
        if authority.resource != agent_resource:
            raise AgentCapabilityPolicyError("agent_capability_resource_mismatch")
        catalog = (
            AgentCapabilityPolicy.from_property(capability_catalog)
            if capability_catalog is not None
            else authority
        )
        if catalog.resource != agent_resource:
            raise AgentCapabilityPolicyError("agent_capability_resource_mismatch")
        requested_selection = (
            AgentCapabilityPolicy.from_property(selected_capabilities)
            if selected_capabilities is not None
            else None
        )
        if (
            requested_selection is not None
            and requested_selection.resource != agent_resource
        ):
            raise AgentCapabilityPolicyError("agent_capability_resource_mismatch")
        raw_descriptor_defaults = descriptor_payload.get("capability_defaults")
        control_defaults = (
            AgentCapabilityPolicy.from_property(raw_descriptor_defaults)
            if isinstance(raw_descriptor_defaults, Mapping)
            else requested_selection
        )
        if control_defaults is not None and control_defaults.resource != agent_resource:
            raise AgentCapabilityPolicyError("agent_capability_resource_mismatch")
        descriptor_properties = descriptor_control_properties(
            authority=authority,
            defaults=control_defaults,
            metadata=capability_metadata,
            targets=conversation_target_resources,
        )
        extra_properties = copy.deepcopy(dict(properties or {}))
        reserved = set(extra_properties) & set(descriptor_properties)
        if reserved:
            raise AgentCapabilityPolicyError("agent_descriptor_reserved_property")
        descriptor_properties = {
            **extra_properties,
            **descriptor_properties,
        }
    except (AgentCapabilityPolicyError, ValueError) as exc:
        return {
            "ok": False,
            "error": getattr(exc, "reason", "agent_descriptor_invalid"),
            "message": str(exc),
            "status": 400,
        }

    try:
        active = await service._active_catalog()
        catalog_version = service._version_of(active)
        catalog_config = await service._catalog_config(
            active,
            owner_subject=grantor_subject,
        )
        # The shared Control never holds a user's own connectors: the descriptor's
        # resource families admit them on the exact edge. Its ceiling therefore
        # reads the catalog without any person's overlay.
        control_config = await service._catalog_config(active)
        # The capability ceiling, the descriptive catalog and the defaults
        # read object.action by the same rule as the standard part below.
        authority = expand_object_action_ceiling(authority, catalog_config)
        catalog = expand_object_action_ceiling(catalog, catalog_config)
        control_defaults = expand_object_action_ceiling(control_defaults, catalog_config)
        # A selection lists its actions; the parent beside them is only the call.
        requested_selection = expand_selected_object_action(requested_selection, catalog_config)
        descriptor_properties = {
            **descriptor_properties,
            **descriptor_control_properties(
                authority=authority,
                defaults=control_defaults,
                metadata=capability_metadata,
                targets=conversation_target_resources,
            ),
        }
        descriptor_grants, descriptor_operations, descriptor_named = (
            _descriptor_standard_maps(
                catalog_config=control_config,
                descriptor_payload=descriptor_payload,
                selection=None,
            )
        )
        control_grants = _merge_authority_map(
            resource_grants or {},
            descriptor_grants,
        )
        control_operations = _merge_authority_map(
            resource_operations or {},
            descriptor_operations,
        )
        control_named = _merge_named_authority(
            named_service_operations,
            descriptor_named,
        )
        # The descriptor Control ceiling: credentialless, door grants only.
        resolved = await resolve_descriptor_control_ceiling(
            service,
            active=active,
            owner_subject="",
            resource_grants=control_grants,
            resource_operations=control_operations,
            named_service_operations=control_named,
            properties=descriptor_properties,
        )
        selected_standard = None
        if any(
            value is not None
            for value in (
                selected_resource_grants,
                selected_resource_operations,
                selected_named_service_operations,
            )
        ) or (requested_selection is not None and not _publication):
            default_grants, default_operations, default_named = (
                _descriptor_standard_maps(
                    catalog_config=catalog_config,
                    descriptor_payload=descriptor_payload,
                    selection=requested_selection,
                )
                if requested_selection is not None
                else ({}, {}, {})
            )
            # The agent's requested selection. No agent Card is loaded at this
            # point, so no account binding is known: its door grants come from the
            # explicit request and the descriptor maps. The Card's own binding is
            # applied when the Card is projected and aligned below.
            selected_standard = await resolve_agent_card_standard_authority(
                service,
                account_scope={},
                active=active,
                owner_subject=grantor_subject,
                resource_grants=_merge_authority_map(
                    selected_resource_grants or {},
                    default_grants,
                ),
                resource_operations=_merge_authority_map(
                    selected_resource_operations or {},
                    default_operations,
                ),
                named_service_operations=_merge_named_authority(
                    selected_named_service_operations,
                    default_named,
                ),
                properties=descriptor_properties,
            )
    except (AgentCapabilityPolicyError, ValueError) as exc:
        return {
            "ok": False,
            "error": getattr(exc, "reason", "agent_descriptor_authority_invalid"),
            "message": str(exc),
            "status": 400,
        }
    except CatalogUnavailable as exc:
        return {
            "ok": False,
            "error": "delegated_catalog_unavailable",
            "reason": exc.reason,
            "retryable": True,
            "status": 503,
        }
    if resolved.error is not None:
        return resolved.error
    if selected_standard is not None and selected_standard.error is not None:
        return selected_standard.error

    # The capability ceiling never exceeds the standard part it describes,
    # so an administrator override narrows both parts of the Control alike.
    bounded_authority = bound_ceiling_to_standard_part(authority, resolved.named_service_operations)
    if bounded_authority is not authority:
        authority = bounded_authority
        descriptor_properties = {
            **descriptor_properties,
            **descriptor_control_properties(
                authority=authority,
                defaults=control_defaults,
                metadata=capability_metadata,
                targets=conversation_target_resources,
            ),
        }
        resolved = dataclasses.replace(
            resolved,
            properties={**dict(resolved.properties or {}), **descriptor_properties},
        )

    descriptor_evidence_payload = {
        "descriptor": copy.deepcopy(dict(descriptor_payload)),
        "capability_authority": authority.to_property(),
        "capability_metadata": copy.deepcopy(dict(capability_metadata or {})),
        "conversation_targets": list(
            descriptor_properties.get(CONVERSATION_TARGETS_PROPERTY) or []
        ),
        "resource_grants": copy.deepcopy(resolved.resource_grants),
        "resource_operations": copy.deepcopy(resolved.resource_operations),
        "named_service_operations": (resolved.named_service_operations.to_stored()),
    }
    try:
        descriptor_evidence = descriptor_acceptance(
            authority=authority,
            descriptor_revision=descriptor_revision,
            descriptor_payload=descriptor_evidence_payload,
        )
    except AgentCapabilityPolicyError as exc:
        return {"ok": False, "error": exc.reason, "status": 400}

    coordinates = descriptor_control_coordinates(agent_resource)
    control_holder, control_id = coordinates.holder_subject, coordinates.control_id
    legacy_control_id = (
        control_card_id_for_issuer(AGENT_DESCRIPTOR_ISSUER_KIND, agent_resource, grantor_subject=grantor_subject)
        if grantor_subject else ""
    )
    try:
        loaded_control = await service._load_record_any_state(
            control_id,
            grantor_subject=control_holder,
        )
    except CardUnavailable as exc:
        return {
            "ok": False,
            "error": "control_card_unavailable",
            "reason": exc.reason,
            "retryable": True,
            "status": 503,
        }
    existing_control = loaded_control[0] if loaded_control is not None else None
    if loaded_control is not None and loaded_control[1] != CARD_STATE_ACTIVE:
        return {
            "ok": False,
            "error": "agent_descriptor_control_not_active",
            "status": 409,
        }
    if existing_control is not None and (
        not _record_is_credentialless(existing_control)
        or existing_control.issuer_kind != AGENT_DESCRIPTOR_ISSUER_KIND
        or existing_control.issuer_ref != agent_resource
    ):
        return {
            "ok": False,
            "error": "agent_descriptor_control_identity_conflict",
            "status": 409,
        }

    now = int(time.time())
    existing_descriptor = (
        dict(existing_control.resource_acceptance or {}).get(agent_resource)
        if existing_control is not None
        else None
    )
    same_descriptor_revision = (
        existing_descriptor is not None
        and existing_descriptor.kind == AGENT_DESCRIPTOR_ACCEPTANCE_KIND
        and existing_descriptor.revision == descriptor_revision
    )
    descriptor_is_current = (
        same_descriptor_revision
        and existing_descriptor.digest == descriptor_evidence.digest
    )
    # A Control is pinned to the catalog it was published under. Another
    # application's deployment can change the active catalog without touching
    # this descriptor; such a Control is no longer current either, or every
    # sync of this agent would meet a catalog conflict that no publication of
    # the unchanged descriptor ever clears.
    control_is_current = (
        descriptor_is_current
        and existing_control is not None
        and _clean(existing_control.catalog_version) == _clean(catalog_version)
    )
    if not _publication:
        if existing_control is None:
            return {"ok": False, "error": "agent_descriptor_control_not_published", "retryable": True, "status": 503}
        if same_descriptor_revision and not control_is_current:
            # Only the catalog moved (another application's deployment): the Hub
            # re-pins or re-expands the stored Control. Otherwise the application
            # publishes, as before; a sync never asks it to.
            from connection_hub.delegated_credentials.descriptor_control_current import (
                control_matches_resolution, ensure_descriptor_control_current,
            )
            try:
                existing_control = await ensure_descriptor_control_current(service, existing_control)
            except DescriptorAgentCardRefused:
                pass
            if not descriptor_is_current:
                # The evidence digest covers what the descriptor resolves to, so an
                # object.action parent reads as changed once the catalog adds an
                # action. The same descriptor revision is current when the Control
                # is exactly what it resolves to under the active catalog.
                descriptor_is_current = control_matches_resolution(
                    existing_control, resolved, authority=authority)
            control_is_current = descriptor_is_current and (
                _clean(existing_control.catalog_version) == _clean(catalog_version))
        if not control_is_current:
            return {"ok": False, "error": "agent_descriptor_control_not_current", "retryable": True, "status": 409,
                    "control_revision": existing_control.card_revision}
        # The stored Control is the ceiling (an administrator may have narrowed
        # it): never the descriptor recomputed for this user.
        resolved = _resolved_from_card(card_authority_from_record(existing_control))
    if (
        existing_control is not None
        and not control_is_current
        and dict(existing_control.provenance or {}).get(
            AGENT_DESCRIPTOR_CARD_EDIT_PROVENANCE_KEY
        ) is True
    ):
        # Descriptor props seed the first Control Card. A later human Save is
        # one Card transaction, so replaying the old props seed on a descriptor
        # refresh would silently undo that committed choice. Keep the Card's
        # editable fields, constrained by the refreshed capability authority
        # and active catalog, while replacing descriptor-owned evidence.
        edited_properties = copy.deepcopy(dict(existing_control.properties or {}))
        refreshed_properties = {
            **edited_properties,
            **descriptor_properties,
        }
        for name in (APPLICATION_OPERATIONS_PROPERTY,):
            if name in edited_properties:
                refreshed_properties[name] = edited_properties[name]
        allowed_targets = set(descriptor_properties.get(CONVERSATION_TARGETS_PROPERTY) or ())
        refreshed_properties[CONVERSATION_TARGETS_PROPERTY] = [
            target
            for target in edited_properties.get(CONVERSATION_TARGETS_PROPERTY) or ()
            if target in allowed_targets
        ]
        raw_edited_defaults = edited_properties.get(AGENT_CAPABILITY_DEFAULTS_PROPERTY)
        if raw_edited_defaults is None:
            refreshed_properties.pop(AGENT_CAPABILITY_DEFAULTS_PROPERTY, None)
        else:
            try:
                edited_defaults = AgentCapabilityPolicy.from_property(
                    raw_edited_defaults
                )
                refreshed_properties[AGENT_CAPABILITY_DEFAULTS_PROPERTY] = (
                    edited_defaults.intersection(authority).to_property()
                )
            except AgentCapabilityPolicyError as exc:
                return {"ok": False, "error": exc.reason, "status": 409}
        bounded_grants = {
            resource: sorted(set(grants) & set(resolved.resource_grants.get(resource, ())))
            for resource, grants in existing_control.resource_grants.items()
        }
        bounded_operations = {
            resource: sorted(
                set(operations) & set(resolved.resource_operations.get(resource, ()))
            )
            for resource, operations in existing_control.resource_operations.items()
        }
        saved_named = existing_control.named_service_operations
        allowed_named = resolved.named_service_operations
        if allowed_named.is_all:
            bounded_named = saved_named
        elif saved_named.is_all:
            bounded_named = allowed_named
        elif saved_named.is_exact and allowed_named.is_exact:
            bounded_named_map: dict[str, dict[str, list[str]]] = {}
            for resource, namespaces in saved_named.operations.items():
                for namespace, operations in namespaces.items():
                    common = sorted(
                        set(operations)
                        & set(allowed_named.operations.get(resource, {}).get(namespace, ()))
                    )
                    if common:
                        bounded_named_map.setdefault(resource, {})[namespace] = common
            bounded_named = NamedServiceSelection.exact(bounded_named_map)
        else:
            bounded_named = NamedServiceSelection.none()
        # The stored Control ceiling bounded by what the descriptor still allows: credentialless.
        resolved = await resolve_descriptor_control_ceiling(
            service,
            active=active,
            owner_subject="",
            resource_grants=bounded_grants,
            resource_operations=bounded_operations,
            named_service_operations=bounded_named.to_stored(),
            properties=refreshed_properties,
        )
        if resolved.error is not None:
            return resolved.error
        # A human Control edit narrows the capability ceiling with it.
        edited_ceiling = AgentCapabilityPolicy.from_property(
            refreshed_properties[AGENT_CAPABILITY_AUTHORITY_PROPERTY]
        )
        bounded_ceiling = bound_ceiling_to_standard_part(
            edited_ceiling, resolved.named_service_operations
        )
        if bounded_ceiling is not edited_ceiling:
            narrowed = {**dict(resolved.properties or {})}
            narrowed[AGENT_CAPABILITY_AUTHORITY_PROPERTY] = bounded_ceiling.to_property()
            raw_defaults = narrowed.get(AGENT_CAPABILITY_DEFAULTS_PROPERTY)
            if isinstance(raw_defaults, Mapping):
                narrowed[AGENT_CAPABILITY_DEFAULTS_PROPERTY] = (
                    AgentCapabilityPolicy.from_property(raw_defaults)
                    .intersection(bounded_ceiling)
                    .to_property()
                )
            resolved = dataclasses.replace(resolved, properties=narrowed)
    if control_is_current:
        control_authority = card_authority_from_record(existing_control)
        control_changed = False
        if _publication:
            # The same descriptor revision, under the active catalog, is already published.
            return {"ok": True, "resource": agent_resource, "control_changed": False,
                    "control_card": existing_control.to_public_dict()}
    else:
        control_changed = True
        control_acceptance = next_resource_acceptance(
            resources=resolved.resource_grants,
            row_for=lambda resource: service._configured_resource(
                resource,
                config=control_config,
            ),
            catalog_version=catalog_version,
            selected_operations=resolved.resource_operations,
            previous=(
                existing_control.resource_acceptance
                if existing_control is not None
                else None
            ),
        )
        control_acceptance[agent_resource] = descriptor_evidence
        control_properties = reviewed_control_snapshot_properties(
            resolved.properties,
            basis_catalog_version=catalog_version,
        )
        control_authority = CardAuthority(
            access_id=control_id,
            client_id=f"control-card:{AGENT_DESCRIPTOR_ISSUER_KIND}",
            grantor_subject=control_holder,
            delegate_subject="",
            source=ACCESS_SOURCE_CONTROL,
            card_kind=CARD_KIND_CONTROL,
            label=(existing_control.label if existing_control is not None and
                   dict(existing_control.provenance or {}).get(AGENT_DESCRIPTOR_CARD_EDIT_PROVENANCE_KEY) is True
                   else _clean(issuer_label) or f"{application} / {agent_id}"),
            card_revision=(
                existing_control.card_revision + 1
                if existing_control is not None
                else 1
            ),
            catalog_version=catalog_version,
            state=CARD_STATE_ACTIVE,
            resource_grants={
                resource: tuple(grants)
                for resource, grants in resolved.resource_grants.items()
            },
            resource_operations={
                resource: tuple(operations)
                for resource, operations in resolved.resource_operations.items()
            },
            named_service_operations=resolved.named_service_operations,
            named_services=copy.deepcopy(resolved.named_services),
            account_scope={},
            identity_scope=resolved.identity_scope or "grantor",
            created_at=(existing_control.created_at if existing_control else now),
            expires_at=0,
            resource_acceptance=control_acceptance,
            provenance=(
                copy.deepcopy(dict(existing_control.provenance or {}))
                if existing_control is not None
                else {}
            ),
            issuer_ref=agent_resource,
            issuer_kind=AGENT_DESCRIPTOR_ISSUER_KIND,
            issuer_label=_clean(issuer_label),
            manage_url=_clean(manage_url),
            composition_mode=CONTROL_COMPOSITION_AND,
            properties=control_properties,
        )
        snapshot_refusal = control_snapshot_refusal(control_authority)
        if snapshot_refusal is not None:
            return snapshot_refusal
        if _publication:
            return await _commit_publication(service, control_authority, existing_control=existing_control,
                                             resolved=resolved)
        if getattr(service, "_card_coordinator", None) is None:
            try:
                await service._persist_record(
                    record_from_card(control_authority),
                    expected_revision=existing_control.card_revision if existing_control is not None else 0,
                )
            except CardServingUnavailable as exc:
                return _serving_state_unavailable(exc)
            except (CallerWriteRefused, IssuerWriteRefused) as exc:
                return exc.to_dict()
            except (CardUnavailable, CardConflict, CardCommitFailed) as exc:
                return {"ok": False, "error": "agent_descriptor_control_not_committed",
                        "reason": getattr(exc, "reason", ""), "retryable": True, "status": 503}

    try:
        authority = AgentCapabilityPolicy.from_property(
            control_authority.properties[AGENT_CAPABILITY_AUTHORITY_PROPERTY]
        )
        raw_defaults = control_authority.properties.get(
            AGENT_CAPABILITY_DEFAULTS_PROPERTY
        )
        defaults = (
            AgentCapabilityPolicy.from_property(raw_defaults)
            if raw_defaults is not None
            else AgentCapabilityPolicy.empty(agent_resource)
        )
    except (KeyError, AgentCapabilityPolicyError) as exc:
        return {
            "ok": False,
            "error": getattr(exc, "reason", "agent_capability_authority_missing"),
            "status": 409,
        }

    client_id = resident_client_id(application, agent_id)
    resident_id = stable_resident_access_id(grantor_subject, client_id)
    try:
        loaded_resident = await service._load_record_any_state(
            resident_id,
            grantor_subject=grantor_subject,
        )
    except CardUnavailable as exc:
        return {
            "ok": False,
            "error": "delegated_cards_unavailable",
            "reason": exc.reason,
            "retryable": True,
            "status": 503,
        }
    existing_resident = loaded_resident[0] if loaded_resident is not None else None
    control_edited = dict(getattr(control_authority, "provenance", None) or {}).get(
        AGENT_DESCRIPTOR_CARD_EDIT_PROVENANCE_KEY) is True
    # The shared Control is current for everyone once published, so "this
    # descriptor revision is already applied" is now a fact of this user's own
    # Agent Card: its descriptor evidence equals the Control's.
    resident_evidence = (dict(existing_resident.resource_acceptance or {}).get(agent_resource)
                         if existing_resident is not None else None)
    descriptor_applied = (
        resident_evidence is not None
        and (resident_evidence.revision, resident_evidence.digest)
        == (descriptor_evidence.revision, descriptor_evidence.digest)
    )
    if loaded_resident is not None and loaded_resident[1] != CARD_STATE_ACTIVE:
        return {
            "ok": False,
            "error": "agent_capability_card_not_active",
            "status": 409,
        }
    if existing_resident is not None and (
        existing_resident.source != ACCESS_SOURCE_AGENT
        or existing_resident.client_id != client_id
    ):
        return {
            "ok": False,
            "error": "agent_capability_card_identity_conflict",
            "status": 409,
        }
    # A Card still bound to its owner's legacy per-user copy is rebound to
    # the shared Control here (migration's fallback); any other Control is a conflict.
    rebinding = (
        existing_resident is not None
        and existing_resident.control_card is not None
        and existing_resident.control_card.control_id == legacy_control_id
        and existing_resident.control_card.holder_subject in ("", grantor_subject)
    )
    if (
        existing_resident is not None
        and existing_resident.control_card is not None
        and existing_resident.control_card.control_id != control_id
        and not rebinding
    ):
        return {
            "ok": False,
            "error": "agent_capability_control_conflict",
            "control_card": existing_resident.control_card.to_dict(),
            "status": 409,
        }

    try:
        raw_current_selection = (
            dict(existing_resident.properties or {}).get(
                AGENT_CAPABILITY_SELECTION_PROPERTY
            )
            if existing_resident is not None
            else None
        )
        current_selection = (
            AgentCapabilityPolicy.from_property(raw_current_selection)
            if raw_current_selection is not None
            else (
                # A new Agent Card starts from the runtime's seed (the
                # descriptor default with the user's own earlier picks), unless an
                # administrator edited the shared Control: then from its defaults.
                requested_selection
                if requested_selection is not None and existing_resident is None and not control_edited
                else defaults
                if existing_resident is None
                else AgentCapabilityPolicy.empty(agent_resource)
            )
        )
        if current_selection.resource != agent_resource:
            raise AgentCapabilityPolicyError("agent_capability_resource_mismatch")
        from .descriptor_agent_selection import effective_capability_authority

        offered = effective_capability_authority(authority=authority, control=record_from_card(control_authority),
                                                 config=catalog_config)
        # Only an explicit selection save is checked against the Control. A
        # passive sync re-sends the descriptor's default selection and keeps the
        # Card's own; refusing it whenever the descriptor allows more than an
        # administrator-narrowed Control refused every sync of the agent, which
        # then ran closed.
        if (getattr(service, "_card_coordinator", None) is not None and requested_selection is not None
                and replace_selection):
            stored_selection = (AgentCapabilityPolicy.from_property(raw_current_selection)
                                if raw_current_selection is not None else AgentCapabilityPolicy.empty(agent_resource))
            if any(requested_selection.subtract(stored_selection).subtract(offered).capabilities.values()):
                raise DescriptorAgentCardRefused("agent_capability_selection_outside_control")
        if replace_selection:
            if requested_selection is None:
                raise AgentCapabilityPolicyError("agent_capability_selection_missing")
            # The visible choices are the ones the live Control offers. A held choice an
            # administrator removed is hidden, so it stays and works again once restored.
            selected = replace_visible_selection(
                current=current_selection,
                authority=offered,
                requested=requested_selection,
            )
        else:
            selected = _fill_missing_single_choice_defaults(
                current_selection,
                defaults,
            )
    except DescriptorAgentCardRefused as exc:
        return _transaction_refusal(exc)
    except AgentCapabilityPolicyError as exc:
        return {"ok": False, "error": exc.reason, "status": 400}

    binding = (
        existing_resident.control_card
        if existing_resident is not None and existing_resident.control_card is not None and not rebinding
        else ControlCardBinding(
            control_id=control_id,
            issuer_ref=agent_resource,
            issuer_kind=AGENT_DESCRIPTOR_ISSUER_KIND,
            issuer_label=_clean(issuer_label),
            manage_url=_clean(manage_url),
            control_revision=control_authority.card_revision,
            holder_subject=control_holder,
        )
    )
    if getattr(service, "_card_coordinator", None) is not None:
        binding = dataclasses.replace(binding, control_revision=control_authority.card_revision)
    reconciled_standard: ResolvedCardAuthority | None = None
    managed_resource_keys: set[str] = set()
    if isinstance(descriptor_payload.get("standard_authority"), Mapping):
        try:
            all_grants, all_operations, all_named = _descriptor_standard_maps(
                catalog_config=catalog_config,
                descriptor_payload=descriptor_payload,
                selection=None,
            )
            selected_grants, selected_operations, selected_named = (
                _descriptor_standard_maps(
                    catalog_config=catalog_config,
                    descriptor_payload=descriptor_payload,
                    selection=selected,
                )
            )
            # The agent's Card projected from its selection: the Card's own account binding applies.
            projected_standard = await resolve_agent_card_standard_authority(
                service,
                account_scope=(existing_resident.account_scope if existing_resident is not None else {}),
                active=active,
                owner_subject=grantor_subject,
                resource_grants=selected_grants,
                resource_operations=selected_operations,
                named_service_operations=selected_named,
                properties=descriptor_properties,
            )
        except (AgentCapabilityPolicyError, ValueError) as exc:
            return {
                "ok": False,
                "error": getattr(exc, "reason", "agent_descriptor_authority_invalid"),
                "message": str(exc),
                "status": 400,
            }
        if projected_standard.error is not None:
            return projected_standard.error
        managed_resource_keys.update(all_grants)
        managed_resource_keys.update(all_operations)
        managed_resource_keys.update(all_named)
        managed_resource_keys.update(control_authority.resource_grants)
        managed_resource_keys.update(control_authority.resource_operations)
        try:
            reconciled_standard = _bound_standard_authority_to_control(
                selected=projected_standard,
                selection=selected,
                control=control_authority,
                binding=binding,
                access_id=resident_id,
                client_id=client_id,
                delegate_subject=(
                    existing_resident.delegate_subject
                    if existing_resident is not None
                    else integration_subject(grantor_subject, client_id=client_id)
                ),
            )
        except ControlCardMismatch as exc:
            return {
                "ok": False,
                "error": "agent_capability_control_mismatch",
                "reason": str(exc),
                "status": 409,
            }

    initial_standard = (
        reconciled_standard
        if reconciled_standard is not None
        else _resolved_from_card(control_authority)
        if descriptor_applied
        else (selected_standard or resolved)
    )
    if existing_resident is None:
        resident_acceptance = next_resource_acceptance(
            resources=initial_standard.resource_grants,
            row_for=lambda resource: service._configured_resource(
                resource,
                config=catalog_config,
            ),
            catalog_version=catalog_version,
            selected_operations=initial_standard.resource_operations,
        )
        resident_acceptance[agent_resource] = descriptor_evidence
        resident = AutomationAccessRecord(
            access_id=resident_id,
            label=_clean(issuer_label) or f"{application} / {agent_id}",
            client_id=client_id,
            grantor_subject=grantor_subject,
            delegate_subject=integration_subject(
                grantor_subject,
                client_id=client_id,
            ),
            card_kind=CARD_KIND_AGENT,
            operations=tuple(initial_standard.operations),
            resource_grants={
                key: tuple(value)
                for key, value in initial_standard.resource_grants.items()
            },
            resource_operations={
                key: tuple(value)
                for key, value in initial_standard.resource_operations.items()
            },
            named_service_operations=initial_standard.named_service_operations,
            named_services=copy.deepcopy(initial_standard.named_services),
            account_scope={},
            identity_scope=initial_standard.identity_scope or "grantor",
            catalog_version=catalog_version,
            card_revision=1,
            created_at=now,
            expires_at=now + AGENT_CAPABILITY_CARD_LEASE_SECONDS,
            source=ACCESS_SOURCE_AGENT,
            resource_acceptance=resident_acceptance,
            control_card=binding,
            properties=resident_selection_properties(
                {},
                selection=selected,
            ),
        )
        expected_resident_revision = 0
    else:
        acceptance = dict(existing_resident.resource_acceptance or {})
        reconcile_standard = reconciled_standard is not None
        replace_standard = (
            reconcile_standard
            or (replace_selection and selected_standard is not None)
        )
        replacement_standard = reconciled_standard or selected_standard
        if replace_standard and replacement_standard is not None:
            selected_acceptance = next_resource_acceptance(
                resources=replacement_standard.resource_grants,
                row_for=lambda resource: service._configured_resource(
                    resource,
                    config=catalog_config,
                ),
                catalog_version=catalog_version,
                selected_operations=replacement_standard.resource_operations,
                previous=existing_resident.resource_acceptance,
            )
            if reconcile_standard:
                acceptance = {
                    resource: evidence
                    for resource, evidence in acceptance.items()
                    if resource not in managed_resource_keys
                }
                acceptance.update(selected_acceptance)
            else:
                acceptance = preserve_descriptor_acceptance(
                    acceptance,
                    selected_acceptance,
                )
        if replace_selection or agent_resource not in acceptance:
            acceptance[agent_resource] = descriptor_evidence
        replacements: dict[str, Any] = {
            "card_revision": existing_resident.card_revision + 1,
            "catalog_version": (
                catalog_version
                if replace_selection or reconcile_standard
                else existing_resident.catalog_version
            ),
            "expires_at": (
                now + AGENT_CAPABILITY_CARD_LEASE_SECONDS
                if getattr(service, "_card_coordinator", None) is None
                and existing_resident.expires_at <= now
                and not existing_resident.access_token
                else existing_resident.expires_at
            ),
            "resource_acceptance": acceptance,
            "control_card": binding,
            "properties": resident_selection_properties(
                existing_resident.properties,
                selection=selected,
            ),
        }
        if replace_standard and replacement_standard is not None:
            if reconcile_standard:
                resource_grants = {
                    resource: tuple(grants)
                    for resource, grants in existing_resident.resource_grants.items()
                    if resource not in managed_resource_keys
                }
                resource_grants.update(
                    {
                        resource: tuple(grants)
                        for resource, grants in replacement_standard.resource_grants.items()
                    }
                )
                resource_operations = {
                    resource: tuple(operations)
                    for resource, operations in existing_resident.resource_operations.items()
                    if resource not in managed_resource_keys
                }
                resource_operations.update(
                    {
                        resource: tuple(operations)
                        for resource, operations in replacement_standard.resource_operations.items()
                    }
                )
            else:
                resource_grants = {
                    key: tuple(value)
                    for key, value in replacement_standard.resource_grants.items()
                }
                resource_operations = {
                    key: tuple(value)
                    for key, value in replacement_standard.resource_operations.items()
                }
            replacements.update(
                operations=operation_union(resource_operations),
                resource_grants=resource_grants,
                resource_operations=resource_operations,
                named_service_operations=(
                    replacement_standard.named_service_operations
                ),
                named_services=copy.deepcopy(replacement_standard.named_services),
                identity_scope=(
                    existing_resident.identity_scope
                    or replacement_standard.identity_scope
                    or "grantor"
                ),
            )
        resident = dataclasses.replace(existing_resident, **replacements)
        expected_resident_revision = existing_resident.card_revision

    transactional = getattr(service, "_card_coordinator", None) is not None
    credential_issued = False
    try:
        if transactional and existing_resident is not None and existing_resident.named_service_operations.is_unknown:
            if replace_selection:
                raise DescriptorAgentCardRefused("agent_capability_named_selection_review_required")
            # A refresh is not fresh consent for an ambiguous legacy boundary.
            # Retain its exact standard state; the stored Control still narrows
            # serving. Only an explicit reviewed Card edit may resolve it.
            resident = dataclasses.replace(resident,
                resource_grants=existing_resident.resource_grants,
                resource_operations=existing_resident.resource_operations, operations=existing_resident.operations,
                named_service_operations=existing_resident.named_service_operations,
                named_services=existing_resident.named_services, account_scope=existing_resident.account_scope)
        elif transactional:
            from .descriptor_agent_selection import selected_standard_maps

            passive_sync = existing_resident is not None and not replace_selection
            grants, operations, named = selected_standard_maps(resident=existing_resident if passive_sync else resident,
                control=record_from_card(control_authority), authority=authority, selected=selected, config=catalog_config,
                allow_additions=not passive_sync, held=existing_resident)
            # The agent's Card aligned in its transaction: its own account binding backs provider claims.
            aligned = await resolve_agent_card_standard_authority(service, active=active,
                owner_subject=grantor_subject, resource_grants=grants, resource_operations=operations,
                named_service_operations=named.to_stored(), properties=resident.properties,
                account_scope=resident.account_scope)
            if aligned.error is not None:
                return {"retryable": False, **aligned.error}
            from .agent_capability_policy import AGENT_CAPABILITY_DEFAULT_STANDARD_PROPERTY

            # The defaults' standard authority is kept on the Card for the
            # guard (a call outside any conversation, the seed of a new one).
            default_standard = default_standard_from_maps(
                aligned.resource_grants, aligned.resource_operations, aligned.named_service_operations)
            if existing_resident is not None:
                # Neither a sync nor a defaults save narrows what was consented: the
                # Card keeps the union, so an older conversation keeps its choice
                # Only the explicit revoke narrows grants.
                union = _ordered_union

                kept_named = existing_resident.named_service_operations
                named_union = aligned.named_service_operations.to_stored()
                if not kept_named.is_unknown and isinstance(named_union, Mapping):
                    stored = kept_named.to_stored()
                    if isinstance(stored, Mapping):
                        named_union = {resource: {namespace: _ordered_values(stored.get(resource, {}).get(namespace, ()),
                                                                              named_union.get(resource, {}).get(namespace, ()))
                                                  for namespace in set(stored.get(resource, {}))
                                                  | set(named_union.get(resource, {}))}
                                       for resource in set(stored) | set(named_union)}
                kept = await _keep_resolvable_union(
                    service, active=active, owner_subject=grantor_subject, aligned=aligned,
                    existing=existing_resident, named_union=named_union, properties=resident.properties,
                    account_scope=resident.account_scope)
                if kept is not None:
                    aligned = kept
            if replace_selection or existing_resident is None:
                # Written by a defaults save or a creation only; a passive sync
                # leaves the Card as it is (a Card without it is legacy: no narrowing).
                resident = dataclasses.replace(resident, properties={
                    **dict(resident.properties or {}), AGENT_CAPABILITY_DEFAULT_STANDARD_PROPERTY: default_standard})
            resident = dataclasses.replace(resident,
                resource_grants={key: tuple(values) for key, values in aligned.resource_grants.items()},
                resource_operations={key: tuple(values) for key, values in aligned.resource_operations.items()},
                operations=tuple(aligned.operations), named_service_operations=aligned.named_service_operations,
                named_services=copy.deepcopy(aligned.named_services))
        else:
            resident, credential_issued = await _ensure_resident_card_credential(service, user, resident, now=now)
    except DescriptorAgentCardRefused as exc:
        return _transaction_refusal(exc)
    except Exception as exc:
        _LOGGER.error(
            "[agent-capability-sync] credential issuance failed card=%s operation=sync failure_type=%s",
            resident.access_id,
            type(exc).__name__,
        )
        return {
            "ok": False,
            "error": "agent_capability_credential_not_issued",
            "retryable": True,
            "status": 503,
        }

    resident_changed = True
    if existing_resident is not None:
        comparable = dataclasses.replace(
            card_authority_from_record(resident),
            card_revision=existing_resident.card_revision,
        )
        resident_changed = credential_issued or (transactional and (
            not existing_resident.access_token or existing_resident.expires_at <= now)) or (
            comparable.to_dict()
            != card_authority_from_record(existing_resident).to_dict()
        )
    if resident_changed or (transactional and control_changed):
        try:
            if transactional:
                from .descriptor_agent_lifecycle import persist_descriptor_lifecycle

                issued_or_pending = await persist_descriptor_lifecycle(service, user, original=existing_resident, resident=resident,
                    original_control=existing_control, control=record_from_card(control_authority), active_catalog=active)
                if isinstance(issued_or_pending, DescriptorAgentCardRefused):
                    saved_resident = await service._load_record_any_state(resident_id, grantor_subject=grantor_subject)
                    saved_control = await service._load_record_any_state(control_id, grantor_subject=control_holder)
                    return {**_transaction_refusal(issued_or_pending),
                        "control_committed": control_changed, "card_committed": True,
                        "control_card": saved_control[0].to_public_dict(),
                        "card": saved_resident[0].to_public_dict()}
                resident = issued_or_pending
                credential_issued = (existing_resident is None or resident.session_id != existing_resident.session_id
                                     or resident.access_token != existing_resident.access_token)
                current_control = await service._load_record_any_state(control_id, grantor_subject=control_holder)
                if current_control is None or current_control[1] != CARD_STATE_ACTIVE:
                    raise DescriptorAgentCardRefused("agent_capability_control_not_active")
                control_authority = card_authority_from_record(current_control[0])
            else:
                await service._persist_record(resident, expected_revision=expected_resident_revision)
        except CardServingUnavailable as exc:
            return _serving_state_unavailable(exc)
        except (DescriptorAgentCardRefused, CallerWriteRefused, IssuerWriteRefused) as exc:
            return _transaction_refusal(exc)
        except (CardUnavailable, CardConflict, CardCommitFailed) as exc:
            return {
                "ok": False,
                "error": "agent_capability_card_not_committed",
                "reason": getattr(exc, "reason", ""),
                "retryable": True,
                "status": 503,
            }
    else:
        resident = existing_resident

    try:
        effective = effective_card_authority(
            card_authority_from_record(resident),
            control_authority,
        )
        projection = AgentCapabilityPolicy.from_property(
            effective.properties[AGENT_CAPABILITY_PROJECTION_PROPERTY]
        )
    except (ControlCardMismatch, AgentCapabilityPolicyError) as exc:
        return {
            "ok": False,
            "error": getattr(exc, "reason", "agent_capability_projection_failed"),
            "status": 409,
        }

    # What the picker and the platform may offer is the ceiling as the live Control
    # allows it: a choice an administrator removed reads as not permitted, and the
    # platform's refusal names the administrator. The stored ceiling is unchanged.
    from .descriptor_agent_selection import card_uncovered_capabilities, effective_capability_authority

    control_record = record_from_card(control_authority)
    offered = effective_capability_authority(authority=authority, control=control_record, config=catalog_config)
    return {
        "ok": True,
        "resource": agent_resource,
        "card": resident.to_public_dict(),
        "control_card": record_from_card(control_authority).to_public_dict(),
        "authority": offered.to_property(),
        "selection": selected.to_property(),
        "projection": projection.to_property(),
        "states": capability_states(
            catalog=catalog,
            authority=offered,
            selection=selected,
        ),
        # Permitted capabilities the Agent Card's own grants do not cover yet: turning
        # one on asks the user to approve it on the Agent Card.
        "card_uncovered": card_uncovered_capabilities(
            offered=offered, resident=resident, control=control_record, config=catalog_config),
        "control_changed": control_changed,
        "card_changed": resident_changed,
        "pruned": (
            resolved.reconciled.to_public_dict()
            if resolved.reconciled is not None
            else {
                "resources": [],
                "claims": [],
                "named_service_operations": [],
            }
        ),
    }


async def update_agent_capability_selection(
    service: Any,
    user: Mapping[str, Any],
    *,
    access_id: str,
    selected_capabilities: Mapping[str, Any] | None,
    expected_card_revision: int | None,
    reset_to_control_defaults: bool = False,
    revoke: bool = False,
) -> dict[str, Any]:
    """Replace one resident Agent Card's visible descriptor selection.

    this changes the Card's defaults for new conversations
    (and for calls outside any conversation); it never narrows what was
    consented, so an older conversation keeps its choice. ``revoke`` is the
    explicit "revoke permission" action: the Card's grants then become the
    selection, which every conversation loses at once.

    The current linked Control Card supplies the editable ceiling. An explicit
    reset uses that Control Card's current defaults. A normal edit retains
    values hidden by the ceiling, while a reset replaces the complete positive
    selection. The exact Card revision is mandatory so a browser cannot
    overwrite a concurrent descriptor sync or user edit.
    """

    grantor_subject = _subject_from_user(user)
    if not grantor_subject:
        return {
            "ok": False,
            "error": "delegated_access_requires_authenticated_user",
        }
    refusal = _delegate_mutation_refusal(user)
    if refusal is not None:
        return refusal
    access_id = _clean(access_id)
    if not access_id:
        return {
            "ok": False,
            "error": "delegated_access_requires_access_id",
            "status": 400,
        }
    if expected_card_revision is None:
        return {
            "ok": False,
            "error": "agent_capability_card_revision_required",
            "status": 400,
        }
    if reset_to_control_defaults and selected_capabilities is not None:
        return {
            "ok": False,
            "error": "agent_capability_reset_input_conflict",
            "status": 400,
        }

    try:
        loaded_resident = await service._load_record_any_state(
            access_id,
            grantor_subject=grantor_subject,
        )
    except CardUnavailable as exc:
        return {
            "ok": False,
            "error": "delegated_cards_unavailable",
            "reason": exc.reason,
            "retryable": True,
            "status": 503,
        }
    if loaded_resident is None:
        return {"ok": False, "error": "delegated_access_not_found", "status": 404}
    resident, resident_state = loaded_resident
    if resident_state != CARD_STATE_ACTIVE:
        return {"ok": False, "error": "agent_capability_card_not_active", "status": 409}
    # Only descriptor-synchronized app-agent Cards inherit Control defaults.
    # A worker Agent Card can have a linked Control ceiling, but treating that
    # ceiling as defaults would widen the authority its owner selected.
    if (
        resident.source != ACCESS_SOURCE_AGENT
        or resident.card_kind != CARD_KIND_AGENT
        or not is_resident_client_id(resident.client_id)
        or resident.access_id
        != stable_resident_access_id(grantor_subject, resident.client_id)
        or resident.control_card is None
        or resident.control_card.issuer_kind != AGENT_DESCRIPTOR_ISSUER_KIND
        or AGENT_CAPABILITY_SELECTION_PROPERTY
        not in dict(resident.properties or {})
    ):
        return {
            "ok": False,
            "error": "agent_capability_card_required",
            "status": 409,
        }
    if int(expected_card_revision) != int(resident.card_revision):
        return {
            "ok": False,
            "error": "agent_capability_card_revision_conflict",
            "expected": int(expected_card_revision),
            "actual": int(resident.card_revision),
            "access": resident.to_public_dict(),
            "status": 409,
        }

    control_id = resident.control_card.control_id
    try:
        loaded_control = await service._load_record_any_state(
            control_id,
            grantor_subject=resident.control_card.holder_subject or grantor_subject,
        )
    except CardUnavailable as exc:
        return {
            "ok": False,
            "error": "control_card_unavailable",
            "reason": exc.reason,
            "retryable": True,
            "status": 503,
        }
    if loaded_control is None or loaded_control[1] != CARD_STATE_ACTIVE:
        return {
            "ok": False,
            "error": "agent_capability_control_not_active",
            "status": 409,
        }
    control = loaded_control[0]
    if (
        not _record_is_credentialless(control)
        or control.card_kind != CARD_KIND_CONTROL
        or control.issuer_kind != AGENT_DESCRIPTOR_ISSUER_KIND
        or control.access_id != control_id
    ):
        return {
            "ok": False,
            "error": "agent_capability_control_identity_conflict",
            "status": 409,
        }

    transactional = getattr(service, "_card_coordinator", None) is not None
    if transactional:
        try:
            control = await service._descriptor_control_for_resident(resident, grantor_subject=grantor_subject)
        except (DescriptorAgentCardRefused, CallerWriteRefused, IssuerWriteRefused) as exc:
            return _transaction_refusal(exc)

    try:
        authority = AgentCapabilityPolicy.from_property(
            dict(control.properties or {}).get(
                AGENT_CAPABILITY_AUTHORITY_PROPERTY
            )
        )
        if reset_to_control_defaults:
            raw_defaults = dict(control.properties or {}).get(
                AGENT_CAPABILITY_DEFAULTS_PROPERTY
            )
            defaults = (
                AgentCapabilityPolicy.from_property(raw_defaults)
                if raw_defaults is not None
                else AgentCapabilityPolicy.empty(authority.resource)
            )
            selected = defaults.intersection(authority)
        else:
            requested = AgentCapabilityPolicy.from_property(selected_capabilities)
            raw_current = dict(resident.properties or {}).get(
                AGENT_CAPABILITY_SELECTION_PROPERTY
            )
            current = (
                AgentCapabilityPolicy.from_property(raw_current)
                if raw_current is not None
                else AgentCapabilityPolicy.empty(authority.resource)
            )
            from .descriptor_agent_selection import effective_capability_authority

            # The visible choices are the ones the live Control offers; a held choice an
            # administrator removed stays hidden on the Card (see the sync above).
            offered_config = await service._catalog_config(await service._active_catalog(),
                                                           owner_subject=grantor_subject)
            offered = effective_capability_authority(authority=authority, control=control, config=offered_config)
            if transactional and any(requested.subtract(current).subtract(offered).capabilities.values()):
                raise DescriptorAgentCardRefused("agent_capability_selection_outside_control")
            selected = replace_visible_selection(
                current=current,
                authority=offered,
                requested=requested,
            )
    except DescriptorAgentCardRefused as exc:
        return _transaction_refusal(exc)
    except AgentCapabilityPolicyError as exc:
        return {"ok": False, "error": exc.reason, "status": 400}

    standard_replacement: dict[str, Any] = {}
    standard_materialized = False
    default_standard: Any = None
    if transactional:
        from .descriptor_agent_selection import selected_standard_maps

        try:
            active = await service._active_catalog()
            config = await service._catalog_config(active, owner_subject=grantor_subject)
            grants, operations, named = selected_standard_maps(resident=resident, control=control,
                authority=authority, selected=selected, config=config)
            resolved = await service._resolve_card_authority(user=user, existing=resident, active=active,
                resource_grants=grants, resource_operations=operations, operations=(),
                named_service_operations=named.to_stored(), account_scope=resident.account_scope,
                properties=resident_selection_properties(resident.properties, selection=selected))
            if resolved.error is not None:
                return {"retryable": False, **resolved.error}
            from .agent_capability_policy import AGENT_CAPABILITY_DEFAULT_STANDARD_PROPERTY

            default_standard = default_standard_from_maps(
                resolved.resource_grants, resolved.resource_operations, resolved.named_service_operations)
            if not revoke and not reset_to_control_defaults:
                union = _ordered_union

                named_union = default_standard["named_service_operations"]
                kept_named = resident.named_service_operations.to_stored() \
                    if not resident.named_service_operations.is_unknown else None
                if isinstance(kept_named, Mapping) and isinstance(named_union, Mapping):
                    named_union = {resource: {namespace: _ordered_values(kept_named.get(resource, {}).get(namespace, ()),
                                                                          named_union.get(resource, {}).get(namespace, ()))
                                              for namespace in set(kept_named.get(resource, {}))
                                              | set(named_union.get(resource, {}))}
                                   for resource in set(kept_named) | set(named_union)}
                kept = await service._resolve_card_authority(user=user, existing=resident, active=active,
                    resource_grants=union(resident.resource_grants, resolved.resource_grants),
                    resource_operations=union(resident.resource_operations, resolved.resource_operations),
                    operations=(), named_service_operations=named_union, account_scope=resident.account_scope,
                    properties=resident_selection_properties(resident.properties, selection=selected))
                if kept.error is not None:
                    return {"retryable": False, **kept.error}
                resolved = kept
            standard_replacement = {"resource_grants": {key: tuple(value) for key, value in resolved.resource_grants.items()},
                "resource_operations": {key: tuple(value) for key, value in resolved.resource_operations.items()},
                "operations": tuple(resolved.operations), "named_service_operations": resolved.named_service_operations,
                "named_services": copy.deepcopy(resolved.named_services), "account_scope": resolved.account_scope}
            standard_materialized = True
        except DescriptorAgentCardRefused as exc:
            return _transaction_refusal(exc)
        except CatalogUnavailable:
            return {"ok": False, "error": "catalog_unavailable", "retryable": True, "status": 503}
    elif reset_to_control_defaults:
        standard_materialized = _defaults_cover_control_standard_authority(
            authority=authority,
            defaults=selected,
        )
        standard_replacement = _reset_standard_authority(
            resident=resident,
            control=control,
            materialize_control=standard_materialized,
        )

    acceptance = dict(
        standard_replacement.get(
            "resource_acceptance",
            resident.resource_acceptance or {},
        )
    )
    descriptor_evidence = dict(control.resource_acceptance or {}).get(
        authority.resource
    )
    if descriptor_evidence is not None:
        acceptance[authority.resource] = descriptor_evidence
    updated = dataclasses.replace(
        resident,
        card_revision=resident.card_revision + 1,
        catalog_version=control.catalog_version,
        resource_acceptance=acceptance,
        properties=_with_default_standard(resident_selection_properties(
            resident.properties,
            selection=selected,
        ), default_standard if standard_materialized and transactional else None),
        **{
            key: value
            for key, value in standard_replacement.items()
            if key != "resource_acceptance"
        },
    )
    credential_issued = False
    try:
        if transactional:
            if not resident.access_token or resident.expires_at <= int(time.time()):
                from .descriptor_resident_issuance import issue_descriptor_resident

                updated = await issue_descriptor_resident(service, user, original=resident, resident=updated,
                    original_control=control, control=control, active_catalog=active,
                    lease_seconds=AGENT_CAPABILITY_CARD_LEASE_SECONDS)
                credential_issued = True
        else:
            updated, credential_issued = await _ensure_resident_card_credential(
                service, user, updated, now=int(time.time()))
    except DescriptorAgentCardRefused as exc:
        return _transaction_refusal(exc)
    except Exception as exc:
        _LOGGER.error(
            "[agent-capability-sync] credential issuance failed card=%s operation=selection-update failure_type=%s",
            updated.access_id,
            type(exc).__name__,
        )
        return {
            "ok": False,
            "error": "agent_capability_credential_not_issued",
            "retryable": True,
            "status": 503,
        }
    comparable = dataclasses.replace(
        card_authority_from_record(updated),
        card_revision=resident.card_revision,
    )
    if not credential_issued and (
        comparable.to_dict() == card_authority_from_record(resident).to_dict()
    ):
        updated = resident
        changed = False
    else:
        try:
            if transactional and not credential_issued:
                await service._persist_descriptor_agent_edit(resident, updated, control=control,
                    active_catalog=await service._active_catalog(), actor_subject=grantor_subject)
            elif not transactional:
                await service._persist_record(updated, expected_revision=resident.card_revision)
        except CardServingUnavailable as exc:
            return _serving_state_unavailable(exc)
        except (DescriptorAgentCardRefused, CallerWriteRefused, IssuerWriteRefused) as exc:
            return _transaction_refusal(exc)
        except CatalogUnavailable:
            return {"ok": False, "error": "catalog_unavailable", "retryable": True, "status": 503}
        except CardConflict as exc:
            return {
                "ok": False,
                "error": "agent_capability_card_revision_conflict",
                "reason": getattr(exc, "reason", ""),
                "retryable": True,
                "status": 409,
            }
        except (CardUnavailable, CardCommitFailed) as exc:
            return {
                "ok": False,
                "error": "agent_capability_card_not_committed",
                "reason": getattr(exc, "reason", ""),
                "retryable": True,
                "status": 503,
            }
        changed = True
        await service.notify_change(
            grantor_subject,
            action="updated",
            access=updated.to_public_dict(),
        )

    try:
        projection = AgentCapabilityPolicy.from_property(
            effective_card_authority(
                card_authority_from_record(updated),
                card_authority_from_record(control),
            ).properties[AGENT_CAPABILITY_PROJECTION_PROPERTY]
        )
    except (ControlCardMismatch, AgentCapabilityPolicyError) as exc:
        return {
            "ok": False,
            "error": getattr(exc, "reason", "agent_capability_projection_failed"),
            "status": 409,
        }
    return {
        "ok": True,
        "access": updated.to_public_dict(),
        "selection": selected.to_property(),
        "projection": projection.to_property(),
        "card_changed": changed,
        "reset_to_control_defaults": reset_to_control_defaults,
        "standard_authority_materialized": standard_materialized,
    }


__all__ = [
    "AGENT_CAPABILITY_CARD_LEASE_SECONDS",
    "resolve_agent_card_standard_authority",
    "resolve_descriptor_control_ceiling",
    "publish_agent_descriptor_control",
    "sync_agent_capability_control",
    "update_agent_capability_selection",
]


def default_standard_from_maps(grants: Mapping[str, Any], operations: Mapping[str, Any], named: Any) -> dict[str, Any]:
    """The stored form of a Card's defaults, from resolved standard maps."""
    stored_named = named.to_stored() if hasattr(named, "to_stored") else named
    return {
        "resource_grants": {key: sorted(values) for key, values in dict(grants or {}).items()},
        "resource_operations": {key: sorted(values) for key, values in dict(operations or {}).items()},
        "named_service_operations": stored_named,
    }


def _intersect_maps(left: Mapping[str, Any], right: Mapping[str, Any]) -> dict[str, list[str]]:
    return {key: [value for value in left[key] if value in set(right.get(key, ()))]
            for key in left if key in right}


def default_standard_of_selection(*, resident: Any, control: Any, authority: Any, selected: Any,
                                  config: Any, resolved: tuple[Any, Any, Any] | None = None) -> dict[str, Any]:
    """The Card defaults' standard form: the selection mapped within the Control's ceiling.

    A held choice the live Control excludes stays (the Control narrows every call, the
    seed of a new conversation included), so it works again once the Control is restored.

    The same conversion as the conversation picker's (``selected_standard_maps``).
    ``resolved`` is the authority this write resolved (after the delegable
    filter); the defaults never exceed it, so every writer stores its defaults
    at the same stage as ``sync_agent_capability_control`` and
    ``update_agent_capability_selection``, which take them from the resolved
    authority.
    """
    from .descriptor_agent_selection import selected_standard_maps

    grants, operations, named = selected_standard_maps(resident=resident, control=control, authority=authority,
                                                       selected=selected, config=config)
    stored_named = named.to_stored()
    if resolved is not None:
        held_grants, held_operations, held_named = resolved
        grants = _intersect_maps(grants, dict(held_grants or {}))
        operations = _intersect_maps(operations, dict(held_operations or {}))
        held_stored = held_named.to_stored() if hasattr(held_named, "to_stored") else held_named
        if isinstance(stored_named, Mapping) and isinstance(held_stored, Mapping):
            stored_named = {resource: {namespace: [op for op in ops
                                                   if op in set(held_stored.get(resource, {}).get(namespace, ()))]
                                       for namespace, ops in namespaces.items()
                                       if namespace in held_stored.get(resource, {})}
                            for resource, namespaces in stored_named.items() if resource in held_stored}
    return default_standard_from_maps(grants, operations, stored_named)


def _with_default_standard(properties: Mapping[str, Any], default_standard: Any) -> dict[str, Any]:
    from .agent_capability_policy import AGENT_CAPABILITY_DEFAULT_STANDARD_PROPERTY

    out = dict(properties or {})
    if default_standard is not None:
        out[AGENT_CAPABILITY_DEFAULT_STANDARD_PROPERTY] = default_standard
    return out


async def _keep_resolvable_union(
    service: Any,
    *,
    active: Any,
    owner_subject: str,
    aligned: Any,
    existing: Any,
    named_union: Mapping[str, Any] | str | None,
    properties: Mapping[str, Any],
    account_scope: Mapping[str, Any],
) -> Any | None:
    """The Card's kept choices united with the aligned ones, minus what no longer resolves.

    A sync never narrows what was consented, so the Card keeps the union. When
    one kept resource no longer resolves (gone from the catalog, or its grants
    no longer back it), only that resource is dropped and the rest of the union
    stays; each dropped resource is logged for this Card. None when even the
    aligned choices alone cannot be united, which leaves the caller's aligned
    authority as it is.
    """

    def resolve(resources: set[str] | None) -> Any:
        def keep(values: Mapping[str, Any]) -> dict[str, Any]:
            return {key: value for key, value in dict(values or {}).items()
                    if resources is None or key in resources or key in aligned_keys}

        named = named_union
        if isinstance(named_union, Mapping):
            named = keep(named_union)
        return resolve_agent_card_standard_authority(
            service, active=active, owner_subject=owner_subject,
            resource_grants=_ordered_union(keep(existing.resource_grants), aligned.resource_grants),
            resource_operations=_ordered_union(keep(existing.resource_operations), aligned.resource_operations),
            named_service_operations=named, properties=properties, account_scope=account_scope)

    aligned_keys = set(aligned.resource_grants) | set(aligned.resource_operations)
    if isinstance(aligned.named_service_operations.to_stored(), Mapping):
        aligned_keys |= set(aligned.named_service_operations.to_stored())
    whole = await resolve(None)
    if whole.error is None:
        return whole
    kept_named = named_union if isinstance(named_union, Mapping) else {}
    candidates = (set(existing.resource_grants) | set(existing.resource_operations) | set(kept_named)) - aligned_keys
    resolvable: set[str] = set()
    for resource in sorted(candidates):
        single = await resolve({resource})
        if single.error is None:
            resolvable.add(resource)
        else:
            _LOGGER.warning(
                "[agent_capability_sync] passive sync drops a kept resource that no longer resolves "
                "access_id=%s resource=%s error=%s", getattr(existing, "access_id", ""), resource,
                dict(single.error).get("error", ""))
    kept = await resolve(resolvable)
    if kept.error is not None:
        _LOGGER.warning(
            "[agent_capability_sync] passive sync keeps only the aligned choices access_id=%s error=%s",
            getattr(existing, "access_id", ""), dict(kept.error).get("error", ""))
        return None
    return kept


def _ordered_values(kept: Any, added: Any) -> list[str]:
    """``kept`` in its stored order, then what ``added`` brings: unchanged sets never reorder."""
    out = list(dict.fromkeys(kept or ()))
    out.extend(value for value in (added or ()) if value not in out)
    return out


def _ordered_union(left: Mapping[str, Any], right: Mapping[str, Any]) -> dict[str, list[str]]:
    keys = list(dict.fromkeys([*left, *right]))
    return {key: _ordered_values(left.get(key, ()), right.get(key, ())) for key in keys}
