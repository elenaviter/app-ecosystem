# SPDX-License-Identifier: MIT
# Copyright (c) 2026 Elena Viter

"""Delegated-card authority, credential handles, and durable revision identity.

Authority is reconstructable and non-secret: it is what a durable revision
stores and what a Redis projection restores. Credential handles are live,
bounded, and never part of durable history.
"""

from __future__ import annotations

import copy
import hashlib
import json
from dataclasses import dataclass, field, fields, replace
from datetime import datetime
from typing import Any, Mapping

from connection_hub.delegated_credentials.catalog.descriptors import (
    ResourceAcceptance,
    ResourceAcceptanceError,
    accepted_server_access,
    with_server_access,
    parse_resource_acceptance,
)
from connection_hub.delegated_credentials.catalog.models import (
    utc_stamp,
    utc_timestamp,
)
from connection_hub.delegated_credentials.named_service_policy import (
    as_string_list,
    clean_text,
)
from connection_hub.delegated_credentials.oauth.clients import (
    client_uses_full_card_catalog,
    normalize_public_client_metadata,
)
from connection_hub.delegated_credentials.cards.identity import (
    CARD_KINDS,
    CARD_KIND_AGENT,
    CARD_KIND_AUTOMATION,
    CARD_KIND_CONNECTOR,
    CARD_KIND_CONTROL,
    is_resident_client_id,
)
from connection_hub.delegated_credentials.resource_operations import (
    normalize_resource_operations,
    operation_union,
    project_legacy_operations,
    resource_matches,
)

CARD_AUTHORITY_SCHEMA_V1 = "connection_hub.delegated_card_authority.v1"
CARD_AUTHORITY_SCHEMA_V2 = "connection_hub.delegated_card_authority.v2"
CARD_AUTHORITY_SCHEMA_V3 = "connection_hub.delegated_card_authority.v3"
# v4 adds bounded, non-secret metadata asserted by an OAuth client. It is
# operator-facing identification only and never participates in admission.
CARD_AUTHORITY_SCHEMA_V4 = "connection_hub.delegated_card_authority.v4"
# v5 adds one optional control-card binding. The binding is a reference, not
# authority: live admission resolves the current control card before permitting
# an operation.
CARD_AUTHORITY_SCHEMA_V5 = "connection_hub.delegated_card_authority.v5"
# v6 lets an issuer create a credentialless Card. Issuer coordinates,
# composition, and typed properties travel through the same durable revision
# and read model as every credential-bearing Card.
CARD_AUTHORITY_SCHEMA_V6 = "connection_hub.delegated_card_authority.v6"
# v7 persists the identity kind that selects the Card-id formula. Runtime code
# no longer treats source, id prefix, or entry resource as identity-kind data.
CARD_AUTHORITY_SCHEMA = "connection_hub.delegated_card_authority.v7"
CARD_AUTHORITY_SCHEMAS = (
    CARD_AUTHORITY_SCHEMA_V1,
    CARD_AUTHORITY_SCHEMA_V2,
    CARD_AUTHORITY_SCHEMA_V3,
    CARD_AUTHORITY_SCHEMA_V4,
    CARD_AUTHORITY_SCHEMA_V5,
    CARD_AUTHORITY_SCHEMA_V6,
    CARD_AUTHORITY_SCHEMA,
)
CARD_POINTER_SCHEMA = "connection_hub.delegated_card_current.v1"

CARD_STATE_ACTIVE = "active"
CARD_STATE_REVOKED = "revoked"

CREDENTIALLESS_CARD_SOURCE = "control"
# A signed-in person needs no reusable bearer for the positive selection that
# narrows her project access.  This source keeps that selection durable and
# owner-editable while making its credential-free storage contract explicit.
PROJECT_PERSON_SELECTION_SOURCE = "project-person"

CONTROL_COMPOSITION_AND = "and"
CONTROL_COMPOSITION_OR = "or"
CONTROL_COMPOSITIONS = (CONTROL_COMPOSITION_AND, CONTROL_COMPOSITION_OR)

NAMED_SERVICE_OPERATIONS_ALL = "*"

SELECTION_ALL = "all"
SELECTION_NONE = "none"
SELECTION_EXACT = "exact"
SELECTION_UNKNOWN = "unknown"

_REVISION_HASH_CHARS = 12


SCOPE_REF_MAX_CHARS = 256


def is_valid_scope_ref(scope_ref: Any) -> bool:
    """An opaque scope: a printable string of 1..256 characters, no outer spaces."""
    return (
        type(scope_ref) is str
        and 0 < len(scope_ref) <= SCOPE_REF_MAX_CHARS
        and scope_ref == scope_ref.strip()
        and scope_ref.isprintable()
    )


class CardRecordError(ValueError):
    """A card payload could not be trusted as authorization state."""

    def __init__(self, reason: str) -> None:
        super().__init__(reason)
        self.reason = reason


def card_authority_payload_hash(value: Mapping[str, Any]) -> str:
    """Hash the exact durable payload before any in-memory migration."""
    if not isinstance(value, Mapping):
        raise CardRecordError("record_not_object")
    canonical = json.dumps(
        dict(value),
        ensure_ascii=True,
        sort_keys=True,
        separators=(",", ":"),
        allow_nan=False,
    ).encode("utf-8")
    return hashlib.sha256(canonical).hexdigest()


def _normalized_namespace(value: Any) -> str:
    return clean_text(value).lower().rstrip(":")


def _legacy_card_kind(
    *,
    source: str,
    client_id: str,
    client_metadata: Mapping[str, Any],
    entry_resource: str,
) -> str:
    """Compatibility classification for pre-v7 revisions only.

    The migration rewrites every retained revision with an explicit kind. No
    v7 payload is accepted without one.
    """
    if source == CREDENTIALLESS_CARD_SOURCE:
        return CARD_KIND_CONTROL
    if source == "agent" or is_resident_client_id(client_id):
        return CARD_KIND_AGENT
    if (
        source == "oauth"
        and entry_resource
        and not client_uses_full_card_catalog(client_metadata)
    ):
        return CARD_KIND_CONNECTOR
    return CARD_KIND_AUTOMATION


@dataclass(frozen=True)
class NamedServiceSelection:
    """The card's named-service authority as one of four states.

    ``unknown`` is a legacy-record condition only; newly written cards carry
    ``all``, ``none``, or ``exact``.
    """

    kind: str
    operations: Mapping[str, Mapping[str, tuple[str, ...]]] = field(default_factory=dict)

    @classmethod
    def all(cls) -> "NamedServiceSelection":
        return cls(kind=SELECTION_ALL)

    @classmethod
    def none(cls) -> "NamedServiceSelection":
        return cls(kind=SELECTION_NONE)

    @classmethod
    def unknown(cls) -> "NamedServiceSelection":
        return cls(kind=SELECTION_UNKNOWN)

    @classmethod
    def exact(cls, operations: Mapping[str, Any]) -> "NamedServiceSelection":
        """An exact resource/namespace/operation map. An empty map is ``none``."""
        normalized: dict[str, dict[str, tuple[str, ...]]] = {}
        for resource, namespaces in dict(operations or {}).items():
            resource_value = clean_text(resource)
            if not resource_value:
                continue
            if not isinstance(namespaces, Mapping):
                raise CardRecordError("named_service_operations_resource_invalid")
            per_namespace: dict[str, tuple[str, ...]] = {}
            for namespace, values in namespaces.items():
                namespace_value = _normalized_namespace(namespace)
                if not namespace_value:
                    continue
                per_namespace[namespace_value] = tuple(as_string_list(values))
            normalized[resource_value] = per_namespace
        if not normalized:
            return cls.none()
        return cls(kind=SELECTION_EXACT, operations=normalized)

    @classmethod
    def from_stored(cls, value: Any, *, present: bool) -> "NamedServiceSelection":
        """Parse the stored field.

        ``present`` is the raw field's presence in the payload; it separates an
        explicitly empty policy from a legacy record.
        """
        if not present or value is None:
            return cls.unknown()
        if isinstance(value, str):
            if clean_text(value) != NAMED_SERVICE_OPERATIONS_ALL:
                raise CardRecordError("named_service_operations_invalid")
            return cls.all()
        if isinstance(value, Mapping):
            if not value:
                return cls.none()
            return cls.exact(value)
        raise CardRecordError("named_service_operations_invalid")

    def to_stored(self) -> str | dict[str, dict[str, list[str]]] | None:
        """The durable representation. ``unknown`` writes nothing."""
        if self.kind == SELECTION_ALL:
            return NAMED_SERVICE_OPERATIONS_ALL
        if self.kind == SELECTION_NONE:
            return {}
        if self.kind == SELECTION_EXACT:
            return {
                resource: {namespace: list(values) for namespace, values in namespaces.items()}
                for resource, namespaces in self.operations.items()
            }
        return None

    def selects(self, *, resource: str, namespace: str, operation: str) -> bool:
        """Whether this operation was chosen for this resource. Only an exact selection says that; any other one
        leaves the decision to the Card's materialized tree."""
        if not self.is_exact:
            return True
        name = _normalized_namespace(namespace)
        return any(clean_text(operation) in namespaces.get(name, ()) for key, namespaces in self.operations.items()
                   if resource_matches(key, resource))

    def union(self, other: "NamedServiceSelection") -> "NamedServiceSelection":
        """Widest of the two selections.

        A full or legacy-unknown side absorbs the other; two exact selections
        merge per resource and namespace.
        """
        if self.is_all or self.is_unknown:
            return self
        if other.is_all or other.is_unknown:
            return other
        if self.is_none:
            return other
        if other.is_none:
            return self
        merged: dict[str, dict[str, list[str]]] = {
            resource: {namespace: list(values) for namespace, values in namespaces.items()}
            for resource, namespaces in self.operations.items()
        }
        for resource, namespaces in other.operations.items():
            target = merged.setdefault(resource, {})
            for namespace, values in namespaces.items():
                held = target.setdefault(namespace, [])
                for value in values:
                    if value not in held:
                        held.append(value)
        return NamedServiceSelection.exact(merged)

    @property
    def is_all(self) -> bool:
        return self.kind == SELECTION_ALL

    @property
    def is_none(self) -> bool:
        return self.kind == SELECTION_NONE

    @property
    def is_exact(self) -> bool:
        return self.kind == SELECTION_EXACT

    @property
    def is_unknown(self) -> bool:
        return self.kind == SELECTION_UNKNOWN


@dataclass(frozen=True)
class ControlCardBinding:
    """One authority adjustment attached to a Card.

    These fields are bounded, non-secret coordinates for resolving the current
    Control Card and sending a person to its editor. A binding grants nothing
    by itself.
    """

    control_id: str
    issuer_ref: str
    issuer_kind: str = "application"
    issuer_label: str = ""
    manage_url: str = ""
    control_revision: int = 0
    # The subject the Control Card is stored under, when it is not the
    # Card's own grantor (a project Control Card created by another person,
    # attached through the project path after the project host decided and
    # named its creator). Empty means the Card's own grantor, as before.
    holder_subject: str = ""

    @classmethod
    def from_mapping(cls, value: Any) -> "ControlCardBinding":
        if not isinstance(value, Mapping):
            raise CardRecordError("control_card_binding_invalid")
        control_id = clean_text(value.get("control_id"))
        issuer_ref = clean_text(value.get("issuer_ref"))
        issuer_kind = clean_text(value.get("issuer_kind")) or "application"
        if not control_id:
            raise CardRecordError("control_card_id_missing")
        if not issuer_ref:
            raise CardRecordError("control_card_issuer_ref_missing")
        if not issuer_kind:
            raise CardRecordError("control_card_issuer_kind_invalid")
        try:
            revision = int(value.get("control_revision") or 0)
        except (TypeError, ValueError) as exc:
            raise CardRecordError("control_card_revision_invalid") from exc
        if revision < 0:
            raise CardRecordError("control_card_revision_invalid")
        return cls(
            control_id=control_id,
            issuer_ref=issuer_ref,
            issuer_kind=issuer_kind,
            issuer_label=clean_text(value.get("issuer_label")),
            manage_url=clean_text(value.get("manage_url")),
            control_revision=revision,
            holder_subject=clean_text(value.get("holder_subject")),
        )

    def to_dict(self) -> dict[str, Any]:
        return {
            key: value
            for key, value in {
                "control_id": self.control_id,
                "issuer_ref": self.issuer_ref,
                "issuer_kind": self.issuer_kind,
                "issuer_label": self.issuer_label,
                "manage_url": self.manage_url,
                "control_revision": self.control_revision,
                "holder_subject": self.holder_subject,
            }.items()
            if value not in ("", 0, None)
        }


@dataclass(frozen=True)
class CardFacts:
    """What a Card says about a caller and what it allows, without what its owner accepted.

    Two kinds of Card share it. ``CardAuthority`` is the whole Card: what is stored, edited and shown.
    ``CheckedCard`` is what an access check gets.
    """

    access_id: str
    client_id: str
    grantor_subject: str
    delegate_subject: str
    source: str
    card_kind: str
    label: str = ""
    card_revision: int = 0
    catalog_version: str = ""
    state: str = CARD_STATE_ACTIVE
    operations: tuple[str, ...] = ()
    resource_grants: Mapping[str, tuple[str, ...]] = field(default_factory=dict)
    resource_operations: Mapping[str, tuple[str, ...]] = field(default_factory=dict)
    named_service_operations: NamedServiceSelection = field(
        default_factory=NamedServiceSelection.unknown
    )
    named_services: Mapping[str, Any] = field(default_factory=dict)
    account_scope: Mapping[str, Mapping[str, tuple[str, ...]]] = field(default_factory=dict)
    identity_scope: str = ""
    created_at: int = 0
    expires_at: int = 0
    last_issued_at: int = 0
    last_four: str = ""
    # Non-secret lineage: which records were merged into this card and when.
    # Written by the resident-profile migration; empty otherwise.
    provenance: Mapping[str, Any] = field(default_factory=dict)
    # The protected resource an OAuth client connected to: the one door that
    # client can reach. Empty on manual and resident cards, and on OAuth cards
    # written before the field existed (the service derives it then).
    entry_resource: str = ""
    # Bounded public metadata asserted by the connecting OAuth client. This is
    # display/search evidence, not authenticated worker or machine authority.
    client_metadata: Mapping[str, Any] = field(default_factory=dict)
    # At most one Control Card may adjust this Card. The original authority
    # remains here for owner editing; live authorization composes both Cards
    # according to the current Control Card revision.
    control_card: ControlCardBinding | None = None
    # Bounded coordinates naming the system that created/manages this Card.
    # They describe ownership UX; authorization still belongs to CH.
    issuer_ref: str = ""
    issuer_kind: str = ""
    issuer_label: str = ""
    manage_url: str = ""
    # When this Card is linked as a control, ``and`` narrows authority and
    # ``or`` contributes authority. The link gives this field its meaning.
    composition_mode: str = ""
    # Non-secret, operator-reviewed policy applied with this Card revision.
    properties: Mapping[str, Any] = field(default_factory=dict)
    # The one project a further project's agent Card exists for. It is
    # opaque (never parsed here), stamped once when the owner links the Card,
    # and binds the Card only under the Control it names. Empty on every other
    # Card and not written then, so existing records are unchanged.
    scope_ref: str = ""

    def _check_scope(self) -> None:
        """A scoped Card is an agent Card bound only under its own scope's Control."""
        if self.scope_ref == "":
            return
        if not is_valid_scope_ref(self.scope_ref):
            raise CardRecordError("scope_ref_invalid")
        if self.card_kind not in (CARD_KIND_AGENT, CARD_KIND_AUTOMATION):
            raise CardRecordError("scoped_card_kind_invalid")
        binding = self.control_card
        if binding is not None and (
            binding.issuer_kind != "application" or binding.issuer_ref != self.scope_ref
        ):
            raise CardRecordError("scoped_card_binding_scope_mismatch")

    @classmethod
    def _from_facts(cls, value: Any, **own: Any) -> Any:
        if not isinstance(value, Mapping):
            raise CardRecordError("record_not_object")
        schema = str(value.get("schema") or "").strip()
        if schema not in CARD_AUTHORITY_SCHEMAS:
            raise CardRecordError("schema_mismatch")
        provenance = value.get("provenance", {})
        if provenance is None:
            provenance = {}
        if not isinstance(provenance, Mapping):
            raise CardRecordError("provenance_invalid")
        resource_grants = value.get("resource_grants")
        if not isinstance(resource_grants, Mapping):
            raise CardRecordError("resource_grants_invalid")
        operations = value.get("operations")
        if not isinstance(operations, list):
            raise CardRecordError("operations_invalid")
        try:
            resource_operations = (
                project_legacy_operations(resource_grants, operations)
                if schema == CARD_AUTHORITY_SCHEMA_V1
                else normalize_resource_operations(value.get("resource_operations"))
            )
        except ValueError as exc:
            raise CardRecordError("resource_operations_invalid") from exc
        if schema in {
            CARD_AUTHORITY_SCHEMA_V3,
            CARD_AUTHORITY_SCHEMA_V4,
            CARD_AUTHORITY_SCHEMA_V5,
            CARD_AUTHORITY_SCHEMA,
        } and not isinstance(
            value.get("resource_operations"), Mapping
        ):
            raise CardRecordError("resource_operations_invalid")
        for name in ("named_services", "account_scope"):
            if not isinstance(value.get(name, {}), Mapping):
                raise CardRecordError(f"{name}_invalid")
        try:
            client_metadata = normalize_public_client_metadata(
                value.get("client_metadata")
                if isinstance(value.get("client_metadata"), Mapping)
                else {}
            )
        except ValueError as exc:
            raise CardRecordError("client_metadata_invalid") from exc
        state = clean_text(value.get("state")) or CARD_STATE_ACTIVE
        if state not in (CARD_STATE_ACTIVE, CARD_STATE_REVOKED):
            raise CardRecordError("state_invalid")
        properties = value.get("properties", {})
        if not isinstance(properties, Mapping):
            raise CardRecordError("properties_invalid")
        source = clean_text(value.get("source"))
        client_id = clean_text(value.get("client_id"))
        card_kind = clean_text(value.get("card_kind"))
        if schema == CARD_AUTHORITY_SCHEMA:
            if card_kind not in CARD_KINDS:
                raise CardRecordError("card_kind_invalid")
        else:
            card_kind = _legacy_card_kind(
                source=source,
                client_id=client_id,
                client_metadata=client_metadata,
                entry_resource=clean_text(value.get("entry_resource")),
            )
        return cls(
            access_id=clean_text(value.get("access_id")),
            client_id=client_id,
            grantor_subject=clean_text(value.get("grantor_subject")),
            delegate_subject=clean_text(value.get("delegate_subject")),
            source=source,
            card_kind=card_kind,
            label=clean_text(value.get("label")),
            card_revision=int(value.get("card_revision") or 0),
            catalog_version=clean_text(value.get("catalog_version")),
            state=state,
            operations=(
                tuple(as_string_list(operations))
                if schema == CARD_AUTHORITY_SCHEMA_V1
                else operation_union(resource_operations)
            ),
            resource_grants={
                clean_text(resource): tuple(as_string_list(grants))
                for resource, grants in resource_grants.items()
                if clean_text(resource)
            },
            resource_operations=resource_operations,
            named_service_operations=NamedServiceSelection.from_stored(
                value.get("named_service_operations"),
                present="named_service_operations" in value,
            ),
            named_services=copy.deepcopy(dict(value.get("named_services") or {})),
            account_scope={
                clean_text(provider): {
                    clean_text(account_id): tuple(as_string_list(claims))
                    for account_id, claims in dict(accounts or {}).items()
                    if clean_text(account_id)
                }
                for provider, accounts in dict(value.get("account_scope") or {}).items()
                if clean_text(provider)
            },
            identity_scope=clean_text(value.get("identity_scope")),
            created_at=int(value.get("created_at") or 0),
            expires_at=int(value.get("expires_at") or 0),
            last_issued_at=int(value.get("last_issued_at") or 0),
            last_four=clean_text(value.get("last_four")),
            provenance=copy.deepcopy(dict(provenance)),
            entry_resource=clean_text(value.get("entry_resource")),
            client_metadata=client_metadata,
            control_card=(
                ControlCardBinding.from_mapping(value.get("control_card"))
                if value.get("control_card") is not None
                else None
            ),
            issuer_ref=clean_text(value.get("issuer_ref")),
            issuer_kind=clean_text(value.get("issuer_kind")),
            issuer_label=clean_text(value.get("issuer_label")),
            manage_url=clean_text(value.get("manage_url")),
            composition_mode=(
                clean_text(value.get("composition_mode")).lower()
                or (
                    CONTROL_COMPOSITION_AND
                    if source == CREDENTIALLESS_CARD_SOURCE
                    else ""
                )
            ),
            properties=copy.deepcopy(dict(properties)),
            scope_ref=value.get("scope_ref", ""),
            **own,
        )

    def facts_dict(self) -> dict[str, Any]:
        payload: dict[str, Any] = {
            "schema": CARD_AUTHORITY_SCHEMA,
            "access_id": self.access_id,
            "client_id": self.client_id,
            "grantor_subject": self.grantor_subject,
            "delegate_subject": self.delegate_subject,
            "source": self.source,
            "card_kind": self.card_kind,
            "label": self.label,
            "card_revision": self.card_revision,
            "catalog_version": self.catalog_version,
            "state": self.state,
            "operations": list(self.operations),
            "resource_grants": {
                resource: list(grants) for resource, grants in self.resource_grants.items()
            },
            "resource_operations": {
                resource: list(operations)
                for resource, operations in self.resource_operations.items()
            },
            "named_services": copy.deepcopy(dict(self.named_services or {})),
            "account_scope": {
                provider: {account_id: list(claims) for account_id, claims in accounts.items()}
                for provider, accounts in self.account_scope.items()
            },
            "identity_scope": self.identity_scope,
            "created_at": self.created_at,
            "expires_at": self.expires_at,
            "last_issued_at": self.last_issued_at,
            "last_four": self.last_four,
            "provenance": copy.deepcopy(dict(self.provenance or {})),
            "entry_resource": self.entry_resource,
            "client_metadata": copy.deepcopy(dict(self.client_metadata or {})),
            "issuer_ref": self.issuer_ref,
            "issuer_kind": self.issuer_kind,
            "issuer_label": self.issuer_label,
            "manage_url": self.manage_url,
            "composition_mode": self.composition_mode,
            "properties": copy.deepcopy(dict(self.properties or {})),
        }
        stored_selection = self.named_service_operations.to_stored()
        if stored_selection is not None:
            payload["named_service_operations"] = stored_selection
        if self.control_card is not None:
            payload["control_card"] = self.control_card.to_dict()
        if self.scope_ref:
            payload["scope_ref"] = self.scope_ref
        return payload

    def __post_init__(self) -> None:
        kind = clean_text(self.card_kind)
        if kind not in CARD_KINDS:
            raise CardRecordError("card_kind_invalid")
        object.__setattr__(self, "card_kind", kind)
        try:
            normalized = normalize_resource_operations(self.resource_operations)
        except ValueError as exc:
            raise CardRecordError("resource_operations_invalid") from exc
        if not normalized and self.operations:
            normalized = project_legacy_operations(
                self.resource_grants, self.operations
            )
        object.__setattr__(self, "resource_operations", normalized)
        object.__setattr__(self, "operations", operation_union(normalized))
        if not isinstance(self.provenance, Mapping):
            raise CardRecordError("provenance_invalid")
        try:
            metadata = normalize_public_client_metadata(self.client_metadata)
        except ValueError as exc:
            raise CardRecordError("client_metadata_invalid") from exc
        object.__setattr__(self, "client_metadata", metadata)
        if self.control_card is not None and not isinstance(
            self.control_card, ControlCardBinding
        ):
            raise CardRecordError("control_card_binding_invalid")
        if not isinstance(self.properties, Mapping):
            raise CardRecordError("properties_invalid")
        try:
            encoded_properties = json.dumps(
                dict(self.properties),
                ensure_ascii=True,
                sort_keys=True,
                separators=(",", ":"),
                allow_nan=False,
            )
        except (TypeError, ValueError) as exc:
            raise CardRecordError("properties_invalid") from exc
        if len(encoded_properties.encode("utf-8")) > 65536:
            raise CardRecordError("properties_too_large")
        object.__setattr__(self, "properties", copy.deepcopy(dict(self.properties)))
        self._check_scope()
        mode = clean_text(self.composition_mode).lower()
        if mode and mode not in CONTROL_COMPOSITIONS:
            raise CardRecordError("control_card_composition_mode_invalid")
        service_modes = self.properties.get("service_composition_modes", {})
        if not isinstance(service_modes, Mapping) or any(
            not isinstance(service, str) or not service.strip() or service != service.strip()
            or selected_mode not in CONTROL_COMPOSITIONS
            for service, selected_mode in service_modes.items()
        ):
            raise CardRecordError("control_card_service_composition_modes_invalid")
        if "external_mcp_family" in self.properties:
            # A project Control's External MCP switch; only a credentialless Control carries it.
            if self.properties["external_mcp_family"] not in {"on", "off"}:
                raise CardRecordError("control_card_external_mcp_family_invalid")
            if self.source != CREDENTIALLESS_CARD_SOURCE:
                raise CardRecordError("external_mcp_family_requires_control_card")
        if "a2a_family" in self.properties:
            # The project's A2A switch; the same rule as external_mcp_family.
            if self.properties["a2a_family"] not in {"on", "off"}:
                raise CardRecordError("control_card_a2a_family_invalid")
            if self.source != CREDENTIALLESS_CARD_SOURCE:
                raise CardRecordError("a2a_family_requires_control_card")
        if "account_scope_policy" in self.properties:
            # A Control's account-scope policy (controls.account_scope_policy); only "caller", and
            # only a Control carries it.
            if self.properties["account_scope_policy"] != "caller":
                raise CardRecordError("control_card_account_scope_policy_invalid")
            if self.source != CREDENTIALLESS_CARD_SOURCE:
                raise CardRecordError("account_scope_policy_requires_control_card")
        if self.source == CREDENTIALLESS_CARD_SOURCE:
            if not self.issuer_ref:
                raise CardRecordError("credentialless_card_issuer_ref_missing")
            if not self.issuer_kind:
                raise CardRecordError("credentialless_card_issuer_kind_missing")
            if self.delegate_subject:
                raise CardRecordError("credentialless_card_has_delegate")
            if self.expires_at:
                raise CardRecordError("credentialless_card_has_expiry")
            mode = mode or CONTROL_COMPOSITION_AND
        elif self.source == PROJECT_PERSON_SELECTION_SOURCE:
            if self.card_kind != CARD_KIND_AUTOMATION:
                raise CardRecordError("project_person_card_kind_invalid")
            if not self.issuer_ref:
                raise CardRecordError("project_person_card_issuer_ref_missing")
            if not self.issuer_kind:
                raise CardRecordError("project_person_card_issuer_kind_missing")
            if not self.grantor_subject or self.delegate_subject != self.grantor_subject:
                raise CardRecordError("project_person_card_subject_mismatch")
            if self.expires_at:
                raise CardRecordError("project_person_card_has_expiry")
            if self.control_card is None:
                raise CardRecordError("project_person_card_control_binding_missing")
        object.__setattr__(self, "composition_mode", mode)

    def comparison_hash(self) -> str:
        """Equal for two reads of one unchanged Card of the same kind. Never compare it between the two kinds."""
        raise NotImplementedError


@dataclass(frozen=True)
class CardAuthority(CardFacts):
    """One card's complete non-secret authorization decision."""

    # Per resource: the descriptor authority (catalog row or connector), the
    # revision and digest accepted at the last save, and one digest per
    # offered operation. Drift is judged against this, resource by resource.
    # Absent for revisions written before v3.
    resource_acceptance: Mapping[str, ResourceAcceptance] = field(default_factory=dict)

    @classmethod
    def from_mapping(cls, value: Any) -> "CardAuthority":
        accepted = value.get("resource_acceptance") if isinstance(value, Mapping) else None
        try:
            acceptance = parse_resource_acceptance(accepted)
        except ResourceAcceptanceError as exc:
            raise CardRecordError("resource_acceptance_invalid") from exc
        return cls._from_facts(value, resource_acceptance=acceptance)

    def __post_init__(self) -> None:
        super().__post_init__()
        acceptance = {
            clean_text(resource): entry
            for resource, entry in dict(self.resource_acceptance or {}).items()
            if clean_text(resource) and isinstance(entry, ResourceAcceptance)
        }
        object.__setattr__(self, "resource_acceptance", acceptance)

    def to_dict(self) -> dict[str, Any]:
        return {**self.facts_dict(), "resource_acceptance": {
            resource: acceptance.to_dict()
            for resource, acceptance in sorted(self.resource_acceptance.items())
        }}

    def content_hash(self) -> str:
        return card_authority_payload_hash(self.to_dict())

    def comparison_hash(self) -> str:
        return self.content_hash()

    def checked(self) -> "CheckedCard":
        """This Card as an access check gets it."""
        return CheckedCard(**{item.name: getattr(self, item.name) for item in fields(CheckedCard)})

    @property
    def accepted_access(self) -> dict[str, dict[str, str]]:
        """The one part of the acceptance that decides a call; see ``accepted_server_access``."""
        return accepted_server_access(self.resource_acceptance, self.resource_operations)

    def with_accepted_access(self, accepted: Mapping[str, Mapping[str, str]]) -> "CardAuthority":
        """This joined Card with another answer to what was accepted; only for a view, never saved."""
        now = self.accepted_access
        return replace(self, resource_acceptance={**self.resource_acceptance, **{
            resource: with_server_access(self.resource_acceptance.get(resource), tools)
            for resource, tools in accepted.items() if tools and tools != now.get(resource)}})


# The part of a cached Card that a check reads was written before it carried the accepted access.
CHECKED_CARD_WITHOUT_ACCESS = "checked_card_without_accepted_access"


class CheckedCardIncomplete(RuntimeError):
    """A Card from an access check was used as a whole one.

    Not an ``AttributeError``: ``getattr(card, name, None)`` must not turn it into "nothing accepted".
    """


@dataclass(frozen=True)
class CheckedCard(CardFacts):
    """A Card as an access check gets it: everything it decides on, and not what the owner accepted.

    What was accepted per tool is four fifths of a Card and gives no right in such a check. This is therefore
    not a Card with an empty acceptance: it cannot be stored, hashed or shown as the whole one, so that nothing
    can save it back and lose what the owner accepted.

    One part of it does decide a call: a tool the server names itself works only with the access the owner said
    yes to. ``accepted_access`` has that for the ticked tools, and nothing for any other resource.
    """

    accepted_access: Mapping[str, Mapping[str, str]] = field(default_factory=dict)

    def with_accepted_access(self, accepted: Mapping[str, Mapping[str, str]]) -> "CheckedCard":
        return replace(self, accepted_access={name: dict(tools) for name, tools in accepted.items() if tools})

    @classmethod
    def from_mapping(cls, value: Any) -> "CheckedCard":
        if isinstance(value, Mapping) and "resource_acceptance" in value:
            raise CardRecordError("checked_card_has_acceptance")
        accepted = value.get("accepted_access") if isinstance(value, Mapping) else None
        # Never read as "nothing to compare": that would open a tool whose access changed.
        if not isinstance(accepted, Mapping) or not all(
            isinstance(tools, Mapping) and all(isinstance(digest, str) for digest in tools.values())
            for tools in accepted.values()
        ):
            raise CardRecordError(CHECKED_CARD_WITHOUT_ACCESS)
        return cls._from_facts(value, accepted_access={name: dict(tools) for name, tools in accepted.items()})

    @property
    def resource_acceptance(self) -> Any:
        raise CheckedCardIncomplete("checked_card_has_no_acceptance")

    def to_dict(self) -> dict[str, Any]:
        raise CheckedCardIncomplete("checked_card_is_not_whole")

    def content_hash(self) -> str:
        raise CheckedCardIncomplete("checked_card_is_not_whole")

    def comparison_hash(self) -> str:
        return card_authority_payload_hash(self.facts_dict())


@dataclass(frozen=True)
class CardCredentialHandles:
    """Live, bounded credential material kept out of durable card history."""

    access_id: str
    access_token: str = ""
    refresh_token: str = ""
    session_id: str = ""

    @classmethod
    def from_mapping(cls, value: Mapping[str, Any]) -> "CardCredentialHandles":
        return cls(
            access_id=clean_text(value.get("access_id")),
            access_token=clean_text(value.get("access_token")),
            refresh_token=clean_text(value.get("refresh_token")),
            session_id=clean_text(value.get("session_id")),
        )

    def to_dict(self) -> dict[str, Any]:
        return {
            "access_id": self.access_id,
            "access_token": self.access_token,
            "refresh_token": self.refresh_token,
            "session_id": self.session_id,
        }

    @property
    def empty(self) -> bool:
        return not (self.access_token or self.refresh_token or self.session_id)


def authority_is_usable(authority: CardFacts, moment: int) -> bool:
    """Whether this authority may still be served at ``moment``."""
    if authority.state != CARD_STATE_ACTIVE:
        return False
    if authority_is_credential_free(authority):
        return True
    return authority.expires_at > moment


CONNECTOR_ENTRY_RESOURCE_MISSING = "card_identity_entry_resource_missing"


def connector_entry_resource_refusal(
    candidate: "CardAuthority", original: "CardAuthority | None"
) -> str | None:
    """The refusal for a write that removes a live connector Card's entry door.

    A connector Card's identity is (owner, client, kind, entry_resource), and
    a refresh of a family issued by the original exchange (which records only
    ``resources``) takes its resource from the Card. A write never removes
    the door: a candidate without one is refused when the revision it
    replaces held one. A Card that is already without its door (older
    connector Cards, Cards an editor Save emptied before this rule) stays
    writable, so refresh, re-consent and disconnect can repair or remove it.
    A revoked candidate is not live authority and is never refused.
    """
    if (
        candidate.card_kind == CARD_KIND_CONNECTOR
        and candidate.state == CARD_STATE_ACTIVE
        and not str(candidate.entry_resource or "").strip()
        and original is not None
        and str(original.entry_resource or "").strip()
    ):
        return CONNECTOR_ENTRY_RESOURCE_MISSING
    return None


def authority_is_credentialless(authority: "CardAuthority") -> bool:
    """Whether this regular Card intentionally carries no credential."""
    return (
        authority.source == CREDENTIALLESS_CARD_SOURCE
        and not authority.delegate_subject
        and authority.expires_at == 0
    )


def authority_is_project_person_selection(authority: "CardAuthority") -> bool:
    """Whether this Card is a signed-in person's persistent project selection."""

    return (
        authority.source == PROJECT_PERSON_SELECTION_SOURCE
        and authority.card_kind == CARD_KIND_AUTOMATION
        and bool(authority.grantor_subject)
        and authority.delegate_subject == authority.grantor_subject
        and authority.expires_at == 0
        and authority.control_card is not None
    )


def authority_is_credential_free(authority: "CardAuthority") -> bool:
    """Whether persistence intentionally keeps no reusable credential handles."""

    return authority_is_credentialless(authority) or authority_is_project_person_selection(
        authority
    )


def authority_projection_ttl(
    authority: "CardAuthority", moment: int
) -> int | None:
    """Serving residency; ``None`` is a persistent credential-free projection."""
    if authority_is_credential_free(authority):
        return None
    return max(0, authority.expires_at - int(moment))


# What a renewal writes on a Card: the key's own marks, and its end.
_RENEWED_FACTS = frozenset({"card_revision", "expires_at", "last_issued_at", "last_four"})


def only_renews(held: "CardAuthority", saved: "CardAuthority", *, now: int) -> bool:
    """True when ``saved`` gives ``held``, still usable at ``now``, a new key and a later end, and changes nothing else.

    An ended Card that gets a new key is a change: it allows again what it no longer did.
    """
    if held.state != CARD_STATE_ACTIVE or not int(now) < held.expires_at <= saved.expires_at:
        return False
    before, after = held.to_dict(), saved.to_dict()
    return all(before.get(name) == after.get(name) for name in (before.keys() | after.keys()) - _RENEWED_FACTS)


def card_revision_name(*, card_revision: int, content_hash: str, updated_at: datetime, txn: str = "") -> str:
    """Timestamp-first, ordered, verifiable immutable revision object name.

    A card-version save also names its txn, ``_<sha256(txn)[:12]>``, so one version
    file belongs to exactly one txn and two saves with the same version, content and time never share it.
    """
    suffix = f"_{hashlib.sha256(txn.encode()).hexdigest()[:_REVISION_HASH_CHARS]}" if txn else ""
    return (
        f"card_revision_{utc_stamp(updated_at)}"
        f"_{max(0, int(card_revision)):08d}"
        f"_{content_hash[:_REVISION_HASH_CHARS]}{suffix}.json"
    )


@dataclass(frozen=True)
class CardCurrentPointer:
    """``current.json``: what is needed to read and trust the latest revision."""

    access_id: str
    card_revision: int
    revision_name: str
    content_hash: str
    updated_at: str
    expires_at: int
    state: str

    @classmethod
    def for_revision(
        cls,
        authority: CardAuthority,
        *,
        revision_name: str,
        content_hash: str,
        updated_at: datetime,
    ) -> "CardCurrentPointer":
        return cls(
            access_id=authority.access_id,
            card_revision=authority.card_revision,
            revision_name=revision_name,
            content_hash=content_hash,
            updated_at=utc_timestamp(updated_at),
            expires_at=authority.expires_at,
            state=authority.state,
        )

    @classmethod
    def from_mapping(cls, value: Any) -> "CardCurrentPointer":
        if not isinstance(value, Mapping):
            raise CardRecordError("pointer_not_object")
        if str(value.get("schema") or "").strip() != CARD_POINTER_SCHEMA:
            raise CardRecordError("pointer_schema_mismatch")
        revision_name = clean_text(value.get("revision_name"))
        if not revision_name:
            raise CardRecordError("pointer_revision_name_missing")
        return cls(
            access_id=clean_text(value.get("access_id")),
            card_revision=int(value.get("card_revision") or 0),
            revision_name=revision_name,
            content_hash=clean_text(value.get("content_hash")).lower(),
            updated_at=clean_text(value.get("updated_at")),
            expires_at=int(value.get("expires_at") or 0),
            state=clean_text(value.get("state")) or CARD_STATE_ACTIVE,
        )

    def to_dict(self) -> dict[str, Any]:
        return {
            "schema": CARD_POINTER_SCHEMA,
            "access_id": self.access_id,
            "card_revision": self.card_revision,
            "revision_name": self.revision_name,
            "content_hash": self.content_hash,
            "updated_at": self.updated_at,
            "expires_at": self.expires_at,
            "state": self.state,
        }


__all__ = [
    "CARD_AUTHORITY_SCHEMA",
    "CARD_AUTHORITY_SCHEMAS",
    "CARD_AUTHORITY_SCHEMA_V1",
    "CARD_AUTHORITY_SCHEMA_V2",
    "CARD_AUTHORITY_SCHEMA_V3",
    "CARD_AUTHORITY_SCHEMA_V4",
    "CARD_AUTHORITY_SCHEMA_V5",
    "CARD_AUTHORITY_SCHEMA_V6",
    "CREDENTIALLESS_CARD_SOURCE",
    "PROJECT_PERSON_SELECTION_SOURCE",
    "CONTROL_COMPOSITION_AND",
    "CONTROL_COMPOSITION_OR",
    "CONTROL_COMPOSITIONS",
    "CARD_POINTER_SCHEMA",
    "CARD_STATE_ACTIVE",
    "CARD_STATE_REVOKED",
    "NAMED_SERVICE_OPERATIONS_ALL",
    "SELECTION_ALL",
    "SELECTION_EXACT",
    "SELECTION_NONE",
    "SELECTION_UNKNOWN",
    "CardAuthority",
    "CardCredentialHandles",
    "CardCurrentPointer",
    "CardRecordError",
    "ControlCardBinding",
    "NamedServiceSelection",
    "authority_is_usable",
    "authority_is_credential_free",
    "authority_is_credentialless",
    "authority_is_project_person_selection",
    "authority_projection_ttl",
    "card_authority_payload_hash",
    "card_revision_name",
    "only_renews",
]
