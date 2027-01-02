# SPDX-License-Identifier: MIT
# Copyright (c) 2026 Elena Viter

from __future__ import annotations

import dataclasses
import time
from unittest.mock import AsyncMock

import pytest

from connection_hub.delegated_credentials.automation_access import (
    AutomationAccessService,
    card_authority_from_record,
    record_from_card,
)
from connection_hub.delegated_credentials.cache_io import (
    decode_cache_value,
    encode_cache_value,
)
from connection_hub.delegated_credentials.cards.cache import (
    CARD_CACHE_KIND_CARD,
    DelegatedCardRuntimeCache,
)
from connection_hub.delegated_credentials.cards.identity import CARD_KIND_AGENT
from connection_hub.delegated_credentials.cards.model import (
    CARD_AUTHORITY_SCHEMA,
    CARD_AUTHORITY_SCHEMA_V4,
    CARD_STATE_ACTIVE,
    CONTROL_COMPOSITION_AND,
    CONTROL_COMPOSITION_OR,
    CardAuthority,
    CardCredentialHandles,
    ControlCardBinding,
    NamedServiceSelection,
    authority_is_credentialless,
)
from connection_hub.delegated_credentials.cards.service import (
    CardConflict,
    replace_state,
)
from connection_hub.delegated_credentials.cards.store import subject_hash_for
from connection_hub.delegated_credentials.controls.snapshot import (
    CONTROL_SNAPSHOT_PROPERTY,
    CONTROL_SNAPSHOT_SCHEMA,
    CONTROL_SNAPSHOT_STATE_REVIEW_REQUIRED,
    control_snapshot_is_exact,
    control_snapshot_metadata,
    control_snapshot_refusal,
    control_snapshot_violations,
)
from connection_hub.delegated_credentials.controls.cache import (
    CONTROL_CACHE_KIND_CARD,
    CONTROL_CACHE_KIND_UPDATING,
    ControlCardRuntimeCache,
)
from connection_hub.delegated_credentials.controls.effective import (
    ControlCardMismatch,
    effective_card_authority,
)
from connection_hub.delegated_credentials.controls.model import (
    ProjectControlCardAuthority,
    new_credentialless_card,
)
from connection_hub.delegated_credentials.catalog.descriptors import (
    ResourceAcceptance,
)
from connection_hub.delegated_credentials.live_grant import (
    LiveGrantCardError,
    resolve_live_grant_card,
    resolve_live_grant_composition,
)
from connection_hub.delegated_credentials.cards.cache import DelegatedCardRuntimeCache as _CardCache
from connection_hub.delegated_credentials.cards.reconcile import CardProjectionEpochGate


@pytest.fixture(autouse=True)
def _projections_swept(monkeypatch):
    """This Redis run's Card projections are already swept against durable
    state, as after startup (cards/reconcile.py). The fake Redis has no run_id."""

    async def _ready(self):
        return True

    async def _read_in_current_run(self, access_id, *, call_of=""):
        return True, await self.read(access_id)

    async def _nobody_is_held(self, subject_hash):
        return False

    monkeypatch.setattr(CardProjectionEpochGate, "is_ready", _ready)
    monkeypatch.setattr(_CardCache, "grantor_is_held", _nobody_is_held)
    monkeypatch.setattr(
        _CardCache, "read_in_current_run", _read_in_current_run
    )


RESOURCE = "https://example.test/mcp/named-services"
OWNER = "platform-user-1"
CONTROL_ID = "project-control-abc123"
PROJECT_REF = "work:project:demo"


class _Redis:
    def __init__(self) -> None:
        self.values: dict[str, str] = {}

    async def get(self, key: str):
        return self.values.get(key)


class _Persistence:
    def __init__(
        self,
        authority: CardAuthority,
        *,
        initial: CardAuthority | None = None,
        others: tuple[CardAuthority, ...] = (),
    ) -> None:
        self.authority = authority
        self.initial = initial or authority
        # Durable Cards besides the one under test, such as regular Control Cards.
        self.others = {other.access_id: other for other in others}
        self.handles = CardCredentialHandles(access_id=authority.access_id)
        self.persist_calls = 0

    def _owned(self, subject_hash: str) -> bool:
        return subject_hash_for(self.authority.grantor_subject) == subject_hash

    async def load(self, access_id: str, *, subject_hash: str, for_call: bool = False):
        if access_id in self.others:
            other = self.others[access_id]
            if subject_hash_for(other.grantor_subject) != subject_hash:
                return None
            return other, CardCredentialHandles(access_id=access_id)
        if (
            access_id != self.authority.access_id
            or not self._owned(subject_hash)
            or self.authority.state != CARD_STATE_ACTIVE
            or (
                not authority_is_credentialless(self.authority)
                and self.authority.expires_at <= int(time.time())
            )
        ):
            return None
        return self.authority, self.handles

    async def load_current(self, access_id: str, *, subject_hash: str):
        if access_id in self.others:
            return await self.load(access_id, subject_hash=subject_hash)
        if access_id != self.authority.access_id or not self._owned(subject_hash):
            return None
        return self.authority, self.handles

    async def load_initial(self, access_id: str, *, subject_hash: str):
        if access_id != self.initial.access_id or not self._owned(subject_hash):
            return None
        return self.initial

    async def persist(
        self,
        authority: CardAuthority,
        handles: CardCredentialHandles,
        *,
        subject_hash: str,
        expected_revision: int,
    ) -> None:
        if not self._owned(subject_hash):
            raise AssertionError("wrong owner")
        if expected_revision != self.authority.card_revision:
            raise CardConflict(
                "card_revision_moved",
                current_revision=self.authority.card_revision,
            )
        self.authority = authority
        self.handles = handles
        self.persist_calls += 1


def _named_services() -> dict:
    return {
        "namespaces": {
            "slack": {
                "tools": {
                    "object_action": {
                        "operations": {
                            "object.action.post_message": {
                                "grants": ["slack:post"],
                            },
                            "object.action.upload_file": {
                                "grants": ["slack:files:write"],
                            },
                        }
                    }
                }
            }
        }
    }


def _card(*, binding: ControlCardBinding | None = None) -> CardAuthority:
    return CardAuthority(
        access_id="agent-card-1",
        client_id="kdcube-agent:workspace:main",
        grantor_subject=OWNER,
        delegate_subject=f"integration:agent:{OWNER}",
        source="agent",
        card_kind=CARD_KIND_AGENT,
        label="Workspace main",
        card_revision=3,
        catalog_version="catalog-v1",
        state=CARD_STATE_ACTIVE,
        resource_grants={RESOURCE: ("named_services:use",)},
        resource_operations={
            RESOURCE: (
                "object.action.post_message",
                "object.action.upload_file",
            )
        },
        named_service_operations=NamedServiceSelection.exact(
            {
                RESOURCE: {
                    "slack": (
                        "object.action.post_message",
                        "object.action.upload_file",
                    )
                }
            }
        ),
        named_services=_named_services(),
        account_scope={
            "slack": {
                "workspace-1": ("slack:post", "slack:files:write"),
            }
        },
        created_at=int(time.time()) - 60,
        expires_at=int(time.time()) + 3600,
        control_card=binding,
    )


def _control(*, operations: tuple[str, ...] = ("object.action.post_message",)):
    basis = ProjectControlCardAuthority.from_card(
        _card(),
        control_id=CONTROL_ID,
        issuer_ref=PROJECT_REF,
        issuer_label="Demo project",
        manage_url="/problem-board/projects/demo/control",
        now=int(time.time()),
    )
    payload = basis.to_dict()
    payload["revision"] = 2
    payload["resource_operations"] = {RESOURCE: list(operations)}
    payload["named_service_operations"] = {
        RESOURCE: {"slack": list(operations)}
    }
    payload["account_scope"] = {
        "slack": {"workspace-1": ["slack:post"]}
    }
    return ProjectControlCardAuthority.from_mapping(payload)


def _bound_card(control: ProjectControlCardAuthority) -> CardAuthority:
    return dataclasses.replace(
        _card(),
        control_card=ControlCardBinding(
            control_id=control.control_id,
            issuer_ref=control.issuer_ref,
            issuer_label=control.issuer_label,
            manage_url=control.manage_url,
            control_revision=control.revision,
        ),
    )


def _regular_bound_card(control: CardAuthority) -> CardAuthority:
    return dataclasses.replace(
        _card(),
        control_card=ControlCardBinding(
            control_id=control.access_id,
            issuer_ref=control.issuer_ref,
            issuer_kind=control.issuer_kind,
            issuer_label=control.issuer_label,
            manage_url=control.manage_url,
            control_revision=control.card_revision,
        ),
    )


def _put_card(redis: _Redis, card: CardAuthority) -> None:
    key = DelegatedCardRuntimeCache(
        redis,
        tenant="tenant",
        project="project",
    ).card_key(card.access_id)
    redis.values[key] = encode_cache_value(
        {
            "kind": CARD_CACHE_KIND_CARD,
            "card_revision": card.card_revision,
            "authority": card.to_dict(),
        }
    )


def _regular_control(
    *,
    operations: tuple[str, ...] = ("object.action.post_message",),
    composition_mode: str = CONTROL_COMPOSITION_AND,
    revision: int = 2,
) -> CardAuthority:
    control = new_credentialless_card(
        initial_selection=_card(),
        grantor_subject=OWNER,
        catalog_version="catalog-v1",
        control_id="control-regular",
        issuer_ref=PROJECT_REF,
        issuer_kind="application",
        issuer_label="Demo project",
        manage_url="/problem-board/projects/demo/control",
        composition_mode=composition_mode,
        now=int(time.time()),
    )
    claims = (
        ("slack:post",)
        if operations == ("object.action.post_message",)
        else ("slack:files:write",)
    )
    return dataclasses.replace(
        control,
        card_revision=revision,
        resource_grants={RESOURCE: ("named_services:use",)},
        resource_operations={RESOURCE: operations},
        named_service_operations=NamedServiceSelection.exact(
            {RESOURCE: {"slack": operations}}
        ),
        account_scope={"slack": {"workspace-1": claims}},
    )


def _put_control(redis: _Redis, control: ProjectControlCardAuthority) -> None:
    key = ControlCardRuntimeCache(
        redis,
        tenant="tenant",
        project="project",
    ).key(control.control_id)
    redis.values[key] = encode_cache_value(
        {
            "kind": CONTROL_CACHE_KIND_CARD,
            "revision": control.revision,
            "authority": control.to_dict(),
        }
    )


def test_v4_card_remains_readable_and_current_card_round_trips_one_control_binding() -> None:
    legacy = _card().to_dict()
    legacy["schema"] = CARD_AUTHORITY_SCHEMA_V4
    legacy.pop("control_card", None)

    assert CardAuthority.from_mapping(legacy).control_card is None

    control = _control()
    stored = _bound_card(control).to_dict()
    restored = CardAuthority.from_mapping(stored)
    assert stored["schema"] == CARD_AUTHORITY_SCHEMA
    assert restored.control_card is not None
    assert restored.control_card.control_id == CONTROL_ID


def test_regular_control_card_round_trips_as_credentialless_and_defaults_to_and() -> None:
    control = new_credentialless_card(
        initial_selection=_card(),
        grantor_subject=OWNER,
        catalog_version="catalog-v1",
        control_id="control-regular",
        issuer_ref=PROJECT_REF,
        issuer_kind="application",
        properties={"coordination": {"version_control": {"model": "shared-main"}}},
        now=int(time.time()),
    )

    restored = CardAuthority.from_mapping(control.to_dict())

    assert authority_is_credentialless(restored)
    assert restored.delegate_subject == ""
    assert restored.expires_at == 0
    assert restored.identity_scope == "grantor"
    assert restored.composition_mode == CONTROL_COMPOSITION_AND
    assert restored.properties == control.properties


def test_control_card_initial_selection_preserves_authority_properties() -> None:
    seed = dataclasses.replace(
        _card(),
        properties={
            "kdcube.application_operations": {
                "schema": "kdcube.application_operations.v1",
                "mode": "selected",
            },
            "source-only": True,
        },
    )
    control = new_credentialless_card(
        initial_selection=seed,
        grantor_subject=OWNER,
        catalog_version="catalog-v1",
        control_id="control-regular",
        issuer_ref=PROJECT_REF,
        issuer_kind="application",
        properties={"source-only": False, "coordination": {"project": "demo"}},
        now=int(time.time()),
    )

    assert {
        key: value
        for key, value in control.properties.items()
        if key != CONTROL_SNAPSHOT_PROPERTY
    } == {
        "kdcube.application_operations": {
            "schema": "kdcube.application_operations.v1",
            "mode": "selected",
        },
        "source-only": False,
        "coordination": {"project": "demo"},
    }
    assert control_snapshot_is_exact(control)
    assert control_snapshot_metadata(control.properties) == {
        "schema": "connection_hub.control_snapshot.v1",
        "mode": "exact",
        "state": "exact",
        "basis_catalog_version": "catalog-v1",
        "origin": "created",
        "source_card_revision": 3,
    }


@pytest.mark.asyncio
async def test_legacy_control_migrates_from_first_revision_not_current_catalog() -> None:
    initial = dataclasses.replace(
        _regular_control(operations=("project.plan.item",), revision=1),
        properties={},
        catalog_version="catalog-before-review",
    )
    widened = dataclasses.replace(
        initial,
        card_revision=9,
        catalog_version="catalog-with-review",
        resource_operations={
            RESOURCE: ("project.plan.item", "review.accept", "review.return")
        },
    )
    persistence = _Persistence(widened, initial=initial)
    service = AutomationAccessService(
        redis=_Redis(),
        tenant="tenant",
        project="project",
        config=None,
        grant_store=object(),
        card_persistence=persistence,
    )

    migrated = await service._ensure_control_snapshot(record_from_card(widened))

    assert migrated.card_revision == 10
    assert migrated.catalog_version == "catalog-before-review"
    assert migrated.resource_operations == {RESOURCE: ("project.plan.item",)}
    assert "review.accept" not in migrated.operations
    assert control_snapshot_is_exact(card_authority_from_record(migrated))
    assert control_snapshot_metadata(migrated.properties)["source_card_revision"] == 1
    assert persistence.persist_calls == 1


@pytest.mark.asyncio
async def test_historical_wildcard_is_materialized_only_from_historical_evidence() -> None:
    initial = dataclasses.replace(
        _regular_control(revision=1),
        properties={},
        catalog_version="catalog-before-upload",
        resource_grants={RESOURCE: ("*",)},
        resource_operations={RESOURCE: ("*",)},
        named_service_operations=NamedServiceSelection.all(),
        named_services={
            "namespaces": {
                "slack": {
                    "tools": {
                        "post": {
                            "operations": {
                                "object.action.post_message": {
                                    "grants": ["slack:post"]
                                }
                            }
                        }
                    }
                }
            }
        },
        resource_acceptance={
            RESOURCE: ResourceAcceptance(
                kind="catalog",
                revision="catalog-before-upload",
                digest="a" * 64,
                grants=("named_services:use",),
                operations={"object.action.post_message": "b" * 64},
            )
        },
    )
    widened = dataclasses.replace(
        initial,
        card_revision=6,
        catalog_version="catalog-with-upload",
        resource_operations={RESOURCE: ("*",)},
        named_services=_named_services(),
    )
    persistence = _Persistence(widened, initial=initial)
    service = AutomationAccessService(
        redis=_Redis(),
        tenant="tenant",
        project="project",
        config=None,
        grant_store=object(),
        card_persistence=persistence,
    )

    migrated = await service._ensure_control_snapshot(record_from_card(widened))

    assert migrated.resource_grants == {RESOURCE: ("named_services:use",)}
    assert migrated.resource_operations == {
        RESOURCE: ("object.action.post_message",)
    }
    assert migrated.named_service_operations.operations == {
        RESOURCE: {"slack": ("object.action.post_message",)}
    }
    assert "object.action.upload_file" not in str(migrated.to_public_dict())


@pytest.mark.asyncio
async def test_legacy_control_without_history_becomes_editable_deny_all() -> None:
    legacy = dataclasses.replace(
        _regular_control(revision=4),
        properties={},
        resource_grants={RESOURCE: ("*",)},
        resource_operations={RESOURCE: ("*",)},
        named_service_operations=NamedServiceSelection.all(),
        account_scope={"*": {"*": ("*",)}},
    )
    persistence = _Persistence(legacy)
    persistence.initial = dataclasses.replace(legacy, access_id="other-control")
    service = AutomationAccessService(
        redis=_Redis(),
        tenant="tenant",
        project="project",
        config=None,
        grant_store=object(),
        card_persistence=persistence,
    )

    migrated = await service._ensure_control_snapshot(record_from_card(legacy))

    assert migrated.resource_grants == {}
    assert migrated.resource_operations == {}
    assert migrated.named_service_operations.is_none
    assert migrated.account_scope == {}
    metadata = control_snapshot_metadata(migrated.properties)
    assert metadata["state"] == CONTROL_SNAPSHOT_STATE_REVIEW_REQUIRED
    assert metadata["review_required"] == ["historical_boundary_unavailable"]


def test_runtime_refuses_an_unmarked_or_wildcard_control_snapshot() -> None:
    exact = _regular_control()
    caller = dataclasses.replace(
        _card(),
        control_card=ControlCardBinding(
            control_id=exact.access_id,
            issuer_ref=exact.issuer_ref,
            issuer_kind=exact.issuer_kind,
            control_revision=exact.card_revision,
        ),
    )
    unmarked = dataclasses.replace(exact, properties={})
    with pytest.raises(ControlCardMismatch) as missing_marker:
        effective_card_authority(caller, unmarked)
    assert missing_marker.value.reason == "control_card_exact_snapshot_required"

    wildcard = dataclasses.replace(
        exact,
        resource_operations={RESOURCE: ("*",)},
    )
    with pytest.raises(ControlCardMismatch) as open_ended:
        effective_card_authority(caller, wildcard)
    assert open_ended.value.reason == "control_card_exact_snapshot_required"

    for incomplete_metadata in (
        {"schema": CONTROL_SNAPSHOT_SCHEMA, "mode": "exact", "state": "exact"},
        {
            "schema": CONTROL_SNAPSHOT_SCHEMA,
            "mode": "exact",
            "state": "unknown",
            "basis_catalog_version": "catalog-v1",
        },
    ):
        incomplete = dataclasses.replace(
            exact,
            properties={CONTROL_SNAPSHOT_PROPERTY: incomplete_metadata},
        )
        with pytest.raises(ControlCardMismatch) as invalid_metadata:
            effective_card_authority(caller, incomplete)
        assert invalid_metadata.value.reason == "control_card_exact_snapshot_required"


def test_exact_snapshot_violations_name_dimension_resource_and_value() -> None:
    authority = dataclasses.replace(
        _regular_control(),
        resource_grants={RESOURCE: ("*",)},
        resource_operations={RESOURCE: ("*",)},
        named_service_operations=NamedServiceSelection.exact(
            {RESOURCE: {"slack": ("*",)}}
        ),
        account_scope={"slack": {"*": ("*",)}},
    )

    violations = control_snapshot_violations(authority)

    assert {item["dimension"] for item in violations} == {
        "resource_grants",
        "resource_operations",
        "named_service_operations",
        "account_scope",
    }
    assert all(item["resource"] for item in violations)
    assert all(item["value"] for item in violations)
    assert {
        (item["dimension"], item["resource"], item["value"])
        for item in violations
    } >= {
        ("resource_grants", RESOURCE, "*"),
        ("resource_operations", RESOURCE, "*"),
        ("named_service_operations", RESOURCE, "*"),
        ("account_scope", "slack:*", "*"),
    }

    refusal = control_snapshot_refusal(authority)
    assert refusal is not None
    assert refusal["error"] == "control_card_exact_snapshot_required"
    assert refusal["status"] == 400
    assert refusal["mismatched"]["exact_snapshot"] == list(violations)
    assert f"dimension=resource_operations resource={RESOURCE} value=*" in (
        refusal["message"]
    )


def test_effective_authority_refuses_a_different_identity_scope() -> None:
    control = dataclasses.replace(
        _regular_control(composition_mode=CONTROL_COMPOSITION_OR),
        identity_scope="service-account",
    )
    caller = dataclasses.replace(
        _card(),
        identity_scope="grantor",
        control_card=ControlCardBinding(
            control_id=control.access_id,
            issuer_ref=control.issuer_ref,
            issuer_kind=control.issuer_kind,
            control_revision=control.card_revision,
        ),
    )

    with pytest.raises(ControlCardMismatch) as mismatch:
        effective_card_authority(caller, control)

    assert mismatch.value.reason == "control_card_identity_scope_mismatch"


def test_effective_authority_intersects_tools_and_account_claims_independently() -> None:
    control = _control()
    effective = effective_card_authority(_bound_card(control), control)

    assert effective.resource_operations == {
        RESOURCE: ("object.action.post_message",)
    }
    assert effective.named_service_operations.operations == {
        RESOURCE: {"slack": ("object.action.post_message",)}
    }
    assert effective.account_scope == {
        "slack": {"workspace-1": ("slack:post",)}
    }
    assert "object.action.upload_file" not in str(effective.named_services)


def test_effective_authority_keeps_an_explicitly_claimless_operation() -> None:
    operation = "object.schema"
    card = dataclasses.replace(
        _card(),
        resource_grants={RESOURCE: ()},
        resource_operations={RESOURCE: (operation,)},
        named_service_operations=NamedServiceSelection.exact(
            {RESOURCE: {"slack": (operation,)}}
        ),
        named_services={
            "namespaces": {
                "slack": {
                    "tools": {
                        "object_schema": {
                            "operations": {operation: {"grants": []}},
                        }
                    }
                }
            }
        },
        account_scope={},
    )
    control = ProjectControlCardAuthority.from_card(
        card,
        control_id=CONTROL_ID,
        issuer_ref=PROJECT_REF,
        now=int(time.time()),
    )
    bound = dataclasses.replace(
        card,
        control_card=ControlCardBinding(
            control_id=control.control_id,
            issuer_ref=control.issuer_ref,
            control_revision=control.revision,
        ),
    )

    effective = effective_card_authority(bound, control)

    assert effective.resource_grants == {RESOURCE: ()}
    assert effective.resource_operations == {RESOURCE: (operation,)}
    assert effective.named_service_operations.operations == {
        RESOURCE: {"slack": (operation,)}
    }


@pytest.mark.asyncio
async def test_effective_view_reports_both_card_and_control_catalog_evidence() -> None:
    redis = _Redis()
    control = _regular_control()
    card = _regular_bound_card(control)
    service = AutomationAccessService(
        redis=redis,
        tenant="tenant",
        project="project",
        config=None,
        grant_store=object(),
        card_persistence=_Persistence(card, others=(control,)),
    )

    view = await service._effective_control_view(record_from_card(card))

    assert view["state"] == "active"
    assert view["resolution"] == {
        "participant_card_revision": 3,
        "participant_catalog_version": "catalog-v1",
        "control_card_revision": 2,
        "control_catalog_version": "catalog-v1",
    }
    assert view["control_authority"]["resource_operations"] == {
        RESOURCE: ["object.action.post_message"]
    }
    assert "access_token" not in view["control_authority"]
    assert "refresh_token" not in view["control_authority"]


@pytest.mark.asyncio
async def test_live_resolution_does_not_use_a_legacy_control_projection() -> None:
    # 2026-09-21: legacy project Control Cards live only in Redis, with no
    # durable revision a Redis rollback could be checked against, so the live
    # path no longer uses them. A Card bound to one fails closed whether its
    # projection is missing, updating, or present.
    redis = _Redis()
    control = _control()
    card = _bound_card(control)
    _put_card(redis, card)

    async def _resolve():
        with pytest.raises(LiveGrantCardError) as exc:
            await resolve_live_grant_card(
                redis,
                tenant="tenant",
                project="project",
                access_id=card.access_id,
            )
        return exc.value.reason

    assert await _resolve() == "control_card_unresolvable"

    control_key = ControlCardRuntimeCache(
        redis,
        tenant="tenant",
        project="project",
    ).key(control.control_id)
    redis.values[control_key] = encode_cache_value(
        {
            "kind": CONTROL_CACHE_KIND_UPDATING,
            "revision": control.revision,
            "mutation_id": "mutation-1",
        }
    )
    assert await _resolve() == "control_card_unresolvable"

    _put_control(redis, control)
    assert await _resolve() == "control_card_unresolvable"


@pytest.mark.asyncio
async def test_live_resolution_fails_closed_when_regular_control_projection_is_missing() -> None:
    redis = _Redis()
    control = _regular_control()
    card = dataclasses.replace(
        _card(),
        control_card=ControlCardBinding(
            control_id=control.access_id,
            issuer_ref=control.issuer_ref,
            issuer_kind=control.issuer_kind,
            control_revision=control.card_revision,
        ),
    )
    _put_card(redis, card)

    with pytest.raises(LiveGrantCardError) as missing:
        await resolve_live_grant_card(
            redis,
            tenant="tenant",
            project="project",
            access_id=card.access_id,
        )

    assert missing.value.reason == "control_card_unresolvable"


@pytest.mark.asyncio
async def test_live_resolution_fails_closed_when_control_identity_scope_changes() -> None:
    redis = _Redis()
    control = dataclasses.replace(
        _regular_control(composition_mode=CONTROL_COMPOSITION_OR),
        identity_scope="service-account",
    )
    card = dataclasses.replace(
        _card(),
        identity_scope="grantor",
        control_card=ControlCardBinding(
            control_id=control.access_id,
            issuer_ref=control.issuer_ref,
            issuer_kind=control.issuer_kind,
            control_revision=control.card_revision,
        ),
    )
    _put_card(redis, card)
    _put_card(redis, control)

    with pytest.raises(LiveGrantCardError) as mismatch:
        await resolve_live_grant_card(
            redis,
            tenant="tenant",
            project="project",
            access_id=card.access_id,
        )

    assert mismatch.value.reason == "control_card_identity_scope_mismatch"


@pytest.mark.asyncio
async def test_only_one_project_control_can_attach_and_detach_restores_original_card() -> None:
    redis = _Redis()
    control = _regular_control()
    other = dataclasses.replace(
        _regular_control(),
        access_id="control-other",
        issuer_ref="work:project:other",
    )
    persistence = _Persistence(_card(), others=(control, other))
    service = AutomationAccessService(
        redis=redis,
        tenant="tenant",
        project="project",
        config=None,
        grant_store=object(),
        card_persistence=persistence,
    )
    service.notify_change = AsyncMock()

    attached = await service.attach_project_control(
        {"user_id": OWNER},
        access_id=persistence.authority.access_id,
        control_id=control.access_id,
    )
    assert attached["ok"] is True
    assert persistence.authority.control_card is not None
    assert persistence.authority.resource_operations == _card().resource_operations

    refused = await service.attach_project_control(
        {"user_id": OWNER},
        access_id=persistence.authority.access_id,
        control_id=other.access_id,
    )
    assert refused["error"] == "control_card_already_attached"

    detached = await service.detach_project_control(
        {"user_id": OWNER},
        access_id=persistence.authority.access_id,
        control_id=control.access_id,
    )
    assert detached["ok"] is True
    assert persistence.authority.control_card is None
    assert persistence.authority.resource_operations == _card().resource_operations


@pytest.mark.asyncio
async def test_unbound_card_passes_through_and_control_mode_changes_apply_next_call() -> None:
    redis = _Redis()
    caller = dataclasses.replace(
        _card(),
        resource_operations={RESOURCE: ("object.action.post_message",)},
        named_service_operations=NamedServiceSelection.exact(
            {RESOURCE: {"slack": ("object.action.post_message",)}}
        ),
        account_scope={"slack": {"workspace-1": ("slack:post",)}},
    )
    _put_card(redis, caller)

    unchanged = await resolve_live_grant_card(
        redis,
        tenant="tenant",
        project="project",
        access_id=caller.access_id,
    )
    assert unchanged == caller.checked()

    control_and = _regular_control(
        operations=("object.action.upload_file",),
        composition_mode=CONTROL_COMPOSITION_AND,
    )
    bound = dataclasses.replace(
        caller,
        control_card=ControlCardBinding(
            control_id=control_and.access_id,
            issuer_ref=control_and.issuer_ref,
            issuer_kind=control_and.issuer_kind,
            control_revision=control_and.card_revision,
        ),
    )
    _put_card(redis, bound)
    _put_card(redis, control_and)

    narrowed_composition = await resolve_live_grant_composition(
        redis,
        tenant="tenant",
        project="project",
        access_id=caller.access_id,
    )
    assert narrowed_composition is not None
    assert narrowed_composition.caller_card == bound.checked()
    assert narrowed_composition.control_card == control_and.checked()
    narrowed = narrowed_composition.effective_card
    assert narrowed is not None
    assert narrowed.resource_operations[RESOURCE] == ()

    control_or = dataclasses.replace(
        control_and,
        card_revision=control_and.card_revision + 1,
        composition_mode=CONTROL_COMPOSITION_OR,
    )
    _put_card(redis, control_or)
    expanded = await resolve_live_grant_card(
        redis,
        tenant="tenant",
        project="project",
        access_id=caller.access_id,
    )
    assert expanded is not None
    assert expanded.resource_operations[RESOURCE] == (
        "object.action.post_message",
        "object.action.upload_file",
    )
    assert expanded.account_scope["slack"]["workspace-1"] == (
        "slack:files:write",
        "slack:post",
    )

    control_and_again = dataclasses.replace(
        control_or,
        card_revision=control_or.card_revision + 1,
        composition_mode=CONTROL_COMPOSITION_AND,
    )
    _put_card(redis, control_and_again)
    narrowed_again = await resolve_live_grant_card(
        redis,
        tenant="tenant",
        project="project",
        access_id=caller.access_id,
    )
    assert narrowed_again is not None
    assert narrowed_again.resource_operations[RESOURCE] == ()
    assert "object.action.upload_file" not in str(narrowed_again.named_services)


@pytest.mark.asyncio
async def test_detach_never_resurrects_a_revoked_card() -> None:
    control = _control()
    revoked = replace_state(_bound_card(control), "revoked")
    persistence = _Persistence(revoked)
    service = AutomationAccessService(
        redis=_Redis(),
        tenant="tenant",
        project="project",
        config=None,
        grant_store=object(),
        card_persistence=persistence,
    )

    result = await service.detach_project_control(
        {"user_id": OWNER},
        access_id=revoked.access_id,
        control_id=control.control_id,
    )

    assert result["error"] == "delegated_access_not_active"
    assert persistence.persist_calls == 0
    assert persistence.authority.state == "revoked"


@pytest.mark.asyncio
async def test_failed_store_transition_can_restore_only_its_previous_projection() -> None:
    redis = AsyncMock()
    redis.eval.return_value = 1
    cache = ControlCardRuntimeCache(redis, tenant="tenant", project="project")
    previous = _control()

    restored = await cache.rollback_transition(
        previous,
        mutation_id="mutation-1",
    )

    assert restored is True
    arguments = redis.eval.await_args.args
    assert arguments[1:3] == (1, cache.key(previous.control_id))
    payload = decode_cache_value(arguments[3])
    assert payload == {
        "kind": CONTROL_CACHE_KIND_CARD,
        "revision": previous.revision,
        "authority": previous.to_dict(),
    }
    assert arguments[4] == "mutation-1"


# Re-review 2026-09-21: legacy project Control Cards live only in Redis, with no
# durable revision a Redis rollback could be checked against. None of the
# paths that turn a Control Card into authority may use one.


def _legacy_grant_state_service(card: CardAuthority, redis: _Redis):
    from types import SimpleNamespace

    from connection_hub.delegated_credentials.catalog.models import CatalogDocument
    from connection_hub.delegated_credentials.oauth.config import (
        oauth_delegated_config_from_connections,
    )

    document = CatalogDocument.build(
        {
            "delegated_credentials": {
                "oauth": {
                    "enabled": True,
                    "resources": [
                        {
                            "resource": RESOURCE,
                            "grants": ["named_services:use"],
                            "named_services": _named_services(),
                        }
                    ],
                }
            }
        }
    )

    async def _active():
        return document

    card = dataclasses.replace(card, catalog_version=document.version)
    service = AutomationAccessService(
        redis=redis,
        tenant="tenant",
        project="project",
        config=oauth_delegated_config_from_connections(document.connections),
        catalog_resolver=SimpleNamespace(resolve_active=_active),
        card_persistence=_Persistence(card),
    )

    async def _record(**_kwargs):
        return record_from_card(card)

    service._resident_card_for_resources = _record
    return service, card


@pytest.mark.asyncio
async def test_a_legacy_only_control_grants_nothing_to_a_named_service_call() -> None:
    redis = _Redis()
    control = _control()
    _put_control(redis, control)
    service, card = _legacy_grant_state_service(_bound_card(control), redis)

    state = await service.agent_namespace_grant_state(
        grantor_subject=OWNER,
        client_id=card.client_id,
        namespace="slack",
        operation="object.action.post_message",
    )

    assert state["granted"] is False
    assert state["card_error"] == "control_card_unresolvable"


@pytest.mark.asyncio
async def test_a_legacy_only_control_cannot_be_attached() -> None:
    redis = _Redis()
    control = _control()
    _put_control(redis, control)
    persistence = _Persistence(_card())
    service = AutomationAccessService(
        redis=redis,
        tenant="tenant",
        project="project",
        config=None,
        grant_store=object(),
        card_persistence=persistence,
    )
    service.notify_change = AsyncMock()

    refused = await service.attach_project_control(
        {"user_id": OWNER},
        access_id=persistence.authority.access_id,
        control_id=control.control_id,
    )

    assert refused["ok"] is False
    assert refused["error"] == "control_card_unavailable"
    assert refused["reason"] == "control_card_unresolvable"
    assert persistence.authority.control_card is None
    assert persistence.persist_calls == 0


@pytest.mark.asyncio
async def test_the_owner_view_of_a_legacy_bound_card_is_unresolved_not_active() -> None:
    redis = _Redis()
    control = _control()
    _put_control(redis, control)
    card = _bound_card(control)
    service = AutomationAccessService(
        redis=redis,
        tenant="tenant",
        project="project",
        config=None,
        grant_store=object(),
        card_persistence=_Persistence(card),
    )

    view = await service._effective_control_view(record_from_card(card))

    assert view["state"] == "unavailable"
    assert view["reason"] == "control_card_unresolvable"
    assert view["fail_closed"] is True
    assert "control_authority" not in view



@pytest.mark.asyncio
async def test_live_resolution_reads_a_missing_caller_projection_as_unavailable() -> None:
    # 2026-09-21: a migration removed every moved Card's projection; callers
    # without a durable store read the absence as "revoked" and refused every
    # refresh. Without a store the absence is unknown, so it is unavailable.
    redis = _Redis()

    with pytest.raises(LiveGrantCardError) as missing:
        await resolve_live_grant_card(
            redis,
            tenant="tenant",
            project="project",
            access_id=_card().access_id,
        )

    assert missing.value.reason == "card_projection_missing"


# -- a Control Card the project holds for the person ------------


def _project_held_pair() -> tuple[CardAuthority, CardAuthority]:
    """A person's Card bound to the Control Card their project holds, stored under the project."""

    from connection_hub.delegated_credentials.controls.project_person import (
        PROJECT_PERSON_CONTROL_ISSUER_KIND,
        PROJECT_PERSON_CONTROL_PROPERTY,
        PROJECT_PERSON_CONTROL_SCHEMA,
        ProjectPersonControlIdentity,
    )

    identity = ProjectPersonControlIdentity.build(project_ref=PROJECT_REF, target_subject=OWNER)
    base = _regular_control()
    control = dataclasses.replace(
        base,
        access_id=identity.control_id,
        grantor_subject=identity.project_subject,
        issuer_ref=PROJECT_REF,
        issuer_kind=PROJECT_PERSON_CONTROL_ISSUER_KIND,
        properties={
            **dict(base.properties or {}),
            PROJECT_PERSON_CONTROL_PROPERTY: {
                "schema": PROJECT_PERSON_CONTROL_SCHEMA,
                "project_ref": PROJECT_REF,
                "target_subject": OWNER,
                "project_subject": identity.project_subject,
            },
        },
    )
    return control, _regular_bound_card(control)


def test_a_project_held_control_is_named_by_the_binding_and_composes_by_intersection() -> None:
    from connection_hub.delegated_credentials.controls.project_person_composition import (
        compose_with_project_held_control,
        project_held_control,
    )

    control, card = _project_held_pair()
    held = project_held_control(card)
    assert held is not None and held.grantor_subject == control.grantor_subject != card.grantor_subject
    # Ordinary composition needs one grantor, which is why the bound Card failed closed.
    with pytest.raises(ControlCardMismatch):
        effective_card_authority(card, control)
    effective = compose_with_project_held_control(card, control)
    assert effective.resource_operations == {RESOURCE: ("object.action.post_message",)}
    # Any other binding keeps the ordinary path.
    assert project_held_control(_regular_bound_card(_regular_control())) is None


@pytest.mark.asyncio
async def test_the_my_card_view_resolves_its_project_held_control() -> None:
    """A person once read: 'Control Card unavailable ... Control card unresolvable'."""

    control, card = _project_held_pair()
    service = AutomationAccessService(
        redis=_Redis(),
        tenant="tenant",
        project="project",
        config=None,
        grant_store=object(),
        card_persistence=_Persistence(card, others=(control,)),
    )

    view = await service._effective_control_view(record_from_card(card))

    assert view["state"] == "active", view
    assert view["control_authority"]["resource_operations"] == {RESOURCE: ["object.action.post_message"]}


@pytest.mark.asyncio
async def test_live_resolution_composes_a_project_held_control() -> None:
    """The enforcement path: a Card bound to its project-held Control Card is
    narrowed by it, not refused for the grantor difference."""

    control, card = _project_held_pair()
    redis = _Redis()
    _put_card(redis, card)
    _put_card(redis, control)

    composition = await resolve_live_grant_composition(
        redis,
        tenant="tenant",
        project="project",
        access_id=card.access_id,
    )

    assert composition is not None and composition.control_card == control.checked()
    assert composition.effective_card.resource_operations == {RESOURCE: ("object.action.post_message",)}


# -- a live call (the path an agent's request takes) --------------------------


@pytest.mark.asyncio
async def test_w260_a_live_call_composes_with_the_holders_control_card_and_only_narrows() -> None:
    from connection_hub.delegated_credentials.live_grant import (
        LiveGrantCardError,
        resolve_live_grant_composition,
    )
    LIVE_RESOURCE, live_card = RESOURCE, _card

    redis = _Redis()
    caller = dataclasses.replace(
        live_card(), resource_operations={LIVE_RESOURCE: ("object.action.post_message",)},
    )
    control = dataclasses.replace(
        _regular_control(operations=("object.action.upload_file",), composition_mode=CONTROL_COMPOSITION_AND),
        grantor_subject="creator-of-the-project-card",
    )
    bound = dataclasses.replace(caller, control_card=ControlCardBinding(
        control_id=control.access_id, issuer_ref=control.issuer_ref, issuer_kind=control.issuer_kind,
        control_revision=control.card_revision, holder_subject="creator-of-the-project-card",
    ))
    _put_card(redis, bound)
    _put_card(redis, control)

    composition = await resolve_live_grant_composition(
        redis, tenant="tenant", project="project", access_id=caller.access_id,
    )
    assert composition is not None and composition.control_card == control.checked()
    # AND: the agent's post_message is not on the Control Card, so it is gone.
    assert composition.effective_card.resource_operations[LIVE_RESOURCE] == ()

    # The same binding without the recorded holder fails closed, as before.
    _put_card(redis, dataclasses.replace(bound, control_card=dataclasses.replace(bound.control_card, holder_subject="")))
    with pytest.raises(LiveGrantCardError):
        await resolve_live_grant_composition(redis, tenant="tenant", project="project", access_id=caller.access_id)



def _legacy_control_with_recorded_writes(*, refuse_unnamed: bool):
    """A legacy Control whose writes are recorded at the _persist_record seam.

    A credentialless Control carries no control_card (the model refuses a
    chain), so binding_of never selects a caller-writer policy for it today;
    ``refuse_unnamed`` stands in for a governed binding refusing an unnamed write.
    """
    from connection_hub.delegated_credentials.caller_writer_gate import CallerWriteRefused
    legacy = dataclasses.replace(
        _regular_control(revision=4), properties={}, resource_grants={RESOURCE: ("*",)},
        resource_operations={RESOURCE: ("*",)}, named_service_operations=NamedServiceSelection.all(),
        account_scope={"*": {"*": ("*",)}})
    persistence = _Persistence(legacy)
    persistence.initial = dataclasses.replace(legacy, access_id="other-control")  # no trusted history
    service = AutomationAccessService(redis=_Redis(), tenant="tenant", project="project", config=None,
                                      grant_store=object(), card_persistence=persistence)
    writes = []
    real_persist = service._persist_record

    async def persist(record, *, expected_revision, caller_write=None, **kwargs):
        writes.append(caller_write)
        if caller_write is None and refuse_unnamed:
            raise CallerWriteRefused("caller_writer_not_enlisted")
        return await real_persist(record, expected_revision=expected_revision, caller_write=caller_write, **kwargs)

    service._persist_record = persist
    return legacy, persistence, service, writes


@pytest.mark.asyncio
async def test_a_control_migration_with_an_actor_names_its_action_and_actor() -> None:
    from connection_hub.delegated_credentials.caller_writer_gate import CallerWrite
    legacy, persistence, service, writes = _legacy_control_with_recorded_writes(refuse_unnamed=True)
    migrated = await service._ensure_control_snapshot(record_from_card(legacy), actor_subject=OWNER)
    assert writes == [CallerWrite("control_snapshot", OWNER)]
    assert persistence.persist_calls == 1 and migrated.card_revision == legacy.card_revision + 1


@pytest.mark.asyncio
async def test_a_governed_control_read_without_an_actor_migrates_in_memory_only() -> None:
    # An actor-less read path never writes a governed Card; it reads the fail-closed snapshot.
    legacy, persistence, service, writes = _legacy_control_with_recorded_writes(refuse_unnamed=True)
    migrated = await service._ensure_control_snapshot(record_from_card(legacy))
    assert writes == [None] and persistence.persist_calls == 0 and persistence.authority == legacy
    assert migrated.card_revision == legacy.card_revision  # nothing new was committed
    assert migrated.resource_grants == {} and migrated.account_scope == {}
    assert control_snapshot_metadata(migrated.properties)["review_required"] == ["historical_boundary_unavailable"]


@pytest.mark.asyncio
async def test_an_ungoverned_control_read_without_an_actor_still_persists_its_migration() -> None:
    legacy, persistence, service, writes = _legacy_control_with_recorded_writes(refuse_unnamed=False)
    migrated = await service._ensure_control_snapshot(record_from_card(legacy))
    assert writes == [None] and persistence.persist_calls == 1
    assert migrated.card_revision == legacy.card_revision + 1


@pytest.mark.asyncio
async def test_a_refused_control_migration_with_an_actor_is_not_swallowed() -> None:
    from connection_hub.delegated_credentials.caller_writer_gate import CallerWriteRefused

    legacy, persistence, service, writes = _legacy_control_with_recorded_writes(refuse_unnamed=True)

    async def refuse(record, *, expected_revision, caller_write=None, **kwargs):
        raise CallerWriteRefused("pb_refused")

    service._persist_record = refuse
    with pytest.raises(CallerWriteRefused, match="pb_refused"):
        await service._ensure_control_snapshot(record_from_card(legacy), actor_subject=OWNER)
    assert persistence.persist_calls == 0 and persistence.authority == legacy


class _GuardedPersistence(_Persistence):
    async def persist_guarded(self, authority, handles, *, subject_hash, expected_revision, before_commit):
        await before_commit()
        await self.persist(authority, handles, subject_hash=subject_hash, expected_revision=expected_revision)


def _governed_person_control():
    # A person Control bound to its project Control is a governed Card.
    from connection_hub.delegated_credentials.cards.model import ControlCardBinding
    from test_caller_writer_gate import Policy, _registry
    legacy = dataclasses.replace(
        _regular_control(revision=4), properties={}, resource_grants={RESOURCE: ("*",)},
        resource_operations={RESOURCE: ("*",)}, named_service_operations=NamedServiceSelection.all(),
        account_scope={"*": {"*": ("*",)}},
        control_card=ControlCardBinding(control_id="control-project", issuer_ref=PROJECT_REF,
                                        issuer_kind="project", control_revision=2))
    persistence = _GuardedPersistence(legacy)
    persistence.initial = dataclasses.replace(legacy, access_id="other-control")  # no trusted history
    service = AutomationAccessService(redis=_Redis(), tenant="tenant", project="project", config=None,
                                      grant_store=object(), card_persistence=persistence)
    policy = Policy(ttl=10**8)
    service.bind_caller_writers(_registry(policy))
    return legacy, persistence, service, policy


@pytest.mark.asyncio
async def test_a_governed_person_control_read_without_an_actor_writes_nothing_through_the_real_gate() -> None:
    legacy, persistence, service, policy = _governed_person_control()
    migrated = await service._ensure_control_snapshot(record_from_card(legacy))
    assert persistence.persist_calls == 0 and persistence.authority == legacy and policy.calls == []
    assert migrated.card_revision == legacy.card_revision and migrated.resource_grants == {}


@pytest.mark.asyncio
async def test_a_governed_person_control_migration_with_an_actor_is_decided_by_its_binding() -> None:
    legacy, persistence, service, policy = _governed_person_control()
    migrated = await service._ensure_control_snapshot(record_from_card(legacy), actor_subject=OWNER)
    assert persistence.persist_calls == 1 and migrated.card_revision == legacy.card_revision + 1
    assert [(call[0], getattr(call[1], "action", None)) for call in policy.calls[:2]] == [
        ("decide", "control_snapshot"), ("revalidate", "control_snapshot")]
    policy.allow = False
    persistence.authority = legacy
    from connection_hub.delegated_credentials.caller_writer_gate import CallerWriteRefused
    with pytest.raises(CallerWriteRefused):
        await service._ensure_control_snapshot(record_from_card(legacy), actor_subject=OWNER)
    assert persistence.authority == legacy
