# SPDX-License-Identifier: MIT
# Copyright (c) 2026 Elena Viter

from __future__ import annotations

import dataclasses
from dataclasses import dataclass
from types import SimpleNamespace
from typing import Any

import pytest

from connection_hub.delegated_credentials.automation_access import (
    AutomationAccessService,
)
from connection_hub.delegated_credentials.cards.model import (
    CARD_STATE_ACTIVE,
    CARD_STATE_REVOKED,
    CONTROL_COMPOSITION_OR,
    CardAuthority,
    NamedServiceSelection,
)
from connection_hub.delegated_credentials.catalog.check_view import (
    INDEX_FIELD,
    CheckCatalog,
    check_view_fields,
    parse_index,
    parse_row,
    row_field,
)
from connection_hub.delegated_credentials.catalog.models import CatalogDocument
from connection_hub.delegated_credentials.controls.effective import (
    intersect_card_authority_selection,
)
from connection_hub.delegated_credentials.controls.project_person import (
    PROJECT_PERSON_CONTROL_AUDIT_PROVENANCE,
    PROJECT_PERSON_CONTROL_PROPERTY,
    ProjectPersonControlIdentity,
)
from connection_hub.delegated_credentials.controls.snapshot import (
    materialize_control_snapshot,
)
from connection_hub.delegated_credentials.project_authorization import (
    ProjectAuthorizationError,
    ResolverBackedProjectAuthorizationPort,
    PROJECT_PERSON_CONTROL_CREATE,
    PROJECT_PERSON_CONTROL_READ,
    PROJECT_PERSON_CONTROL_REVOKE,
    PROJECT_PERSON_CONTROL_UPDATE,
    PROJECT_PERSON_MY_CARD_SEED,
    ProjectAuthorizationDecision,
    ViewerAuthority,
)
from connection_hub.delegated_credentials.project_person_access import (
    PROJECT_PERSON_CONTROL_MIGRATION_PROVENANCE,
    PROJECT_PERSON_CONTROL_MIGRATION_SCHEMA,
    PROJECT_PERSON_CONTROL_PROJECT_CREATION_PROVENANCE,
    PROJECT_PERSON_CONTROL_PROJECT_CREATION_SCHEMA,
    PROJECT_PERSON_MY_CARD_SEED_PROVENANCE,
    ProjectPersonControlLifecycle,
)
from connection_hub.delegated_credentials.project_identity_lifecycle import (
    PROJECT_IDENTITY_EDGE_PROVENANCE,
    ProjectPersonCardIdentity,
)
from connection_hub.delegated_credentials.project_identity_authorization import (
    ProjectOperationRequest,
)


PROJECT_REF = "work:project:quickstart"
ADMIN = "platform-admin-1"
TARGET = "platform-user-2"
RESOURCE = "https://board.example.test/mcp"
OPERATION = "review.accept"
GRANT = "work:review"


@dataclass(frozen=True)
class _Record:
    authority: CardAuthority

    def __getattr__(self, name: str) -> Any:
        return getattr(self.authority, name)

    def to_public_dict(self) -> dict[str, Any]:
        return self.authority.to_dict()


class _Port:
    def __init__(
        self, *, deny_actor: str = "", mismatch: bool = False, deny_operations: frozenset = frozenset()
    ) -> None:
        self.deny_actor = deny_actor
        self.mismatch = mismatch
        # Refuse only these operations (a member: reads their own, writes nothing).
        self.deny_operations = deny_operations
        self.requests = []

    async def authorize_project_person_control(self, request):
        self.requests.append(request)
        if request.actor_subject == self.deny_actor:
            return ProjectAuthorizationDecision.deny(
                request,
                reason="project_person_control_admin_required",
            )
        if request.operation in self.deny_operations:
            return ProjectAuthorizationDecision.deny(
                request,
                reason="project_person_control_decided_by_admin",
            )
        decision = ProjectAuthorizationDecision.allow(
            request,
            delegable_grants=("work:admin", "work:review"),
            platform_admin=True,
            evidence={"membership_revision": 7},
        )
        if self.mismatch:
            return dataclasses.replace(decision, target_subject="platform-user-3")
        return decision


class _Host:
    def __init__(self) -> None:
        self.records: dict[tuple[str, str], tuple[_Record, str]] = {}
        self.notifications: list[tuple[str, str]] = []
        self.update_calls: list[dict[str, Any]] = []
        self.forget_calls: list[tuple[_Record, _Record]] = []

    async def _load_record_any_state(self, access_id, *, grantor_subject):
        return self.records.get((grantor_subject, access_id))

    async def _load_record(self, access_id, *, grantor_subject):
        loaded = self.records.get((grantor_subject, access_id))
        if loaded is None or loaded[1] != CARD_STATE_ACTIVE:
            return None
        return loaded[0]

    async def _ensure_control_snapshot(self, record):
        return record

    async def _active_catalog(self):
        return CatalogDocument.build(
            {
                "delegated_credentials": {
                    "oauth": {
                        "resources": [
                            {
                                "resource": RESOURCE,
                                "grants": [GRANT],
                                "tools": {OPERATION: {"grants": [GRANT]}},
                            }
                        ]
                    }
                }
            }
        )

    async def _catalog_for_check(self, resources):
        """Their rows, in the stored form."""
        fields = check_view_fields(await self._active_catalog(), redis_run_id="run")
        index = parse_index(fields[INDEX_FIELD], current_run_id="run")
        return CheckCatalog(index, {
            n: parse_row(index, n, fields[row_field(n)]) for n in index.positions_for(resources)})

    @staticmethod
    def _version_of(active):
        return active.version

    async def _catalog_config(self, active, *, owner_subject):
        del active, owner_subject
        return SimpleNamespace(resources=())

    async def _persist_record(self, record, *, expected_revision):
        assert expected_revision == 0
        key = (record.grantor_subject, record.access_id)
        assert key not in self.records
        self.records[key] = (record, CARD_STATE_ACTIVE)

    async def _control_card_public_view(
        self,
        user,
        record,
        *,
        state,
        _delegable_grants,
        _platform_admin,
    ):
        return {
            **record.to_public_dict(),
            "state": state,
            "catalog_drift": {},
            "resource_offers": [],
            "view_context": {
                "user_id": user["user_id"],
                "delegable_grants": list(_delegable_grants),
                "platform_admin": _platform_admin,
            },
        }

    async def _resolve_card_authority(self, **kwargs):
        self.resolve_call = kwargs
        return SimpleNamespace(
            error={"ok": False, "error": "selection_resolution_reached"},
        )

    async def notify_change(self, subject, *, action, access=None, access_id=""):
        del access, access_id
        self.notifications.append((subject, action))

    async def update_access(self, user, **kwargs):
        self.update_calls.append({"user": user, **kwargs})
        key = (user["user_id"], kwargs["access_id"])
        existing, _state = self.records[key]
        assert kwargs.get("expected_card_revision") in (
            None,
            existing.card_revision,
        )
        resource_grants = kwargs.get("resource_grants", existing.resource_grants)
        resource_operations = kwargs.get(
            "resource_operations",
            existing.resource_operations,
        )
        named_service_operations = NamedServiceSelection.from_stored(
            kwargs.get(
                "named_service_operations",
                existing.named_service_operations.to_stored(),
            ),
            present=True,
        )
        candidate = _Record(
            dataclasses.replace(
                existing.authority,
                card_revision=existing.card_revision + 1,
                label=kwargs.get("label") or existing.label,
                operations=tuple(
                    sorted(
                        {
                            operation
                            for operations in resource_operations.values()
                            for operation in operations
                        }
                    )
                ),
                resource_grants={
                    resource: tuple(grants)
                    for resource, grants in resource_grants.items()
                },
                resource_operations={
                    resource: tuple(operations)
                    for resource, operations in resource_operations.items()
                },
                named_service_operations=named_service_operations,
                account_scope=kwargs.get("account_scope", existing.account_scope),
                properties=kwargs.get("properties", existing.properties),
                composition_mode=kwargs.get("composition_mode", existing.composition_mode),
            )
        )
        transform = kwargs["_record_transform"]
        updated = transform(existing, candidate)
        self.records[key] = (updated, CARD_STATE_ACTIVE)
        await self.notify_change(
            kwargs["_notification_subject"],
            action="updated",
            access=updated.to_public_dict(),
        )
        return {"ok": True, "access": updated.to_public_dict(), "pruned": {}}

    async def _forget_record(self, record, *, revoked_record):
        self.forget_calls.append((record, revoked_record))
        key = (record.grantor_subject, record.access_id)
        assert self.records[key][0] is record
        self.records[key] = (revoked_record, revoked_record.state)


class _ResolvedSelection:
    @staticmethod
    def to_public_dict() -> dict[str, Any]:
        return {"resources": [], "claims": [], "named_service_operations": []}


class _SelectionHost(_Host):
    @staticmethod
    def _configured_resource(resource, *, config):
        del resource, config
        return None

    async def _resolve_card_authority(self, **kwargs):
        resource_grants = {
            resource: tuple(grants)
            for resource, grants in dict(kwargs.get("resource_grants") or {}).items()
        }
        resource_operations = {
            resource: tuple(operations)
            for resource, operations in dict(
                kwargs.get("resource_operations") or {}
            ).items()
        }
        return SimpleNamespace(
            error=None,
            revoke=False,
            operations=tuple(
                sorted(
                    {
                        operation
                        for operations in resource_operations.values()
                        for operation in operations
                    }
                )
            ),
            resource_grants=resource_grants,
            resource_operations=resource_operations,
            named_service_operations=NamedServiceSelection.none(),
            named_services={},
            account_scope=kwargs.get("account_scope") or {},
            identity_scope="grantor",
            properties=dict(kwargs.get("properties") or {}),
            reconciled=_ResolvedSelection(),
        )


def _lifecycle(host: _Host, port: Any) -> ProjectPersonControlLifecycle:
    return ProjectPersonControlLifecycle(
        host=host,
        authorization_port=port,
        authority_from_record=lambda record: record.authority,
        record_from_authority=_Record,
    )


async def _create(
    lifecycle: ProjectPersonControlLifecycle,
    *,
    actor: str = ADMIN,
    request_id: str = "request-create",
    migration: bool = False,
    project_creation: bool = False,
):
    return await lifecycle.create(
        actor_subject=actor,
        project_ref=PROJECT_REF,
        target_subject=TARGET,
        request_id=request_id,
        label="Quickstart member",
        migration=migration,
        project_creation=project_creation,
    )


@pytest.mark.asyncio
async def test_missing_authorization_port_is_default_closed() -> None:
    host = _Host()

    result = await _create(_lifecycle(host, None))

    assert result == {
        "ok": False,
        "error": "project_person_control_authorization_unavailable",
        "reason": "authorization_port_not_configured",
        "retryable": True,
        "status": 503,
    }
    assert host.records == {}


@pytest.mark.asyncio
async def test_decision_for_another_target_is_refused_before_storage() -> None:
    host = _Host()

    result = await _create(_lifecycle(host, _Port(mismatch=True)))

    assert result["error"] == "project_person_control_authorization_invalid"
    assert result["reason"] == "project_authorization_target_mismatch"
    assert host.records == {}


@pytest.mark.asyncio
async def test_create_is_project_held_target_named_and_audited() -> None:
    host = _Host()
    port = _Port()

    result = await _create(_lifecycle(host, port))

    identity = ProjectPersonControlIdentity.build(
        project_ref=PROJECT_REF,
        target_subject=TARGET,
    )
    stored, state = host.records[(identity.project_subject, identity.control_id)]
    person_identity = ProjectPersonCardIdentity.build(
        project_ref=PROJECT_REF,
        person_subject=TARGET,
    )
    my_card, my_card_state = host.records[(TARGET, person_identity.my_card_id)]
    audit = stored.provenance[PROJECT_PERSON_CONTROL_AUDIT_PROVENANCE]
    assert result["ok"] is True
    assert result["created"] is True
    assert state == CARD_STATE_ACTIVE
    assert stored.grantor_subject == identity.project_subject
    assert stored.grantor_subject != TARGET
    assert stored.properties[PROJECT_PERSON_CONTROL_PROPERTY]["target_subject"] == TARGET
    assert PROJECT_PERSON_CONTROL_MIGRATION_PROVENANCE not in stored.provenance
    assert PROJECT_PERSON_CONTROL_PROJECT_CREATION_PROVENANCE not in stored.provenance
    assert my_card_state == CARD_STATE_ACTIVE
    assert my_card.grantor_subject == TARGET
    assert my_card.delegate_subject == TARGET
    assert my_card.resource_grants == stored.resource_grants
    assert my_card.resource_operations == stored.resource_operations
    assert my_card.named_service_operations == stored.named_service_operations
    assert my_card.account_scope == stored.account_scope
    assert my_card.control_card is not None
    assert my_card.control_card.control_id == identity.control_id
    assert my_card.control_card.holder_subject == identity.project_subject
    assert my_card.control_card.issuer_label == "Control Card"
    assert my_card.issuer_label == "Control Card"
    assert (
        CardAuthority.from_mapping(my_card.authority.to_dict()).control_card
        == my_card.control_card
    )
    assert my_card.provenance[PROJECT_IDENTITY_EDGE_PROVENANCE]["edge_ref"] == (
        person_identity.edge_ref
    )
    assert result["my_card_created"] is True
    assert result["my_card"]["access_id"] == person_identity.my_card_id
    assert result["project_identity_edge"]["edge_ref"] == person_identity.edge_ref
    assert audit["action"] == "created"
    assert audit["actor_subject"] == ADMIN
    assert audit["request_id"] == "request-create"
    assert host.notifications == [(TARGET, "project_person_control_created")]
    assert port.requests[0].operation == PROJECT_PERSON_CONTROL_CREATE
    assert "creator" not in dataclasses.asdict(port.requests[0])


@pytest.mark.asyncio
async def test_ordinary_new_my_card_starts_equal_to_its_selected_control_card() -> None:
    host = _SelectionHost()
    lifecycle = _lifecycle(host, _Port())

    result = await lifecycle.create(
        actor_subject=ADMIN,
        project_ref=PROJECT_REF,
        target_subject=TARGET,
        request_id="request-create-selected",
        resource_grants={RESOURCE: [GRANT]},
        resource_operations={RESOURCE: [OPERATION]},
        account_scope={"slack": {"account-1": ["post"]}},
        label="Quickstart member",
    )

    control_identity = ProjectPersonControlIdentity.build(
        project_ref=PROJECT_REF,
        target_subject=TARGET,
    )
    person_identity = ProjectPersonCardIdentity.build(
        project_ref=PROJECT_REF,
        person_subject=TARGET,
    )
    control = host.records[
        (control_identity.project_subject, control_identity.control_id)
    ][0]
    my_card = host.records[(TARGET, person_identity.my_card_id)][0]
    assert result["ok"] is True
    assert my_card.operations == control.operations == (OPERATION,)
    assert my_card.resource_grants == control.resource_grants == {
        RESOURCE: (GRANT,)
    }
    assert my_card.resource_operations == control.resource_operations == {
        RESOURCE: (OPERATION,)
    }
    assert my_card.account_scope == control.account_scope == {
        "slack": {"account-1": ("post",)}
    }


@pytest.mark.asyncio
async def test_create_accepts_upstream_union_composition() -> None:
    host = _Host()

    result = await _lifecycle(host, _Port()).create(
        actor_subject=ADMIN,
        project_ref=PROJECT_REF,
        target_subject=TARGET,
        request_id="request-create-or",
        composition_mode=CONTROL_COMPOSITION_OR,
        label="Quickstart member",
    )

    assert result["ok"] is True, result
    identity = ProjectPersonControlIdentity.build(project_ref=PROJECT_REF, target_subject=TARGET)
    assert host.records[(identity.project_subject, identity.control_id)][0].composition_mode == "or"


@pytest.mark.asyncio
async def test_an_admin_edits_its_own_project_card_and_it_saves() -> None:
    """The operator's rule (W260): a project admin changes any Card, their own
    included. The board's Team > People writes it under that admin's session,
    so the actor is the target and the policy port decides."""

    host = _Host()
    await _create(_lifecycle(host, _Port()))
    host.update_calls.clear()
    admin_port = _Port()

    result = await _lifecycle(host, admin_port).update(
        actor_subject=TARGET,
        project_ref=PROJECT_REF,
        target_subject=TARGET,
        request_id="request-own-update",
        label="Wider",
    )

    assert result["ok"] is True, result
    assert len(host.update_calls) == 1
    assert [request.operation for request in admin_port.requests] == [PROJECT_PERSON_CONTROL_UPDATE]


@pytest.mark.asyncio
async def test_a_member_is_refused_its_own_project_card_by_the_policy() -> None:
    host = _Host()
    await _create(_lifecycle(host, _Port()))
    host.update_calls.clear()
    member_port = _Port(deny_operations=frozenset({PROJECT_PERSON_CONTROL_UPDATE}))

    result = await _lifecycle(host, member_port).update(
        actor_subject=TARGET,
        project_ref=PROJECT_REF,
        target_subject=TARGET,
        request_id="request-own-update",
        label="Wider",
    )

    assert result == {
        "ok": False,
        "error": "project_person_control_decided_by_admin",
        "status": 403,
    }
    assert host.update_calls == []


@pytest.mark.asyncio
async def test_update_accepts_upstream_union_without_rewriting_my() -> None:
    host = _Host()
    lifecycle = _lifecycle(host, _Port())
    await _create(lifecycle)
    host.update_calls.clear()
    person = ProjectPersonCardIdentity.build(project_ref=PROJECT_REF, person_subject=TARGET)
    original_my = host.records[(TARGET, person.my_card_id)][0].authority.to_dict()

    result = await lifecycle.update(
        actor_subject=ADMIN,
        project_ref=PROJECT_REF,
        target_subject=TARGET,
        request_id="request-update-or",
        composition_mode=CONTROL_COMPOSITION_OR,
        expected_card_revision=1,
    )

    assert result["ok"] is True, result
    assert host.update_calls[0]["composition_mode"] == "or"
    assert host.records[(TARGET, person.my_card_id)][0].authority.to_dict() == original_my


@pytest.mark.asyncio
async def test_admin_update_uses_exact_decision_ceiling_and_appends_audit() -> None:
    host = _Host()
    port = _Port()
    lifecycle = _lifecycle(host, port)
    await _create(lifecycle)
    host.notifications.clear()

    result = await lifecycle.update(
        actor_subject=ADMIN,
        project_ref=PROJECT_REF,
        target_subject=TARGET,
        request_id="request-update",
        label="Narrowed member",
        expected_card_revision=1,
    )

    identity = ProjectPersonControlIdentity.build(
        project_ref=PROJECT_REF,
        target_subject=TARGET,
    )
    stored, _state = host.records[(identity.project_subject, identity.control_id)]
    call = host.update_calls[0]
    audit = stored.provenance[PROJECT_PERSON_CONTROL_AUDIT_PROVENANCE]
    assert result["ok"] is True
    assert call["_delegable_grants"] == ("work:admin", "work:review")
    assert call["_platform_admin"] is True
    assert call["_notification_subject"] == TARGET
    assert call["user"] == {
        "user_id": identity.project_subject,
        "roles": [],
        "permissions": [],
    }
    assert audit["action"] == "updated"
    assert audit["actor_subject"] == ADMIN
    assert audit["request_id"] == "request-update"
    assert audit["changed_fields"] == ["label"] and "Narrowed member" not in str(audit)
    assert host.notifications == [(TARGET, "updated")]


@pytest.mark.asyncio
async def test_creator_bootstrap_is_an_explicit_port_decision() -> None:
    host = _Host()
    port = _Port()

    result = await _create(
        _lifecycle(host, port),
        actor=TARGET,
        request_id="request-creator-bootstrap",
    )

    assert result["ok"] is True
    assert port.requests[0].actor_subject == TARGET
    assert port.requests[0].operation == PROJECT_PERSON_CONTROL_CREATE


@pytest.mark.asyncio
async def test_named_service_only_create_still_resolves_the_decision_ceiling() -> None:
    host = _Host()
    lifecycle = _lifecycle(host, _Port())

    result = await lifecycle.create(
        actor_subject=ADMIN,
        project_ref=PROJECT_REF,
        target_subject=TARGET,
        request_id="request-named-service-create",
        named_service_operations={"press": ["read"]},
        label="Quickstart member",
    )

    assert result == {"ok": False, "error": "selection_resolution_reached"}
    assert host.resolve_call["named_service_operations"] == {
        "press": ["read"],
    }
    assert host.resolve_call["_delegable_grants"] == (
        "work:admin",
        "work:review",
    )


def _select_control(host: _Host) -> CardAuthority:
    identity = ProjectPersonControlIdentity.build(
        project_ref=PROJECT_REF,
        target_subject=TARGET,
    )
    stored, state = host.records[(identity.project_subject, identity.control_id)]
    selected = materialize_control_snapshot(
        dataclasses.replace(
            stored.authority,
            operations=(OPERATION,),
            resource_grants={RESOURCE: (GRANT,)},
            resource_operations={RESOURCE: (OPERATION,)},
        ),
        basis_catalog_version=stored.catalog_version,
        origin="updated",
    )
    host.records[(identity.project_subject, identity.control_id)] = (
        _Record(selected),
        state,
    )
    return selected


@pytest.mark.asyncio
async def test_seed_my_card_is_control_capped_one_shot_and_exactly_replayable() -> None:
    host = _Host()
    port = _Port()
    lifecycle = _lifecycle(host, port)
    await _create(lifecycle, migration=True)
    control = _select_control(host)
    identity = ProjectPersonCardIdentity.build(
        project_ref=PROJECT_REF,
        person_subject=TARGET,
    )
    before, _state = host.records[(TARGET, identity.my_card_id)]

    first = await lifecycle.seed_my_card(
        actor_subject=ADMIN,
        project_ref=PROJECT_REF,
        target_subject=TARGET,
        request_id="request-seed-1",
        resource_grants={RESOURCE: ["work:admin", GRANT]},
        resource_operations={RESOURCE: ["review.return", OPERATION]},
    )
    replay = await lifecycle.seed_my_card(
        actor_subject=ADMIN,
        project_ref=PROJECT_REF,
        target_subject=TARGET,
        request_id="request-seed-retry",
        resource_grants={RESOURCE: [GRANT, "work:admin"]},
        resource_operations={RESOURCE: [OPERATION, "review.return"]},
    )
    conflict = await lifecycle.seed_my_card(
        actor_subject=ADMIN,
        project_ref=PROJECT_REF,
        target_subject=TARGET,
        request_id="request-seed-conflict",
        resource_grants={RESOURCE: [GRANT]},
        resource_operations={RESOURCE: [OPERATION]},
    )

    stored, state = host.records[(TARGET, identity.my_card_id)]
    marker = stored.provenance[PROJECT_PERSON_MY_CARD_SEED_PROVENANCE]
    control_marker = control.provenance[PROJECT_PERSON_CONTROL_MIGRATION_PROVENANCE]
    assert first["ok"] is True and first["seeded"] is True
    assert replay["ok"] is True and replay["seeded"] is False
    assert conflict == {
        "ok": False,
        "error": "project_person_my_card_seed_conflict",
        "status": 409,
    }
    assert state == CARD_STATE_ACTIVE
    assert stored.card_revision == 2
    assert stored.resource_grants == {RESOURCE: (GRANT,)}
    assert stored.resource_operations == {RESOURCE: (OPERATION,)}
    assert stored.operations == (OPERATION,)
    assert stored.label == before.label
    assert stored.properties == before.properties
    assert stored.control_card == before.control_card
    assert marker["control_id"] == control.access_id
    assert marker["control_revision"] == control.card_revision
    assert marker["origin"] == "migration"
    assert control_marker["schema"] == PROJECT_PERSON_CONTROL_MIGRATION_SCHEMA
    assert control_marker["actor_subject"] == ADMIN
    assert control_marker["request_id"] == "request-create"
    assert port.requests[-3].operation == PROJECT_PERSON_MY_CARD_SEED
    assert len(host.update_calls) == 1


@pytest.mark.asyncio
async def test_project_creator_seed_uses_distinct_immutable_origin() -> None:
    host = _Host()
    lifecycle = _lifecycle(host, _Port())
    await _create(lifecycle, project_creation=True)
    control = _select_control(host)

    result = await lifecycle.seed_my_card(
        actor_subject=ADMIN,
        project_ref=PROJECT_REF,
        target_subject=TARGET,
        request_id="request-project-creator-seed",
        resource_grants={RESOURCE: [GRANT]},
        resource_operations={RESOURCE: [OPERATION]},
    )

    origin = control.provenance[PROJECT_PERSON_CONTROL_PROJECT_CREATION_PROVENANCE]
    assert result["ok"] is True
    assert result["seeded"] is True
    assert result["seed"]["origin"] == "project_creation"
    assert origin == {
        "schema": PROJECT_PERSON_CONTROL_PROJECT_CREATION_SCHEMA,
        "actor_subject": ADMIN,
        "request_id": "request-create",
        "created_at": origin["created_at"],
    }


@pytest.mark.asyncio
async def test_control_create_refuses_two_seed_origins_before_authorization() -> None:
    host = _Host()
    port = _Port()

    result = await _create(
        _lifecycle(host, port),
        migration=True,
        project_creation=True,
    )

    assert result == {
        "ok": False,
        "error": "project_person_control_seed_origin_conflict",
        "status": 400,
    }
    assert port.requests == []
    assert host.records == {}


@pytest.mark.asyncio
async def test_seed_refuses_a_my_card_the_person_already_changed() -> None:
    host = _Host()
    lifecycle = _lifecycle(host, _Port())
    await _create(lifecycle, migration=True)
    _select_control(host)
    identity = ProjectPersonCardIdentity.build(
        project_ref=PROJECT_REF,
        person_subject=TARGET,
    )
    stored, state = host.records[(TARGET, identity.my_card_id)]
    host.records[(TARGET, identity.my_card_id)] = (
        _Record(dataclasses.replace(stored.authority, card_revision=2)),
        state,
    )

    result = await lifecycle.seed_my_card(
        actor_subject=ADMIN,
        project_ref=PROJECT_REF,
        target_subject=TARGET,
        request_id="request-seed-managed",
        resource_grants={RESOURCE: [GRANT]},
        resource_operations={RESOURCE: [OPERATION]},
    )

    assert result == {
        "ok": False,
        "error": "project_person_my_card_already_managed",
        "status": 409,
    }
    assert host.update_calls == []


@pytest.mark.asyncio
async def test_seed_refuses_a_normally_created_project_person() -> None:
    host = _Host()
    lifecycle = _lifecycle(host, _Port())
    await _create(lifecycle)
    _select_control(host)

    result = await lifecycle.seed_my_card(
        actor_subject=ADMIN,
        project_ref=PROJECT_REF,
        target_subject=TARGET,
        request_id="request-seed-not-migrated",
        resource_grants={RESOURCE: [GRANT]},
        resource_operations={RESOURCE: [OPERATION]},
    )

    assert result == {
        "ok": False,
        "error": "project_person_my_card_seed_not_migrated",
        "status": 409,
    }
    assert host.update_calls == []


def test_cross_owner_selection_cap_intersects_every_selection_dimension() -> None:
    named_services = {
        "namespaces": {
            "records": {
                "tools": {
                    "objects": {
                        "operations": {
                            "object.get": {"grants": [GRANT]},
                            "object.search": {"grants": [GRANT]},
                        }
                    }
                }
            }
        }
    }
    card = CardAuthority(
        access_id="my-card",
        client_id="person",
        grantor_subject=TARGET,
        delegate_subject=TARGET,
        source="oauth",
        card_kind="automation",
        resource_grants={RESOURCE: (GRANT, "work:admin")},
        resource_operations={RESOURCE: (OPERATION, "review.return")},
        named_service_operations=NamedServiceSelection.exact(
            {RESOURCE: {"records": ["object.get", "object.search"]}}
        ),
        named_services=named_services,
        account_scope={"records": {"account-1": [GRANT, "work:admin"]}},
    )
    ceiling = dataclasses.replace(
        card,
        access_id="control-card",
        grantor_subject="project",
        delegate_subject="",
        resource_grants={RESOURCE: (GRANT,)},
        resource_operations={RESOURCE: (OPERATION,)},
        named_service_operations=NamedServiceSelection.exact(
            {RESOURCE: {"records": ["object.search"]}}
        ),
        account_scope={"records": {"account-1": [GRANT]}},
    )

    capped = intersect_card_authority_selection(card, ceiling)

    assert capped.resource_grants == {RESOURCE: (GRANT,)}
    assert capped.resource_operations == {RESOURCE: (OPERATION,)}
    assert capped.named_service_operations.operations == {
        RESOURCE: {"records": ("object.search",)}
    }
    assert capped.account_scope == {"records": {"account-1": (GRANT,)}}


@pytest.mark.asyncio
async def test_project_operation_resolves_the_recorded_edge_and_both_current_cards() -> None:
    host = _Host()
    lifecycle = _lifecycle(host, _Port())
    await _create(lifecycle)
    control_identity = ProjectPersonControlIdentity.build(
        project_ref=PROJECT_REF,
        target_subject=TARGET,
    )
    person_identity = ProjectPersonCardIdentity.build(
        project_ref=PROJECT_REF,
        person_subject=TARGET,
    )
    control, control_state = host.records[
        (control_identity.project_subject, control_identity.control_id)
    ]
    my_card, my_card_state = host.records[(TARGET, person_identity.my_card_id)]
    selected = {
        "resource_grants": {RESOURCE: (GRANT,)},
        "resource_operations": {RESOURCE: (OPERATION,)},
    }
    host.records[(control_identity.project_subject, control_identity.control_id)] = (
        _Record(dataclasses.replace(control.authority, **selected)),
        control_state,
    )
    host.records[(TARGET, person_identity.my_card_id)] = (
        _Record(dataclasses.replace(my_card.authority, **selected)),
        my_card_state,
    )

    decision = await lifecycle.authorize_operation(
        ProjectOperationRequest(
            person_subject=TARGET,
            project_ref=PROJECT_REF,
            resource=RESOURCE,
            operation=OPERATION,
            required_grants=(GRANT,),
        )
    )

    assert decision.allowed is True
    assert decision.reason == "project_operation_allowed"
    assert decision.edge is not None
    assert decision.edge.edge_ref == person_identity.edge_ref
    assert decision.control_card is not None
    assert decision.my_card is not None


@pytest.mark.asyncio
async def test_project_operation_service_marks_allow_and_deny_as_evaluated() -> None:
    host = _Host()
    lifecycle = _lifecycle(host, _Port())
    await _create(lifecycle)
    control_identity = ProjectPersonControlIdentity.build(
        project_ref=PROJECT_REF,
        target_subject=TARGET,
    )
    person_identity = ProjectPersonCardIdentity.build(
        project_ref=PROJECT_REF,
        person_subject=TARGET,
    )
    control, control_state = host.records[
        (control_identity.project_subject, control_identity.control_id)
    ]
    my_card, my_card_state = host.records[(TARGET, person_identity.my_card_id)]
    selected = {
        "resource_grants": {RESOURCE: (GRANT,)},
        "resource_operations": {RESOURCE: (OPERATION,)},
    }
    host.records[(control_identity.project_subject, control_identity.control_id)] = (
        _Record(dataclasses.replace(control.authority, **selected)),
        control_state,
    )
    host.records[(TARGET, person_identity.my_card_id)] = (
        _Record(dataclasses.replace(my_card.authority, **selected)),
        my_card_state,
    )
    service = AutomationAccessService.__new__(AutomationAccessService)
    service._project_person_controls = lifecycle

    allowed = await service.project_operation_authorize(
        {"user_id": TARGET},
        project_ref=PROJECT_REF,
        resource=RESOURCE,
        operation=OPERATION,
        required_grants=(GRANT,),
    )
    denied = await service.project_operation_authorize(
        {"user_id": TARGET},
        project_ref=PROJECT_REF,
        resource=RESOURCE,
        operation="review.unknown",
        required_grants=(GRANT,),
    )

    assert allowed["ok"] is True
    assert allowed["allowed"] is True
    assert denied["ok"] is True
    assert denied["allowed"] is False


@pytest.mark.asyncio
async def test_project_operation_reports_malformed_control_through_evaluator() -> None:
    host = _Host()
    lifecycle = _lifecycle(host, _Port())
    await _create(lifecycle)
    identity = ProjectPersonControlIdentity.build(
        project_ref=PROJECT_REF,
        target_subject=TARGET,
    )
    control, state = host.records[(identity.project_subject, identity.control_id)]
    malformed_properties = dict(control.properties)
    malformed_properties.pop(PROJECT_PERSON_CONTROL_PROPERTY)
    host.records[(identity.project_subject, identity.control_id)] = (
        _Record(
            dataclasses.replace(
                control.authority,
                properties=malformed_properties,
            )
        ),
        state,
    )

    decision = await lifecycle.authorize_operation(
        ProjectOperationRequest(
            person_subject=TARGET,
            project_ref=PROJECT_REF,
            resource=RESOURCE,
            operation=OPERATION,
            required_grants=(GRANT,),
        )
    )

    assert decision.allowed is False
    assert decision.reason == "control_card_identity_invalid"
    assert decision.blocking_boundary == "control_card"
    assert decision.details == {"identity_reason": "project_person_control_marker_missing"}


@pytest.mark.asyncio
async def test_admin_revoke_is_audited_and_removes_live_authority() -> None:
    host = _Host()
    port = _Port()
    lifecycle = _lifecycle(host, port)
    await _create(lifecycle)
    host.notifications.clear()

    result = await lifecycle.revoke(
        actor_subject=ADMIN,
        project_ref=PROJECT_REF,
        target_subject=TARGET,
        request_id="request-revoke",
    )

    identity = ProjectPersonControlIdentity.build(
        project_ref=PROJECT_REF,
        target_subject=TARGET,
    )
    stored, state = host.records[(identity.project_subject, identity.control_id)]
    person_identity = ProjectPersonCardIdentity.build(
        project_ref=PROJECT_REF,
        person_subject=TARGET,
    )
    _my_card, my_card_state = host.records[(TARGET, person_identity.my_card_id)]
    audit = stored.provenance[PROJECT_PERSON_CONTROL_AUDIT_PROVENANCE]
    assert result["ok"] is True
    assert result["removed"] is True
    assert state == CARD_STATE_REVOKED
    assert my_card_state == CARD_STATE_REVOKED
    assert result["project_identity_edge_removed"] is True
    assert audit["action"] == "revoked"
    assert audit["actor_subject"] == ADMIN
    assert audit["request_id"] == "request-revoke"
    assert audit["changed_fields"] == ["state"] and "changes" not in audit
    assert port.requests[-1].operation == PROJECT_PERSON_CONTROL_REVOKE
    assert host.notifications == [(TARGET, "project_person_control_revoked")]
    assert await host._load_record(
        identity.control_id,
        grantor_subject=identity.project_subject,
    ) is None


@pytest.mark.asyncio
async def test_a_member_is_refused_revoking_its_own_project_card() -> None:
    host = _Host()
    await _create(_lifecycle(host, _Port()))
    port = _Port(deny_operations=frozenset({PROJECT_PERSON_CONTROL_REVOKE}))

    result = await _lifecycle(host, port).revoke(
        actor_subject=TARGET,
        project_ref=PROJECT_REF,
        target_subject=TARGET,
        request_id="request-target-revoke",
    )

    assert result == {
        "ok": False,
        "error": "project_person_control_decided_by_admin",
        "status": 403,
    }
    assert host.forget_calls == []


@pytest.mark.asyncio
async def test_a_project_admin_edits_a_person_control_card_here_and_others_read_it() -> None:
    """W260 (operator ruling 2026-09-26): Connection Hub is the only Card
    editor. A project admin edits a person's Control Card here; anyone else
    reads it and is told an admin decides it."""

    host = _Host()
    await _create(_lifecycle(host, _Port()))

    admin_view = await _lifecycle(host, _Port()).get(
        actor_subject=TARGET, project_ref=PROJECT_REF, target_subject=TARGET, request_id="request-read",
    )
    assert admin_view["ok"] is True
    assert admin_view["viewer"] == {
        "can_edit": True,
        "reason": "project_person_control_editable_by_project_admin",
    }

    member_port = _Port(deny_operations=frozenset({PROJECT_PERSON_CONTROL_UPDATE}))
    member_view = await _lifecycle(host, member_port).get(
        actor_subject=TARGET, project_ref=PROJECT_REF, target_subject=TARGET, request_id="request-read",
    )
    assert member_view["ok"] is True
    assert member_view["viewer"] == {
        "can_edit": False,
        "reason": "project_person_control_decided_by_admin",
    }
    # The viewer question is the edit question, and it changes nothing.
    assert [request.operation for request in member_port.requests] == [
        PROJECT_PERSON_CONTROL_READ, PROJECT_PERSON_CONTROL_UPDATE,
    ]
    assert host.update_calls == []


# -- composing the person's Card with the Control Card its project holds (W260) --


async def _real_pair():
    """The Control Card and My Card the lifecycle creates, as production has them."""

    host = _Host()
    lifecycle = _lifecycle(host, _Port())
    await _create(lifecycle, migration=True)
    control_identity = ProjectPersonControlIdentity.build(project_ref=PROJECT_REF, target_subject=TARGET)
    person_identity = ProjectPersonCardIdentity.build(project_ref=PROJECT_REF, person_subject=TARGET)
    control, _ = host.records[(control_identity.project_subject, control_identity.control_id)]
    my_card, _ = host.records[(TARGET, person_identity.my_card_id)]
    return control.authority, my_card.authority


@pytest.mark.asyncio
async def test_the_lifecycle_s_own_cards_compose_through_the_project_held_path() -> None:
    from connection_hub.delegated_credentials.controls.project_person_composition import (
        compose_with_project_held_control,
        project_held_control,
    )

    control, my_card = await _real_pair()
    assert project_held_control(my_card) is not None
    composed = compose_with_project_held_control(my_card, control)
    assert composed.access_id == my_card.access_id


@pytest.mark.asyncio
async def test_human_lifecycle_reads_current_ancestor_without_my_rewrite() -> None:
    from connection_hub.delegated_credentials.cards.model import ControlCardBinding
    from connection_hub.delegated_credentials.controls.model import new_credentialless_card

    host = _Host()
    lifecycle = _lifecycle(host, _Port())
    await _create(lifecycle, migration=True)
    identity = ProjectPersonControlIdentity.build(project_ref=PROJECT_REF, target_subject=TARGET)
    person = ProjectPersonCardIdentity.build(project_ref=PROJECT_REF, person_subject=TARGET)
    child, _ = host.records[(identity.project_subject, identity.control_id)]
    child = _Record(dataclasses.replace(child.authority,
        resource_grants={RESOURCE: (GRANT,)}, resource_operations={RESOURCE: (OPERATION,)}))
    my, _ = host.records[(TARGET, person.my_card_id)]
    host.records[(TARGET, person.my_card_id)] = (_Record(dataclasses.replace(my.authority,
        resource_grants={RESOURCE: (GRANT,)}, resource_operations={RESOURCE: (OPERATION,)})), CARD_STATE_ACTIVE)
    original_my = host.records[(TARGET, person.my_card_id)][0].authority.to_dict()
    parent = new_credentialless_card(grantor_subject=identity.project_subject,
        catalog_version=child.catalog_version, control_id="ancestor", issuer_ref="issuer:ancestor",
        issuer_kind="service", initial_selection=child.authority, now=1)
    child = dataclasses.replace(child.authority, composition_mode="or", control_card=ControlCardBinding(
        control_id=parent.access_id, issuer_ref=parent.issuer_ref, issuer_kind=parent.issuer_kind,
        control_revision=parent.card_revision))
    host.records[(identity.project_subject, identity.control_id)] = (_Record(child), CARD_STATE_ACTIVE)
    host.records[(identity.project_subject, parent.access_id)] = (
        _Record(dataclasses.replace(parent, resource_grants={}, resource_operations={})), CARD_STATE_ACTIVE)
    request = ProjectOperationRequest(person_subject=TARGET, project_ref=PROJECT_REF,
        resource=RESOURCE, operation=OPERATION, required_grants=(GRANT,))
    assert (await lifecycle.authorize_operation(request)).allowed is False
    host.records[(identity.project_subject, parent.access_id)] = (
        _Record(dataclasses.replace(parent, card_revision=2)), CARD_STATE_ACTIVE)
    assert (await lifecycle.authorize_operation(request)).allowed is True
    del host.records[(identity.project_subject, parent.access_id)]
    assert (await lifecycle.authorize_operation(request)).allowed is False
    assert host.records[(TARGET, person.my_card_id)][0].authority.to_dict() == original_my


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("change", "reason"),
    [
        ({"issuer_ref": "work:project:other"}, None),
        ({"identity_scope": "delegate"}, "control_card_identity_scope_mismatch"),
        ({"state": "revoked"}, "control_card_not_active"),
    ],
)
async def test_the_project_held_composition_keeps_the_control_card_guards(change, reason) -> None:
    """Review on app-ecosystem#162: every caller gets the guards ordinary composition has."""

    from connection_hub.delegated_credentials.controls.effective import ControlCardMismatch
    from connection_hub.delegated_credentials.controls.project_person_composition import (
        compose_with_project_held_control,
    )

    control, my_card = await _real_pair()
    with pytest.raises(ControlCardMismatch) as refused:
        compose_with_project_held_control(my_card, dataclasses.replace(control, **change))
    if reason:
        assert refused.value.reason == reason


# --- W371: person-owned settings on My Card (GitHub link, commit email) ---

from connection_hub.delegated_credentials.project_identity_lifecycle import (  # noqa: E402
    MY_CARD_COMMIT_EMAIL_PROPERTY,
    MY_CARD_GITHUB_PROPERTY,
)


class _UpdatingHost(_Host):
    """Creation as in _Host, plus revision-fenced writes of an existing Card."""

    async def _persist_record(self, record, *, expected_revision):
        key = (record.grantor_subject, record.access_id)
        current = self.records.get(key)
        if current is None:
            assert expected_revision == 0
        else:
            assert current[0].card_revision == expected_revision
            assert record.card_revision == expected_revision + 1
        self.records[key] = (record, CARD_STATE_ACTIVE)


@pytest.mark.asyncio
@pytest.mark.parametrize("old_holder", ["", "unrelated-subject"])
async def test_existing_my_card_binding_is_repaired_once_without_changing_selection(
    old_holder: str,
) -> None:
    host = _UpdatingHost()
    lifecycle = _lifecycle(host, _Port())
    assert (await _create(lifecycle))["ok"] is True
    identity = ProjectPersonCardIdentity.build(
        project_ref=PROJECT_REF, person_subject=TARGET
    )
    key = (TARGET, identity.my_card_id)
    original, state = host.records[key]
    assert original.control_card is not None
    old_binding = dataclasses.replace(
        original.control_card,
        holder_subject=old_holder,
        issuer_label=TARGET,
        control_revision=0,
    )
    old_authority = dataclasses.replace(
        original.authority,
        control_card=old_binding,
        issuer_label=TARGET,
    )
    host.records[key] = (_Record(old_authority), state)

    repaired = await _create(lifecycle, request_id="repair-existing")

    assert repaired["ok"] is True
    assert repaired["created"] is False
    assert repaired["my_card_created"] is False
    after = host.records[key][0].authority
    assert after.card_revision == old_authority.card_revision + 1
    assert after.control_card == original.control_card
    assert after.issuer_label == "Control Card"
    assert dataclasses.replace(
        after,
        card_revision=old_authority.card_revision,
        control_card=old_binding,
        issuer_label=TARGET,
    ) == old_authority
    assert CardAuthority.from_mapping(after.to_dict()).control_card == after.control_card

    repeated = await _create(lifecycle, request_id="repair-existing-again")
    assert repeated["ok"] is True
    assert host.records[key][0].card_revision == after.card_revision
    assert len(host.records) == 2


@pytest.mark.asyncio
async def test_existing_my_card_with_another_control_id_is_not_repaired() -> None:
    host = _UpdatingHost()
    lifecycle = _lifecycle(host, _Port())
    assert (await _create(lifecycle))["ok"] is True
    identity = ProjectPersonCardIdentity.build(
        project_ref=PROJECT_REF, person_subject=TARGET
    )
    key = (TARGET, identity.my_card_id)
    original, state = host.records[key]
    wrong_binding = dataclasses.replace(
        original.control_card,
        control_id="another-control",
        holder_subject="",
    )
    host.records[key] = (
        _Record(dataclasses.replace(original.authority, control_card=wrong_binding)),
        state,
    )

    refused = await _create(lifecycle, request_id="refuse-wrong-control")

    assert refused["ok"] is False
    assert refused["error"] == "project_identity_my_card_control_binding_mismatch"
    assert host.records[key][0].control_card == wrong_binding


def _my_card(host: _Host, person: str = TARGET) -> CardAuthority:
    card_id = ProjectPersonCardIdentity.build(project_ref=PROJECT_REF, person_subject=person).my_card_id
    return host.records[(person, card_id)][0].authority


async def _with_my_card() -> tuple[_UpdatingHost, _Port]:
    host = _UpdatingHost()
    port = _Port()
    created = await _create(_lifecycle(host, port))
    assert created["ok"] is True, created
    port.requests.clear()
    host.notifications.clear()
    return host, port


@pytest.mark.asyncio
async def test_a_person_sets_their_own_my_card_settings_without_asking_the_project() -> None:
    host, port = await _with_my_card()
    before = _my_card(host)
    email = {"email": "person@example.test", "set_by": TARGET, "set_at": 1}
    link = {"provider_id": "github", "account_id": "acct-1", "login": "person", "linked_at": 1}

    result = await _lifecycle(host, port).set_my_card_person_properties(
        actor_subject=TARGET,
        project_ref=PROJECT_REF,
        changes={MY_CARD_COMMIT_EMAIL_PROPERTY: email, MY_CARD_GITHUB_PROPERTY: link},
        request_id="request-settings",
    )

    assert result["ok"] is True, result
    assert result["changed"] is True
    assert result["properties"] == {MY_CARD_GITHUB_PROPERTY: link, MY_CARD_COMMIT_EMAIL_PROPERTY: email}
    after = _my_card(host)
    assert after.card_revision == before.card_revision + 1
    assert after.control_card == before.control_card, "the Control Card binding is kept"
    assert after.resource_grants == before.resource_grants
    assert port.requests == [], "one's own My Card settings need no project decision"
    assert [action for _, action in host.notifications] == ["project_person_my_card_settings_changed"]

    read = await _lifecycle(host, port).my_card_person_properties(
        actor_subject=TARGET, project_ref=PROJECT_REF, request_id="request-read"
    )
    assert read["properties"] == result["properties"]
    assert read["card_revision"] == after.card_revision


@pytest.mark.asyncio
async def test_an_unchanged_setting_writes_nothing_and_none_clears_a_key() -> None:
    host, port = await _with_my_card()
    email = {"email": "person@example.test", "set_by": TARGET, "set_at": 1}
    lifecycle = _lifecycle(host, port)
    await lifecycle.set_my_card_person_properties(
        actor_subject=TARGET, project_ref=PROJECT_REF, changes={MY_CARD_COMMIT_EMAIL_PROPERTY: email}, request_id="r1"
    )
    revision = _my_card(host).card_revision

    same = await lifecycle.set_my_card_person_properties(
        actor_subject=TARGET, project_ref=PROJECT_REF, changes={MY_CARD_COMMIT_EMAIL_PROPERTY: email}, request_id="r2"
    )
    cleared = await lifecycle.set_my_card_person_properties(
        actor_subject=TARGET, project_ref=PROJECT_REF, changes={MY_CARD_COMMIT_EMAIL_PROPERTY: None}, request_id="r3"
    )

    assert same["changed"] is False and same["card_revision"] == revision
    assert cleared["changed"] is True and cleared["properties"] == {}
    assert MY_CARD_COMMIT_EMAIL_PROPERTY not in _my_card(host).properties


@pytest.mark.asyncio
async def test_only_the_named_settings_can_be_written() -> None:
    host, port = await _with_my_card()

    result = await _lifecycle(host, port).set_my_card_person_properties(
        actor_subject=TARGET,
        project_ref=PROJECT_REF,
        changes={PROJECT_PERSON_CONTROL_PROPERTY: {"forged": True}},
        request_id="request-forge",
    )

    assert result["ok"] is False
    assert result["error"] == "project_person_my_card_property_invalid"
    assert result["status"] == 400


@pytest.mark.asyncio
async def test_a_project_admin_sets_another_persons_commit_email_but_not_their_github_link() -> None:
    host, port = await _with_my_card()
    lifecycle = _lifecycle(host, port)
    email = {"email": "owner@example.test", "set_by": ADMIN, "set_at": 1}

    set_email = await lifecycle.set_my_card_person_properties(
        actor_subject=ADMIN,
        project_ref=PROJECT_REF,
        target_subject=TARGET,
        changes={MY_CARD_COMMIT_EMAIL_PROPERTY: email},
        request_id="request-migrate",
    )
    set_link = await lifecycle.set_my_card_person_properties(
        actor_subject=ADMIN,
        project_ref=PROJECT_REF,
        target_subject=TARGET,
        changes={MY_CARD_GITHUB_PROPERTY: {"account_id": "admins-own"}},
        request_id="request-link",
    )

    assert set_email["ok"] is True and set_email["person_subject"] == TARGET
    assert _my_card(host).properties[MY_CARD_COMMIT_EMAIL_PROPERTY] == email
    assert [request.operation for request in port.requests] == [PROJECT_PERSON_CONTROL_UPDATE] * 2
    assert set_link["error"] == "project_person_my_card_property_self_only"
    assert set_link["status"] == 403
    assert MY_CARD_GITHUB_PROPERTY not in _my_card(host).properties


@pytest.mark.asyncio
async def test_a_member_cannot_set_another_persons_settings() -> None:
    host, _ = await _with_my_card()
    member_port = _Port(deny_operations=frozenset({PROJECT_PERSON_CONTROL_UPDATE}))

    result = await _lifecycle(host, member_port).set_my_card_person_properties(
        actor_subject="platform-user-9",
        project_ref=PROJECT_REF,
        target_subject=TARGET,
        changes={MY_CARD_COMMIT_EMAIL_PROPERTY: {"email": "x@example.test"}},
        request_id="request-member",
    )

    assert result == {"ok": False, "error": "project_person_control_decided_by_admin", "status": 403}


@pytest.mark.asyncio
async def test_a_stale_revision_and_a_missing_my_card_are_named() -> None:
    host, port = await _with_my_card()
    lifecycle = _lifecycle(host, port)

    stale = await lifecycle.set_my_card_person_properties(
        actor_subject=TARGET,
        project_ref=PROJECT_REF,
        changes={MY_CARD_COMMIT_EMAIL_PROPERTY: {"email": "p@example.test"}},
        expected_card_revision=_my_card(host).card_revision - 1,
        request_id="request-stale",
    )
    missing = await lifecycle.my_card_person_properties(
        actor_subject="platform-user-not-on-project", project_ref=PROJECT_REF, request_id="request-missing"
    )

    assert stale == {"ok": False, "error": "project_identity_my_card_revision_conflict", "status": 409}
    assert missing == {"ok": False, "error": "project_identity_my_card_missing", "status": 409}


@pytest.mark.asyncio
async def test_an_unanswered_permission_check_is_not_shown_as_a_refusal() -> None:
    """W587 follow-up C (EMain 15:54): while the board reloaded, the policy port
    could not answer the edit question and an admin was shown "a project admin
    decides this". An unavailable port is an unknown permission, not a refusal."""

    class _ReloadingPort(_Port):
        async def authorize_project_person_control(self, request):
            if request.operation == PROJECT_PERSON_CONTROL_UPDATE:
                self.requests.append(request)
                raise RuntimeError("ApplicationNotReadyError: problem-board is reloading")
            return await super().authorize_project_person_control(request)

    host = _Host()
    await _create(_lifecycle(host, _Port()))
    view = await _lifecycle(host, _ReloadingPort()).get(
        actor_subject=TARGET, project_ref=PROJECT_REF, target_subject=TARGET, request_id="request-read",
    )
    assert view["ok"] is True
    assert view["viewer"] == {
        "can_edit": None,
        "reason": "project_person_control_permission_unavailable",
        "retryable": True,
    }


class _BoardRestartingResolver:
    """The live path at 15:48 (W587 follow-up C): the project host's application
    was still starting, so the membership call failed and the resolver named it."""

    def __init__(self, reason: str = "project_membership_provider_not_ready") -> None:
        self.reason = reason

    async def resolve_project_membership(self, *, project_ref: str, subject: str):
        raise ProjectAuthorizationError(self.reason)


def _restarting_port(reason: str = "project_membership_provider_not_ready") -> ResolverBackedProjectAuthorizationPort:
    return ResolverBackedProjectAuthorizationPort(
        resolver=_BoardRestartingResolver(reason), administrative_roles=("admin",),
    )


@pytest.mark.asyncio
async def test_a_restarting_board_is_said_so_on_the_view_and_never_as_a_refusal() -> None:
    """Operator, 2026-10-06 15:58: "It's clear that uh, something was restarted."
    The real port turns the resolver's failure into a DENY decision (status 403
    before this), which #590's raising-port test did not cover."""

    class _EditQuestionRestarting(_Port):
        async def authorize_project_person_control(self, request):
            if request.operation == PROJECT_PERSON_CONTROL_UPDATE:
                return await _restarting_port().authorize_project_person_control(request)
            return await super().authorize_project_person_control(request)

    host = _Host()
    await _create(_lifecycle(host, _Port()))
    view = await _lifecycle(host, _EditQuestionRestarting()).get(
        actor_subject=TARGET, project_ref=PROJECT_REF, target_subject=TARGET, request_id="request-read",
    )
    assert view["ok"] is True
    assert view["viewer"] == {"can_edit": None, "reason": "project_board_restarting", "retryable": True}


@pytest.mark.asyncio
async def test_a_restarting_board_refuses_reads_and_saves_as_retryable_not_forbidden() -> None:
    host = _Host()
    await _create(_lifecycle(host, _Port()))
    restarting = _lifecycle(host, _restarting_port())
    read = await restarting.get(
        actor_subject=TARGET, project_ref=PROJECT_REF, target_subject=TARGET, request_id="request-read",
    )
    saved = await restarting.update(
        actor_subject=ADMIN, project_ref=PROJECT_REF, target_subject=TARGET,
        request_id="request-update", label="Wider",
    )
    expected = {
        "ok": False, "error": "project_board_restarting",
        "reason": "project_membership_provider_not_ready", "retryable": True, "status": 503,
    }
    assert read == expected
    assert saved == expected
    assert host.update_calls == [], "fail closed: nothing is written while the board restarts"


@pytest.mark.asyncio
async def test_an_unreachable_project_host_is_an_unknown_permission_not_a_refusal() -> None:
    class _EditQuestionUnreachable(_Port):
        async def authorize_project_person_control(self, request):
            if request.operation == PROJECT_PERSON_CONTROL_UPDATE:
                port = _restarting_port("project_membership_provider_unavailable")
                return await port.authorize_project_person_control(request)
            return await super().authorize_project_person_control(request)

    host = _Host()
    await _create(_lifecycle(host, _Port()))
    view = await _lifecycle(host, _EditQuestionUnreachable()).get(
        actor_subject=TARGET, project_ref=PROJECT_REF, target_subject=TARGET, request_id="request-read",
    )
    assert view["viewer"] == {
        "can_edit": None, "reason": "project_person_control_permission_unavailable", "retryable": True,
    }
    saved = await _lifecycle(host, _restarting_port("project_membership_provider_unavailable")).update(
        actor_subject=ADMIN, project_ref=PROJECT_REF, target_subject=TARGET,
        request_id="request-update", label="Wider",
    )
    assert saved == {
        "ok": False, "error": "project_person_control_authorization_unavailable",
        "reason": "project_membership_provider_unavailable", "retryable": True, "status": 503,
    }


@pytest.mark.asyncio
async def test_a_provider_refusal_is_still_forbidden() -> None:
    # Only the two unanswered reasons are retryable; a host's own refusal stays a 403.
    saved = await _lifecycle(_Host(), _restarting_port("project_membership_provider_refused")).update(
        actor_subject=ADMIN, project_ref=PROJECT_REF, target_subject=TARGET,
        request_id="request-update", label="Wider",
    )
    assert saved == {"ok": False, "error": "project_membership_provider_refused", "status": 403}


async def _authorized_service():
    host = _Host()
    lifecycle = _lifecycle(host, _Port())
    await _create(lifecycle)
    control_identity = ProjectPersonControlIdentity.build(project_ref=PROJECT_REF, target_subject=TARGET)
    person_identity = ProjectPersonCardIdentity.build(project_ref=PROJECT_REF, person_subject=TARGET)
    control, control_state = host.records[(control_identity.project_subject, control_identity.control_id)]
    my_card, my_card_state = host.records[(TARGET, person_identity.my_card_id)]
    selected = {"resource_grants": {RESOURCE: (GRANT,)}, "resource_operations": {RESOURCE: (OPERATION,)}}
    host.records[(control_identity.project_subject, control_identity.control_id)] = (
        _Record(dataclasses.replace(control.authority, **selected)), control_state)
    host.records[(TARGET, person_identity.my_card_id)] = (
        _Record(dataclasses.replace(my_card.authority, **selected)), my_card_state)
    service = AutomationAccessService.__new__(AutomationAccessService)
    service._project_person_controls = lifecycle
    identities = lifecycle._project_identities
    reads = {"resolve": 0}
    original = identities.resolve

    async def counted(**kwargs):
        reads["resolve"] += 1
        return await original(**kwargs)

    identities.resolve = counted
    return service, reads


@pytest.mark.asyncio
@pytest.mark.parametrize("count", [2, 1000])
async def test_many_operations_are_one_exchange_with_one_chain_resolution(count) -> None:
    # Operator, 2026-10-09: "Checking 1000 operations must take same time as checking 2".
    service, reads = await _authorized_service()
    entries = [{"operation": OPERATION, "required_grants": [GRANT]}] + [
        {"operation": f"review.unknown{index}", "required_grants": [GRANT]} for index in range(count - 1)]
    answer = await service.project_operations_authorize(
        {"user_id": TARGET}, project_ref=PROJECT_REF, resource=RESOURCE, operations=entries)
    assert answer["ok"] is True and len(answer["decisions"]) == count
    assert reads["resolve"] == 1  # the chain is read once, whatever the count
    assert answer["decisions"][0]["allowed"] is True
    assert all(decision["allowed"] is False for decision in answer["decisions"][1:])


@pytest.mark.asyncio
async def test_each_batched_decision_equals_its_single_decision() -> None:
    service, _ = await _authorized_service()
    entries = [{"operation": OPERATION, "required_grants": [GRANT]},
               {"operation": "review.unknown", "required_grants": [GRANT]},
               {"operation": OPERATION, "required_grants": ["work:other"]}]
    batch = await service.project_operations_authorize(
        {"user_id": TARGET}, project_ref=PROJECT_REF, resource=RESOURCE, operations=entries)
    for entry, decision in zip(entries, batch["decisions"]):
        single = await service.project_operation_authorize(
            {"user_id": TARGET}, project_ref=PROJECT_REF, resource=RESOURCE,
            operation=entry["operation"], required_grants=tuple(entry["required_grants"]))
        single.pop("ok")
        # This fake host mints a new catalog version on each read; the batch reads it once for all.
        assert {**decision, "active_catalog_version": ""} == {**single, "active_catalog_version": ""}
    assert len({decision["active_catalog_version"] for decision in batch["decisions"]}) == 1


@pytest.mark.asyncio
async def test_a_batch_reads_the_rows_of_every_request_at_once(monkeypatch) -> None:
    service, _ = await _authorized_service()
    read, asked = _Host._catalog_for_check, []

    async def seen(self, resources):
        asked.append(set(resources))
        return await read(self, resources)

    monkeypatch.setattr(_Host, "_catalog_for_check", seen)
    entries = [{"operation": OPERATION, "request_resource": f"https://door.example/{n}"} for n in range(3)]
    await service.project_operations_authorize(
        {"user_id": TARGET}, project_ref=PROJECT_REF, resource=RESOURCE, operations=entries)
    assert asked == [{RESOURCE, *(entry["request_resource"] for entry in entries)}]


@pytest.mark.asyncio
async def test_a_batch_logs_where_its_decision_waited_with_fixed_fields_only(caplog) -> None:
    # W389: after the lean service, the decide half is what remains; one line names its Card-chain and catalog reads.
    import logging

    service, _ = await _authorized_service()
    with caplog.at_level(logging.INFO, logger="kdcube.connection_hub.project_authorize"):
        await service.project_operations_authorize(
            {"user_id": TARGET}, project_ref=PROJECT_REF, resource=RESOURCE,
            operations=[{"operation": OPERATION, "required_grants": [GRANT]}] * 2)
    lines = [record.getMessage() for record in caplog.records
             if record.getMessage().startswith("[connection-hub.project-authorize.decide]")]
    assert len(lines) == 1
    assert lines[0].startswith("[connection-hub.project-authorize.decide] operations=2 resolve_ms=")
    assert "catalog_ms=" in lines[0]
    assert TARGET not in lines[0] and PROJECT_REF not in lines[0]


@pytest.mark.asyncio
@pytest.mark.parametrize("operations", [None, [], "review.accept", [1], [{}] * 2001])
async def test_a_malformed_or_oversized_batch_is_refused(operations) -> None:
    service, reads = await _authorized_service()
    answer = await service.project_operations_authorize(
        {"user_id": TARGET}, project_ref=PROJECT_REF, resource=RESOURCE, operations=operations)
    assert answer == {"ok": False, "error": "operation_batch_invalid", "status": 400}
    assert reads["resolve"] == 0


@pytest.mark.asyncio
async def test_a_person_control_read_asks_its_two_policy_questions_together_and_logs_its_stages(caplog) -> None:
    # Live 2026-10-09: the read's authorization and the viewer's edit question waited for each other.
    import asyncio
    import logging

    class SlowPort(_Port):
        def __init__(self):
            super().__init__()
            self.running, self.peak = 0, 0

        async def authorize_project_person_control(self, request):
            self.running += 1
            self.peak = max(self.peak, self.running)
            try:
                await asyncio.sleep(0.05)
                return await super().authorize_project_person_control(request)
            finally:
                self.running -= 1

    host = _Host()
    await _create(_lifecycle(host, _Port()))
    port = SlowPort()
    caplog.set_level(logging.INFO)
    view = await _lifecycle(host, port).get(
        actor_subject=TARGET, project_ref=PROJECT_REF, target_subject=TARGET, request_id="request-read")
    assert view["ok"] is True and view["viewer"]["can_edit"] is True
    assert port.peak == 2  # both questions were in flight at once
    assert sorted(request.operation for request in port.requests) == sorted(
        [PROJECT_PERSON_CONTROL_READ, PROJECT_PERSON_CONTROL_UPDATE])
    assert "person control read timing total_ms=" in caplog.text and "edit_authorize_ms=" in caplog.text


@pytest.mark.asyncio
async def test_a_refused_read_still_refuses_with_the_edit_question_asked_alongside() -> None:
    host = _Host()
    await _create(_lifecycle(host, _Port()))
    port = _Port(deny_actor="someone-else")
    refused = await _lifecycle(host, port).get(
        actor_subject="someone-else", project_ref=PROJECT_REF, target_subject=TARGET, request_id="request-read")
    assert refused["ok"] is False and "viewer" not in refused


@pytest.mark.asyncio
async def test_a_decided_read_refusal_returns_without_waiting_for_the_edit_question() -> None:
    # CodeApp return on #719: a refused read must not wait for the optional edit question, which is cancelled.
    import asyncio

    class SplitPort(_Port):
        def __init__(self):
            super().__init__(deny_actor="someone-else")
            self.edit_started = self.edit_cancelled = self.edit_answered = False

        async def authorize_project_person_control(self, request):
            if request.operation == PROJECT_PERSON_CONTROL_UPDATE:
                self.edit_started = True
                try:
                    await asyncio.Event().wait()  # never answers
                except asyncio.CancelledError:
                    self.edit_cancelled = True
                    raise
                self.edit_answered = True
            return await super().authorize_project_person_control(request)

    host = _Host()
    await _create(_lifecycle(host, _Port()))
    port = SplitPort()
    refused = await asyncio.wait_for(_lifecycle(host, port).get(
        actor_subject="someone-else", project_ref=PROJECT_REF, target_subject=TARGET, request_id="request-read"),
        timeout=2)
    assert refused["ok"] is False and "viewer" not in refused
    # Retired: cancelled while waiting, or never started at all; never left running and never answered.
    assert port.edit_answered is False and (port.edit_cancelled or not port.edit_started)


@pytest.mark.asyncio
async def test_a_missing_card_returns_its_not_found_without_waiting_for_the_edit_question() -> None:
    # CodeApp return on #719 (second): after READ allows, an unsuccessful view returns at once too.
    import asyncio

    class SilentEditPort(_Port):
        def __init__(self):
            super().__init__()
            self.edit_answered = False

        async def authorize_project_person_control(self, request):
            if request.operation == PROJECT_PERSON_CONTROL_UPDATE:
                await asyncio.Event().wait()  # never answers
                self.edit_answered = True
            return await super().authorize_project_person_control(request)

    host = _Host()  # no Card was ever created
    port = SilentEditPort()
    answer = await asyncio.wait_for(_lifecycle(host, port).get(
        actor_subject=TARGET, project_ref=PROJECT_REF, target_subject=TARGET, request_id="request-read"), timeout=2)
    assert answer["ok"] is False and "viewer" not in answer
    assert port.edit_answered is False


@pytest.mark.asyncio
@pytest.mark.parametrize("actor", [ADMIN, TARGET])
async def test_the_viewer_is_asked_for_only_after_the_host_allowed_the_request(actor):
    """The viewer's authority reads the whole catalog; a refused read never uses it."""
    host, asked = _Host(), []
    await _create(_lifecycle(host, _Port()))

    async def viewer():
        asked.append(len(port.requests))
        return ViewerAuthority(grants=("role:viewer",))

    port = _Port(deny_actor=TARGET)
    lifecycle = _lifecycle(host, port)
    answer = await lifecycle.get(viewer=viewer, actor_subject=actor, project_ref=PROJECT_REF, target_subject=TARGET,
                                 request_id="request-read")
    if actor == TARGET:
        assert (answer["ok"], answer["status"], asked) == (False, 403, [])
        return
    assert answer["ok"] is True and len(asked) == 1 and asked[0] >= 1
    _request, decision = await lifecycle._authorize(
        viewer=viewer, actor_subject=actor, project_ref=PROJECT_REF, target_subject=TARGET,
        operation=PROJECT_PERSON_CONTROL_READ, request_id="request-again")
    assert decision.delegable_grants == ("role:viewer", "work:admin", "work:review")
