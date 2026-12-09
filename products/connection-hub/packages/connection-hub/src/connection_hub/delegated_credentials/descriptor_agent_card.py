# SPDX-License-Identifier: MIT
# Copyright (c) 2026 Elena Viter

"""Recognize a resident agent's stored descriptor Control before a Hub write.

The descriptor supplied to sync is not a second authorization source. The
current stored Control owns the ceiling, and a write must reserve its revision
until the transaction is decided.
"""

from __future__ import annotations

import logging
import re
from typing import Any, Iterable, Mapping

from .agent_capability_control import AGENT_DESCRIPTOR_ACCEPTANCE_KIND, AGENT_DESCRIPTOR_ISSUER_KIND
from .agent_capability_policy import (
    AGENT_CAPABILITY_AUTHORITY_PROPERTY, AGENT_CAPABILITY_SELECTION_PROPERTY,
    AgentCapabilityPolicy, AgentCapabilityPolicyError, descriptor_control,
)
from .application_resources import ApplicationResourceError, validate_application_card_resource
from .cards.identity import CARD_KIND_AGENT, CARD_KIND_CONTROL, resident_client_id, stable_resident_access_id
from .cards.model import CARD_STATE_ACTIVE, CONTROL_COMPOSITION_AND, CardAuthority, authority_is_credentialless
from .controls.descriptor_control import descriptor_control_coordinates
from .controls.model import control_card_id_for_issuer
from .controls.snapshot import control_snapshot_is_exact
from .controls.effective import ControlCardMismatch, effective_card_authority
from .oauth.grants import integration_subject

LOGGER = logging.getLogger(__name__)
MAX_OUTSIDE_ENTRIES = 32
_CATALOG_IDENTIFIER = re.compile(r"[A-Za-z0-9_.*:/@%+?=&~#\-]{1,2048}")


class DescriptorAgentCardRefused(ValueError):
    """A bounded, non-secret reason a descriptor Card cannot be written."""

    def __init__(self, reason: str, *, retryable: bool = False, status: int = 409,
                 outside: Iterable[Mapping[str, str]] = ()) -> None:
        super().__init__(reason)
        self.reason, self.retryable, self.status = reason, retryable, status
        # Only catalog coordinates, never Card/account bodies or free exception text.
        rows: list[dict[str, str]] = []
        self.outside_count = 0
        for row in outside:
            self.outside_count += 1
            if len(rows) < MAX_OUTSIDE_ENTRIES:
                rows.append(dict(row))
        self.outside = [
            {key: value for key, value in row.items()
             if key in {"resource", "namespace", "operation", "grant"}
             and isinstance(value, str) and _CATALOG_IDENTIFIER.fullmatch(value)}
            for row in rows[:MAX_OUTSIDE_ENTRIES]
        ]
        self.outside = [row for row in self.outside if row.get("resource")]
        if reason == "agent_capability_selection_outside_control" and self.outside:
            LOGGER.warning("descriptor agent selection refused reason=%s outside=%s outside_count=%s",
                           reason, self.outside, self.outside_count)

    def to_dict(self) -> dict[str, Any]:
        result: dict[str, Any] = {"ok": False, "error": self.reason, "retryable": self.retryable, "status": self.status}
        if self.outside:
            result["details"] = {"outside": self.outside, "outside_count": self.outside_count,
                                 "outside_truncated": self.outside_count > MAX_OUTSIDE_ENTRIES}
        return result


def descriptor_policy_additions_refusal(
    outside: AgentCapabilityPolicy, named_operations: Mapping[str, Any],
) -> DescriptorAgentCardRefused:
    """Name descriptor-selection coordinates at the early consent fence too."""
    rows = []
    named = set(outside.capabilities.get("named_service_operations", ()))
    for resource, namespaces in named_operations.items():
        if not isinstance(namespaces, Mapping):
            continue
        for namespace, operations in namespaces.items():
            for operation in operations:
                if f"{namespace}/{operation}" in named:
                    rows.append({"resource": resource, "namespace": namespace, "operation": operation})
    represented = {f"{row['namespace']}/{row['operation']}" for row in rows}
    for category, entries in outside.capabilities.items():
        for entry in entries:
            if category == "named_service_operations" and entry in represented:
                continue
            rows.append({"resource": outside.resource, "namespace": category, "operation": entry})
    return DescriptorAgentCardRefused("agent_capability_selection_outside_control", status=403, outside=rows)


def descriptor_agent_resource(
    resident: CardAuthority, *, tenant: str, project: str, grantor_subject: str,
) -> str:
    """Validate the resident and its exact deployment/owner/app/agent binding."""

    if resident.grantor_subject != grantor_subject:
        raise DescriptorAgentCardRefused("agent_capability_card_not_owned", status=403)
    binding = resident.control_card
    if binding is None or binding.issuer_kind != AGENT_DESCRIPTOR_ISSUER_KIND:
        raise DescriptorAgentCardRefused("agent_capability_card_required")
    try:
        resource = validate_application_card_resource(binding.issuer_ref, tenant=tenant, project=project, exact=True)
    except ApplicationResourceError as exc:
        raise DescriptorAgentCardRefused("agent_capability_control_deployment_mismatch") from exc
    if resource is None:
        raise DescriptorAgentCardRefused("agent_capability_control_identity_conflict")
    client = resident_client_id(resource.application, resource.agent)
    if (
        resident.source != "agent" or resident.card_kind != CARD_KIND_AGENT
        or resident.state != CARD_STATE_ACTIVE or resident.client_id != client
        or resident.access_id != stable_resident_access_id(grantor_subject, client)
        or resident.delegate_subject != integration_subject(grantor_subject, client_id=client)
        or not _binding_names_a_descriptor_control(binding, resource.resource, grantor_subject=grantor_subject)
    ):
        raise DescriptorAgentCardRefused("agent_capability_card_identity_conflict")
    try:
        selection = AgentCapabilityPolicy.from_property(
            resident.properties.get(AGENT_CAPABILITY_SELECTION_PROPERTY))
    except AgentCapabilityPolicyError as exc:
        raise DescriptorAgentCardRefused("agent_capability_selection_invalid") from exc
    if selection.resource != resource.resource:
        raise DescriptorAgentCardRefused("agent_capability_selection_resource_mismatch")
    return resource.resource


def _binding_names_a_descriptor_control(binding: Any, resource: str, *, grantor_subject: str) -> bool:
    """The shared Control at its computed holder, or the owner's own legacy copy.

    The legacy per-user copy is accepted only until migration rebinds the Card.
    """

    shared = descriptor_control_coordinates(resource)
    if (binding.holder_subject, binding.control_id) == (shared.holder_subject, shared.control_id):
        return True
    return binding.holder_subject in ("", grantor_subject) and binding.control_id == control_card_id_for_issuer(
        AGENT_DESCRIPTOR_ISSUER_KIND, resource, grantor_subject=grantor_subject)


def rebinds_to_shared_control(before: CardAuthority, control: CardAuthority) -> bool:
    """Migration: ``before`` is bound to its owner's legacy copy, ``control`` is the shared one.

    Such a write moves the binding; the legacy copy is not this write's
    ceiling, so the old binding is not validated against ``control``.
    """

    binding = before.control_card
    if binding is None or binding.issuer_kind != AGENT_DESCRIPTOR_ISSUER_KIND:
        return False
    try:
        shared = descriptor_control_coordinates(binding.issuer_ref)
    except Exception:
        return False
    return (
        binding.holder_subject in ("", before.grantor_subject)
        and binding.control_id == control_card_id_for_issuer(
            AGENT_DESCRIPTOR_ISSUER_KIND, binding.issuer_ref, grantor_subject=before.grantor_subject)
        and (control.grantor_subject, control.access_id) == (shared.holder_subject, shared.control_id)
    )


def shared_control_write_refusal(prior_control: Any, control: Any) -> "DescriptorAgentCardRefused | None":
    """An Agent Card lifecycle never creates or changes the shared descriptor Control.

    The deployment's publication and a platform administrator are its only
    writers. A Card write reserves the stored Control; it never carries a new one.
    """

    from .controls.descriptor_control import is_application_authority_subject

    if control is None or not is_application_authority_subject(getattr(control, "grantor_subject", "")):
        return None
    if prior_control is None:
        return DescriptorAgentCardRefused("agent_descriptor_control_not_published", retryable=True, status=503)
    if ((prior_control.access_id, prior_control.card_revision, prior_control.grantor_subject)
            != (control.access_id, control.card_revision, control.grantor_subject)):
        return DescriptorAgentCardRefused("agent_capability_control_revision_conflict", retryable=True)
    return None


def descriptor_control_holder(resident: CardAuthority) -> str:
    """The subject whose partition holds this Agent Card's descriptor Control."""

    binding = resident.control_card
    return (binding.holder_subject if binding is not None else "") or resident.grantor_subject


def validate_descriptor_agent_control(
    resident: CardAuthority, control: CardAuthority, *, tenant: str, project: str, grantor_subject: str,
) -> AgentCapabilityPolicy:
    """Return the current stored ceiling; a stale binding never adopts a newer Control."""

    resource = descriptor_agent_resource(resident, tenant=tenant, project=project, grantor_subject=grantor_subject)
    binding = resident.control_card
    assert binding is not None  # descriptor_agent_resource checked this
    if control.state != CARD_STATE_ACTIVE:
        raise DescriptorAgentCardRefused("agent_capability_control_not_active")
    if (
        control.access_id != binding.control_id or control.grantor_subject != (binding.holder_subject or grantor_subject)
        or control.source != "control" or control.card_kind != CARD_KIND_CONTROL
        or not authority_is_credentialless(control) or control.control_card is not None
        or control.client_id != f"control-card:{AGENT_DESCRIPTOR_ISSUER_KIND}"
        or control.delegate_subject or control.issuer_kind != AGENT_DESCRIPTOR_ISSUER_KIND
        or control.issuer_ref != resource or control.composition_mode != CONTROL_COMPOSITION_AND
    ):
        raise DescriptorAgentCardRefused("agent_capability_control_identity_conflict")
    if binding.control_revision != control.card_revision:
        raise DescriptorAgentCardRefused("agent_capability_control_revision_conflict", retryable=True)
    try:
        marker = descriptor_control(control.properties)
        ceiling = AgentCapabilityPolicy.from_property(control.properties.get(AGENT_CAPABILITY_AUTHORITY_PROPERTY))
    except AgentCapabilityPolicyError as exc:
        raise DescriptorAgentCardRefused("agent_capability_control_evidence_invalid") from exc
    evidence = control.resource_acceptance.get(resource)
    if (
        marker is None or marker.resource != resource or ceiling.resource != resource
        or evidence is None or evidence.kind != AGENT_DESCRIPTOR_ACCEPTANCE_KIND
        or evidence.provider != AGENT_DESCRIPTOR_ISSUER_KIND or not evidence.revision
        or re.fullmatch(r"[0-9a-f]{64}", evidence.digest) is None
        or not control_snapshot_is_exact(control)
    ):
        raise DescriptorAgentCardRefused("agent_capability_control_evidence_invalid")
    return ceiling


def is_hosted_descriptor_agent_card(record: Any) -> bool:
    """A hosted Agent Card: an agent's own Card bound to its application's descriptor Control."""

    binding = getattr(record, "control_card", None)
    return (
        getattr(record, "source", "") == "agent"
        and getattr(record, "card_kind", "") == CARD_KIND_AGENT
        and binding is not None
        and getattr(binding, "issuer_kind", "") == AGENT_DESCRIPTOR_ISSUER_KIND
    )


def without_selection_routes(selection: Any, is_route: Any) -> Any:
    """A hosted Agent Card's selection without its discovery containers.

    A selection route (a catalog row with ``resource_selection``, such as the
    **My MCP connectors** container) only lists the owner's exact resources
    for the editor. A hosted agent never calls through it, so on its Card the
    route is not authority: the exact connector resources are, bounded by the
    descriptor's resource families. A Save that still carries the route has it
    dropped here, before validation, instead of being refused as outside the
    Control or admitted into it (delegated-cards.md, "Two classes of
    authority"). A value that is not a mapping is returned unchanged.
    """

    if not isinstance(selection, Mapping):
        return selection
    return {key: value for key, value in selection.items() if not is_route(str(key))}


def validate_descriptor_agent_additions(
    original: CardAuthority, candidate: CardAuthority, control: CardAuthority,
) -> None:
    """New standard authority must survive the stored ceiling's composition.

    Existing choices hidden by a withdrawn ceiling may remain as preferences;
    they are not a way to add authority that the Control does not grant.
    Resource-family bounds use the same composition as admission: a user-owned
    resource (an exact custom MCP or A2A connector) is compared with the
    descriptor's family ceiling and its on/off, never with the Control's grant
    list, which never contributes one.
    """
    try:
        effective = effective_card_authority(candidate, control)
    except (ControlCardMismatch, AgentCapabilityPolicyError) as exc:
        raise DescriptorAgentCardRefused("agent_capability_control_mismatch") from exc
    outside = []
    for name in ("resource_grants", "resource_operations"):
        before, after, bounded = (getattr(card, name) for card in (original, candidate, effective))
        for resource, selected in after.items():
            for entry in sorted(set(selected).difference(before.get(resource, ()), bounded.get(resource, ()))):
                outside.append({"resource": resource, "grant" if name == "resource_grants" else "operation": entry})
    before, after, bounded = (card.named_service_operations for card in (original, candidate, effective))
    if after.is_all or after.is_unknown:
        if after != before:
            outside.append({"resource": "*", "namespace": "*", "operation": "*"})
    else:
        for resource, namespaces in after.operations.items():
            for namespace, operations in namespaces.items():
                prior = before.operations.get(resource, {}).get(namespace, ())
                allowed = bounded.operations.get(resource, {}).get(namespace, ())
                for operation in sorted(set(operations).difference(prior, allowed)):
                    outside.append({"resource": resource, "namespace": namespace, "operation": operation})
    if outside:
        raise DescriptorAgentCardRefused("agent_capability_selection_outside_control", status=403, outside=outside)
