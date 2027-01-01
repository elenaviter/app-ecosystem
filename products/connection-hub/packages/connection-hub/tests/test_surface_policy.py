from __future__ import annotations

import json

from connection_hub.authority_registry import CredentialEnvelope
from connection_hub.delegated_credentials.cards.identity import (
    CARD_KIND_AGENT,
    CARD_KIND_CONTROL,
)
from connection_hub.delegated_credentials.cards.model import (
    CardAuthority,
    ControlCardBinding,
    NamedServiceSelection,
)
from connection_hub.delegated_credentials.catalog.authorization import (
    ActiveCatalogCapabilities,
)
from connection_hub.delegated_credentials.catalog.models import CatalogDocument
from connection_hub.delegated_credentials.controls.attribution import (
    ResolvedCardComposition,
)
from connection_hub.delegated_credentials.controls.effective import (
    effective_card_authority,
)
from connection_hub.delegated_credentials.controls.snapshot import (
    CONTROL_SNAPSHOT_MODE_EXACT,
    CONTROL_SNAPSHOT_PROPERTY,
    CONTROL_SNAPSHOT_SCHEMA,
    CONTROL_SNAPSHOT_STATE_EXACT,
)
from connection_hub.delegated_credentials.oauth.surface_policy import (
    _declared_access_digest,
    authorize_credential_boundary,
    authorize_mcp_capabilities,
    authorize_rest_capabilities,
    extract_mcp_tool_calls,
    managed_mcp_auth_policy,
    managed_rest_auth_policy,
)

RESOURCE = "https://app.example/mcp"
OTHER_RESOURCE = "https://other.example/mcp"


def _catalog(*, tools: dict | None = None) -> ActiveCatalogCapabilities:
    return ActiveCatalogCapabilities(
        CatalogDocument.build(
            {
                "delegated_credentials": {
                    "oauth": {
                        "resources": [
                            {
                                "resource": RESOURCE,
                                "grants": ["records:read", "records:write"],
                                "tools": tools
                                if tools is not None
                                else {
                                    "records.read": {
                                        "grants": ["records:read"]
                                    },
                                    "records.write": {
                                        "grants": ["records:write"]
                                    },
                                },
                            }
                        ]
                    }
                }
            }
        )
    )


def _envelope(*, grants: tuple[str, ...] = ("records:read",)) -> CredentialEnvelope:
    return CredentialEnvelope(
        credential_kind="delegated_client_access",
        issuer_authority_id="delegated_client",
        subject="integration:cli:user-1",
        attrs={
            "resource_grants": {RESOURCE: list(grants)},
            "scopes": list(grants),
        },
    )


def _boundary(*, grants: tuple[str, ...] = ("records:read",), operations=None):
    record = {
        "registry_access_id": "access-1",
        "card_revision": 4,
        "catalog_version": "catalog-before",
        "operations": list(["records.read"] if operations is None else operations),
    }
    return (
        authorize_credential_boundary(
            authority_id="delegated_client",
            required_roles=(),
            required_permissions=(),
            user_roles=("user",),
            user_permissions=grants,
            envelope=_envelope(grants=grants),
            grant_record=record,
            request_resource=RESOURCE,
            catalog=_catalog(),
            public_base="https://host.example",
        ),
        record,
    )


def _control_composition() -> ResolvedCardComposition:
    control = CardAuthority(
        access_id="control-card-1",
        client_id="",
        grantor_subject="user-1",
        delegate_subject="",
        source="control",
        card_kind=CARD_KIND_CONTROL,
        card_revision=6,
        resource_grants={RESOURCE: ("records:read",)},
        resource_operations={RESOURCE: ()},
        named_service_operations=NamedServiceSelection.none(),
        identity_scope="grantor",
        issuer_ref="work:project:demo",
        issuer_kind="application",
        issuer_label="Demo project",
        composition_mode="and",
        properties={
            CONTROL_SNAPSHOT_PROPERTY: {
                "schema": CONTROL_SNAPSHOT_SCHEMA,
                "mode": CONTROL_SNAPSHOT_MODE_EXACT,
                "state": CONTROL_SNAPSHOT_STATE_EXACT,
                "basis_catalog_version": "catalog-before",
            }
        },
    )
    caller = CardAuthority(
        access_id="caller-card-1",
        client_id="kdcube-agent:workspace:main",
        grantor_subject="user-1",
        delegate_subject="integration:agent:user-1",
        source="agent",
        card_kind=CARD_KIND_AGENT,
        card_revision=4,
        resource_grants={RESOURCE: ("records:read",)},
        resource_operations={RESOURCE: ("records.read",)},
        named_service_operations=NamedServiceSelection.none(),
        identity_scope="grantor",
        expires_at=4_000_000_000,
        control_card=ControlCardBinding(
            control_id=control.access_id,
            issuer_ref=control.issuer_ref,
            issuer_kind=control.issuer_kind,
            issuer_label=control.issuer_label,
            control_revision=control.card_revision,
        ),
    )
    return ResolvedCardComposition(
        caller_card=caller,
        control_card=control,
        effective_card=effective_card_authority(caller, control),
    )


def test_policy_and_tool_call_parsing_are_transport_neutral() -> None:
    policy = managed_mcp_auth_policy(
        {
            "mode": "managed",
            "authority_id": "delegated_client",
            "tools": {"records.read": {"grants": ["records:read"]}},
        }
    )

    assert policy is not None
    assert policy.tool_policies["records.read"].grants == ("records:read",)
    assert extract_mcp_tool_calls(
        json.dumps(
            {
                "jsonrpc": "2.0",
                "id": 7,
                "method": "tools/call",
                "params": {"name": "records.read"},
            }
        ).encode()
    ) == [(7, "records.read")]


def test_mcp_intersects_the_card_with_the_active_catalog() -> None:
    boundary, record = _boundary()
    policy = managed_mcp_auth_policy(
        {"mode": "managed", "selected_tool_grants": True}
    )
    assert policy is not None

    allowed = authorize_mcp_capabilities(
        boundary=boundary,
        policy=policy,
        catalog=_catalog(),
        grant_record=record,
        request_resource=RESOURCE,
        user_roles=("user",),
        user_permissions=("records:read",),
        tool_calls=[(1, "records.read")],
    )
    removed = authorize_mcp_capabilities(
        boundary=boundary,
        policy=policy,
        catalog=_catalog(tools={"records.write": {"grants": ["records:write"]}}),
        grant_record=record,
        request_resource=RESOURCE,
        user_roles=("user",),
        user_permissions=("records:read",),
        tool_calls=[(1, "records.read")],
    )

    assert allowed.allowed
    assert allowed.available_grants == frozenset({"records:read"})
    assert not removed.allowed
    assert removed.denial is not None
    assert removed.denial.is_rpc
    assert removed.denial.payload["error"]["code"] == (
        "delegated_capability_no_longer_available"
    )


def test_rest_requires_the_operation_selected_on_the_card() -> None:
    boundary, record = _boundary(operations=[])
    policy = managed_rest_auth_policy(
        {
            "mode": "managed",
            "selected_operation_grants": True,
            "operations": {"records.read": {"grants": ["records:read"]}},
        }
    )
    assert policy is not None

    decision = authorize_rest_capabilities(
        boundary=boundary,
        policy=policy,
        catalog=_catalog(),
        grant_record=record,
        request_resource=RESOURCE,
        operation="records.read",
        user_roles=("user",),
        user_permissions=("records:read",),
    )

    assert not decision.allowed
    assert decision.denial is not None
    assert decision.denial.reason == "operation_not_consented"


def test_rest_names_control_when_claim_is_present_but_control_excludes_operation() -> None:
    boundary, record = _boundary(operations=[])
    policy = managed_rest_auth_policy(
        {
            "mode": "managed",
            "selected_operation_grants": True,
            "operations": {"records.read": {"grants": ["records:read"]}},
        }
    )
    assert policy is not None

    decision = authorize_rest_capabilities(
        boundary=boundary,
        policy=policy,
        catalog=_catalog(),
        grant_record=record,
        request_resource=RESOURCE,
        operation="records.read",
        user_roles=("user",),
        user_permissions=("records:read",),
        card_composition=_control_composition(),
    )

    assert not decision.allowed
    assert decision.denial is not None
    assert decision.denial.reason == "operation_not_consented"
    assert decision.denial.required_grants == frozenset({"records:read"})
    assert decision.denial.missing_grants == frozenset()
    assert decision.denial.payload is not None
    assert decision.denial.payload["ret"]["blocking_card"]["role"] == "control"
    assert decision.denial.payload["ret"]["recovery"]["request_user_consent"] is False
    assert decision.denial.payload["ret"]["recovery"]["edit_route_available"] is False


def test_rest_missing_operation_recovers_operation_and_its_claim_together() -> None:
    boundary, record = _boundary(operations=[])
    policy = managed_rest_auth_policy(
        {
            "mode": "managed",
            "selected_operation_grants": True,
            "operations": {"records.write": {"grants": ["records:write"]}},
        }
    )
    assert policy is not None

    decision = authorize_rest_capabilities(
        boundary=boundary,
        policy=policy,
        catalog=_catalog(),
        grant_record=record,
        request_resource=RESOURCE,
        operation="records.write",
        user_roles=("user",),
        user_permissions=("records:read",),
    )

    assert not decision.allowed
    assert decision.denial is not None
    assert decision.denial.reason == "operation_not_consented"
    assert decision.denial.required_grants == frozenset({"records:write"})
    assert decision.denial.missing_grants == frozenset({"records:write"})
    assert decision.denial.available_grants == frozenset({"records:read"})


def test_mcp_missing_operation_recovers_operation_and_its_claim_together() -> None:
    boundary, record = _boundary(operations=[])
    policy = managed_mcp_auth_policy(
        {"mode": "managed", "selected_tool_grants": True}
    )
    assert policy is not None

    decision = authorize_mcp_capabilities(
        boundary=boundary,
        policy=policy,
        catalog=_catalog(),
        grant_record=record,
        request_resource=RESOURCE,
        user_roles=("user",),
        user_permissions=("records:read",),
        tool_calls=[(7, "records.write")],
    )

    assert not decision.allowed
    assert decision.denial is not None
    assert decision.denial.reason == "operation_not_consented"
    assert decision.denial.rpc_id == 7
    assert decision.denial.payload is not None
    assert decision.denial.payload["ret"]["required_grants"] == [
        "records:write"
    ]
    assert decision.denial.payload["ret"]["missing_grants"] == [
        "records:write"
    ]


def test_equal_tool_names_are_authorized_only_on_the_selected_resource() -> None:
    envelope = CredentialEnvelope(
        credential_kind="delegated_client_access",
        issuer_authority_id="delegated_client",
        subject="integration:cli:user-1",
        attrs={
            "resource_grants": {
                RESOURCE: ["records:read"],
                OTHER_RESOURCE: ["records:read"],
            },
            "scopes": ["records:read"],
        },
    )
    record = {
        "operations": ["search"],
        "resource_operations": {
            RESOURCE: ["search"],
            OTHER_RESOURCE: [],
        },
    }

    first = authorize_credential_boundary(
        authority_id="delegated_client",
        required_roles=(),
        required_permissions=(),
        user_roles=("user",),
        user_permissions=("records:read",),
        envelope=envelope,
        grant_record=record,
        request_resource=RESOURCE,
        catalog=_catalog(),
        public_base="https://host.example",
    )
    second = authorize_credential_boundary(
        authority_id="delegated_client",
        required_roles=(),
        required_permissions=(),
        user_roles=("user",),
        user_permissions=("records:read",),
        envelope=envelope,
        grant_record=record,
        request_resource=OTHER_RESOURCE,
        catalog=_catalog(),
        public_base="https://host.example",
    )

    assert first.allowed and first.granted_operations == frozenset({"search"})
    assert second.allowed and second.granted_operations == frozenset()


def test_wildcard_role_row_does_not_steal_the_resource_match() -> None:
    """The steuer-automation live failure: a card carries the all-resource
    row ``*`` (role grants only, no operations) beside a specific door row
    holding every tool. First-match selection judged the request by ``*`` and
    refused tools the specific row plainly granted; the boundary must judge
    by the MOST SPECIFIC matching row."""
    door = "https://host.example/api/integrations/bundles/t/p/kdcube-services@1-0/public/mcp/productivity"
    pattern = "*/api/integrations/bundles/*/*/kdcube-services@1-0/public/mcp/productivity*"
    envelope = CredentialEnvelope(
        credential_kind="delegated_client_access",
        issuer_authority_id="delegated_client",
        subject="integration:automation:card-1:user-1",
        attrs={
            # dict order puts the wildcard row FIRST, the shape that failed.
            "resource_grants": {
                "*": ["kdcube:role:super-admin"],
                pattern: ["mail:read", "mail:draft"],
            },
            "resource_operations": {
                "*": [],
                pattern: ["productivity_mail_search", "productivity_mail_draft"],
            },
            "scopes": ["kdcube:role:super-admin", "mail:read", "mail:draft"],
        },
    )
    decision = authorize_credential_boundary(
        authority_id="delegated_client",
        required_roles=(),
        required_permissions=(),
        user_roles=("user",),
        user_permissions=("mail:read",),
        envelope=envelope,
        grant_record={"operations": []},
        request_resource=door,
        catalog=_catalog(),
        public_base="https://host.example",
    )
    assert decision.allowed
    assert decision.matched_resource == pattern
    assert decision.granted_operations == frozenset(
        {"productivity_mail_search", "productivity_mail_draft"}
    )
    # An exact row beats every pattern.
    exact_envelope = CredentialEnvelope(
        credential_kind="delegated_client_access",
        issuer_authority_id="delegated_client",
        subject="integration:automation:card-1:user-1",
        attrs={
            "resource_grants": {"*": [], pattern: [], door: ["mail:read"]},
            "resource_operations": {door: ["productivity_mail_search"]},
            "scopes": ["mail:read"],
        },
    )
    exact = authorize_credential_boundary(
        authority_id="delegated_client",
        required_roles=(),
        required_permissions=(),
        user_roles=("user",),
        user_permissions=("mail:read",),
        envelope=exact_envelope,
        grant_record={"operations": []},
        request_resource=door,
        catalog=_catalog(),
        public_base="https://host.example",
    )
    assert exact.allowed and exact.matched_resource == door


def test_a_realm_resolved_mail_send_keeps_its_access_fingerprint():
    metadata = {
        "service": {"id": "mail", "label": "Mail"},
        "grants": ["mail:send"],
        "accounts": None,
        "read_only": False,
        "recipients": ["bcc", "cc", "to"],
        "sends": True,
        "not_given": ["attachments_base64", "body_html", "files"],
        "shown_files": ["files"],
    }
    assert _declared_access_digest("productivity_mail_send", metadata) == "b20cada5dfe66236cfc1590a407b3b37"


def test_a_realm_resolved_file_draft_gets_a_valid_access_fingerprint():
    metadata = {
        "service": {"id": "mail", "label": "Mail"},
        "grants": ["mail:draft"],
        "accounts": None,
        "read_only": False,
        "recipients": ["bcc", "cc", "to"],
        "not_given": ["attachments_base64", "file_as_sent", "files"],
        "shown_files": ["files"],
    }
    assert _declared_access_digest("productivity_mail_draft", metadata)
