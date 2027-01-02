# SPDX-License-Identifier: MIT
# Copyright (c) 2026 Elena Viter

"""Multi-resource cards on one stable resident profile: create, merge, replace,
remove, identity-scope separation, legacy fold, policy survival, cross-owner
isolation, and per-resource acceptance through the service."""

from __future__ import annotations

import asyncio
import itertools
import time
from contextlib import asynccontextmanager
from dataclasses import replace
from datetime import datetime, timezone

import pytest

from connection_hub.delegated_credentials.automation_access import (
    RESIDENT_MIGRATION_CONFLICT,
    ACCESS_SOURCE_AGENT,
    ACCESS_SOURCE_OAUTH,
    AutomationAccessService,
    agent_grant_access_id,
)
from connection_hub.delegated_credentials.application_operation_policy import (
    APPLICATION_OPERATIONS_PROPERTY,
)
from connection_hub.delegated_credentials.cards.identity import (
    CARD_KIND_AGENT,
    CARD_KIND_CONNECTOR,
    ResidentCallerProfile,
    stable_connector_access_id,
    stable_resident_access_id,
)
from connection_hub.delegated_credentials.cards.model import (
    CARD_STATE_ACTIVE,
    CARD_STATE_REVOKED,
    CardAuthority,
    CardCredentialHandles,
    ControlCardBinding,
    NamedServiceSelection,
    authority_is_credentialless,
    authority_is_usable,
)
from connection_hub.delegated_credentials.cards.service import CardConflict, replace_state
from connection_hub.delegated_credentials.cards.store import subject_hash_for
from connection_hub.delegated_credentials.catalog.models import CatalogDocument
from connection_hub.delegated_credentials.controls.model import new_credentialless_card
from connection_hub.delegated_credentials.controls.project_person import (
    ProjectPersonControlIdentity,
    bind_project_person_control,
)
from connection_hub.delegated_credentials.oauth.config import (
    oauth_delegated_config_from_connections,
)
from connection_hub.invocation_policy import (
    POLICY_ALWAYS,
    POLICY_ONCE,
    SURFACE_OUTER,
    BundleStorageInvocationPolicyStore,
    InvocationAuthority,
    InvocationPolicyService,
    canonical_request_digest,
)

GRANTOR = "user-1"
OTHER = "user-2"
CLIENT = "kdcube-agent:workspace@1-0:lg-react"
MEMORIES = "https://host/api/mcp/memories*"
TASKS = "https://host/api/mcp/tasks*"
MAIL = "https://host/api/mcp/mail*"
NAMED_SERVICES = "https://host/api/mcp/named-services*"
NAMED_SERVICES_CONCRETE = "https://host/api/mcp/named-services/instance-1"
USER = {"user_id": GRANTOR, "roles": ["kdcube:role:registered"], "permissions": []}
OTHER_USER = {"user_id": OTHER, "roles": ["kdcube:role:registered"], "permissions": []}
SUPER_ADMIN_USER = {
    "user_id": GRANTOR,
    "roles": ["kdcube:role:super-admin"],
    "permissions": [],
}
APP_READ = "urn:kdcube:application-operation:example%401-0:read"
APP_ADMIN = "urn:kdcube:application-operation:example%401-0:admin"


def _connections(*, tasks_delete_description="Delete a task"):
    return {
        "delegated_credentials": {
            "oauth": {
                "enabled": True,
                "capabilities": [
                    {"grant": g, "label": g, "delegable_roles": ["kdcube:role:registered"]}
                    for g in ("memories:read", "memories:write", "tasks:use", "mail:read")
                ],
                "resources": [
                    {
                        "resource": MEMORIES,
                        "label": "Memories",
                        "grants": ["memories:read", "memories:write"],
                        "tools": {
                            "search": {"grants": ["memories:read"], "description": "Search memories"},
                            "write": {"grants": ["memories:write"], "description": "Write a memory"},
                        },
                    },
                    {
                        "resource": TASKS,
                        "label": "Tasks",
                        "grants": ["tasks:use"],
                        "tools": {
                            "search": {"grants": ["tasks:use"], "description": "Search tasks"},
                            "delete": {"grants": ["tasks:use"], "description": tasks_delete_description},
                        },
                    },
                    {
                        "resource": MAIL,
                        "label": "Mail",
                        "grants": ["mail:read"],
                        "identity_scope": "family",
                        "tools": {"read": {"grants": ["mail:read"], "description": "Read mail"}},
                    },
                ],
            }
        }
    }


def _connections_with_application_apis():
    connections = _connections()
    oauth = connections["delegated_credentials"]["oauth"]
    oauth["capabilities"].extend(
        [
            {
                "grant": role,
                "label": role,
                "delegable_roles": ["kdcube:role:super-admin"],
            }
            for role in (
                "kdcube:role:registered",
                "kdcube:role:super-admin",
            )
        ]
    )
    oauth["resources"].append(
        {
            "resource": "*",
            "label": "Application APIs",
            "grants": ["kdcube:role:super-admin"],
            "tools": {},
        }
    )
    return connections


def _connections_with_named_services():
    connections = _connections()
    oauth = connections["delegated_credentials"]["oauth"]
    oauth["capabilities"].extend(
        {
            "grant": grant,
            "label": grant,
            "delegable_roles": ["kdcube:role:registered"],
        }
        for grant in ("named_services:use", "slack:read")
    )
    oauth["resources"].append(
        {
            "resource": NAMED_SERVICES,
            "label": "Named services",
            "grants": ["named_services:use", "slack:read"],
            "tools": {
                "named_services_call": {
                    "grants": ["named_services:use"],
                    "description": "Call a named service",
                }
            },
            "named_services": {
                "namespaces": {
                    "slack": {
                        "tools": {
                            "objects": {
                                "grants": ["named_services:use"],
                                "operations": {
                                    "object.search": {
                                        "grants": [
                                            "named_services:use",
                                            "slack:read",
                                        ]
                                    }
                                },
                            }
                        }
                    }
                }
            },
        }
    )
    return connections


def _connections_with_authorization_profiles():
    connections = _connections()
    memories = connections["delegated_credentials"]["oauth"]["resources"][0]
    memories["authorization_profiles"] = {
        "worker": {
            "scope": "work:profile:worker",
            "label": "Worker",
            "operations": ["search"],
        },
        "coordinator": {
            "scope": "work:profile:coordinator",
            "label": "Coordinator",
            "operations": ["*"],
        },
    }
    return connections


class _Catalog:
    def __init__(self, connections):
        self.docs: dict[str, CatalogDocument] = {}
        self._stamp = itertools.count(1_780_000_000)
        self.publish(connections)

    def publish(self, connections) -> CatalogDocument:
        document = CatalogDocument.build(
            connections, created_at=datetime.fromtimestamp(next(self._stamp), tz=timezone.utc)
        )
        self.docs[document.version] = document
        self.active = document
        return document

    async def resolve_active(self):
        return self.active

    async def resolve_version(self, version):
        return self.docs.get(version)


class _Persistence:
    """In-memory card persistence with the durable port's semantics."""

    def __init__(self) -> None:
        self.cards: dict[str, tuple[CardAuthority, CardCredentialHandles]] = {}
        self.persist_calls = 0

    def _owned(self, authority: CardAuthority, subject_hash: str) -> bool:
        return subject_hash_for(authority.grantor_subject) == subject_hash

    async def load(self, access_id, *, subject_hash, for_call=False):
        entry = self.cards.get(access_id)
        if entry is None or not self._owned(entry[0], subject_hash):
            return None
        if not authority_is_usable(entry[0], int(time.time())):
            return None
        return entry

    async def current_revision(self, access_id, *, subject_hash):
        entry = self.cards.get(access_id)
        return entry[0].card_revision if entry is not None else 0

    async def persist(self, authority, handles, *, subject_hash, expected_revision):
        current = await self.current_revision(authority.access_id, subject_hash=subject_hash)
        if current != int(expected_revision):
            raise CardConflict("card_revision_moved", current_revision=current)
        self.persist_calls += 1
        self.cards[authority.access_id] = (authority, handles)

    async def forget(self, authority, *, subject_hash):
        self.cards[authority.access_id] = (
            replace_state(authority, CARD_STATE_REVOKED),
            CardCredentialHandles(access_id=authority.access_id),
        )

    async def list_active(self, *, subject_hash, now=None):
        moment = int(now if now is not None else time.time())
        return [
            authority
            for authority, _ in self.cards.values()
            if self._owned(authority, subject_hash) and authority_is_usable(authority, moment)
        ]

    async def load_current(self, access_id, *, subject_hash):
        entry = self.cards.get(access_id)
        if entry is None or not self._owned(entry[0], subject_hash):
            return None
        return entry

    async def list_current(self, *, subject_hash, credentialless=True):
        return [
            authority
            for authority, _ in self.cards.values()
            if self._owned(authority, subject_hash) and authority.state == CARD_STATE_ACTIVE
            and (credentialless or not authority_is_credentialless(authority))
        ]

    def seed(self, authority: CardAuthority, *, access_token: str = "") -> None:
        self.cards[authority.access_id] = (
            authority, CardCredentialHandles(access_id=authority.access_id, access_token=access_token)
        )


class _GrantStore:
    refresh_ttl = 86400

    def __init__(self) -> None:
        self.bindings: dict[str, dict] = {}
        self.revoked: list[str] = []

    async def bind_access_grant(self, token, operations, expires_in, **kwargs):
        self.bindings[token] = {"operations": list(operations), **kwargs}

    async def revoke_access_grant(self, token):
        self.revoked.append(token)
        self.bindings.pop(token, None)

    async def revoke_refresh_token(self, token):
        return True


class _Authority:
    def __init__(self) -> None:
        self.logged_out: list[str] = []

    async def logout(self, *, session_id):
        self.logged_out.append(session_id)
        return True


class _Locks:
    def __init__(self) -> None:
        self._locks: dict[str, asyncio.Lock] = {}

    @asynccontextmanager
    async def __call__(self, *, lock_path, **_kwargs):
        lock = self._locks.setdefault(str(lock_path), asyncio.Lock())
        async with lock:
            yield {}


class _Harness:
    def __init__(self, tmp_path, *, policies: bool = True, connections=None) -> None:
        self.connections = connections or _connections()
        self.catalog = _Catalog(self.connections)
        self.persistence = _Persistence()
        self.grant_store = _GrantStore()
        self.authority = _Authority()
        self.tokens = itertools.count(1)
        self.policies = (
            InvocationPolicyService(
                store=BundleStorageInvocationPolicyStore(tmp_path / "policies"),
                mutation_lock=_Locks(),
            )
            if policies
            else None
        )

        async def minter(grantor, grants, *, authority, client_id, operations, credential, ttl_seconds):
            number = next(self.tokens)
            return {"access_token": f"tok-{number}", "expires_in": ttl_seconds, "session_id": f"sess-{number}"}

        self.service = AutomationAccessService(
            redis=object(),
            tenant="tenant-a",
            project="project-a",
            config=oauth_delegated_config_from_connections(self.connections),
            grant_store=self.grant_store,
            authority=self.authority,
            catalog_resolver=self.catalog,
            card_persistence=self.persistence,
            minter=minter,
            invocation_policy_service=self.policies,
        )

    async def card(self, access_id: str, *, grantor: str = GRANTOR):
        loaded = await self.persistence.load(access_id, subject_hash=subject_hash_for(grantor))
        return loaded[0] if loaded is not None else None

    def legacy_authority(
        self,
        *,
        resource: str,
        grants: tuple[str, ...],
        operations: tuple[str, ...],
        created_at: int,
        expires_at: int,
        account_scope=None,
        identity_scope="grantor",
    ) -> CardAuthority:
        return CardAuthority(
            access_id=agent_grant_access_id(GRANTOR, CLIENT, [resource]),
            client_id=CLIENT,
            grantor_subject=GRANTOR,
            delegate_subject=f"integration:{CLIENT}:{GRANTOR}",
            source=ACCESS_SOURCE_AGENT,
            card_kind=CARD_KIND_AGENT,
            label="lg-react",
            card_revision=2,
            catalog_version=self.catalog.active.version,
            resource_grants={resource: grants},
            resource_operations={resource: operations},
            named_service_operations=NamedServiceSelection.none(),
            account_scope=account_scope or {},
            identity_scope=identity_scope,
            created_at=created_at,
            expires_at=expires_at,
        )


def _profile() -> ResidentCallerProfile:
    return ResidentCallerProfile.parse(GRANTOR, CLIENT)


@pytest.mark.asyncio
async def test_create_access_canonicalizes_concrete_url_named_service_operations(tmp_path):
    h = _Harness(tmp_path, connections=_connections_with_named_services())

    created = await h.service.create_access(
        USER,
        label="lg-react",
        resource_grants={
            NAMED_SERVICES_CONCRETE: ["named_services:use", "slack:read"]
        },
        named_service_operations={
            NAMED_SERVICES_CONCRETE: {"slack": ["object.search"]}
        },
        client_id=CLIENT,
    )

    assert created["ok"], created
    assert created["access"]["resource_grants"] == {
        NAMED_SERVICES: ["named_services:use", "slack:read"]
    }
    assert created["access"]["named_service_operations"] == {
        NAMED_SERVICES: {"slack": ["object.search"]}
    }
    state = await h.service.agent_namespace_grant_state(
        grantor_subject=GRANTOR,
        client_id=CLIENT,
        access_id=created["access"]["access_id"],
        namespace="slack",
        operation="object.search",
    )
    assert state["granted"] is True
    assert state["missing_claims"] == []


@pytest.mark.asyncio
async def test_one_stable_card_survives_adding_and_removing_resources(tmp_path):
    h = _Harness(tmp_path)
    first = await h.service.create_access(
        USER,
        label="lg-react",
        resource_grants={MEMORIES: ["memories:read"]},
        resource_operations={MEMORIES: ["search"]},
        client_id=CLIENT,
    )
    assert first["ok"], first
    access_id = first["access"]["access_id"]
    assert access_id == _profile().access_id
    assert access_id == stable_resident_access_id(GRANTOR, CLIENT)
    created_at = first["access"]["created_at"]

    # Incremental consent merges one exact resource/operation into the SAME card.
    second = await h.service.create_access(
        USER,
        label="",
        resource_grants={TASKS: ["tasks:use"]},
        resource_operations={TASKS: ["delete"]},
        client_id=CLIENT,
    )
    assert second["ok"], second
    assert second["access"]["access_id"] == access_id
    assert second["access"]["resource_grants"] == {MEMORIES: ["memories:read"], TASKS: ["tasks:use"]}
    assert second["access"]["resource_operations"] == {MEMORIES: ["search"], TASKS: ["delete"]}
    assert set(second["access"]["resource_acceptance"]) == {MEMORIES, TASKS}
    assert second["access"]["created_at"] == created_at
    assert len([a for a, _ in h.persistence.cards.values() if a.client_id == CLIENT]) == 1

    # The per-turn resolver finds the bearer for either resource on one card.
    for resource in (MEMORIES, TASKS):
        token = await h.service.agent_access_token(
            grantor_subject=GRANTOR, client_id=CLIENT, resources=[resource]
        )
        assert token is not None and token["access_token"] == second["access_token"]
    assert await h.service.agent_access_token(
        grantor_subject=GRANTOR, client_id=CLIENT, resources=[MAIL]
    ) is None

    # An ordinary edit replaces the card's contents: dropping memories keeps
    # tasks, its acceptance, the id, the credential, and creation provenance.
    removed = await h.service.update_access(
        USER,
        access_id=access_id,
        resource_grants={TASKS: ["tasks:use"]},
        resource_operations={TASKS: ["delete"]},
    )
    assert removed["ok"], removed
    card = await h.card(access_id)
    assert card.access_id == access_id
    assert dict(card.resource_grants) == {TASKS: ("tasks:use",)}
    assert dict(card.resource_operations) == {TASKS: ("delete",)}
    assert set(card.resource_acceptance) == {TASKS}
    assert card.created_at == created_at
    handles = h.persistence.cards[access_id][1]
    assert handles.access_token == second["access_token"]
    assert await h.service.agent_access_token(
        grantor_subject=GRANTOR, client_id=CLIENT, resources=[MEMORIES]
    ) is None

    # Re-adding the resource lands on the same card again.
    third = await h.service.create_access(
        USER,
        label="",
        resource_grants={MEMORIES: ["memories:read"]},
        resource_operations={MEMORIES: ["search"]},
        client_id=CLIENT,
    )
    assert third["ok"] and third["access"]["access_id"] == access_id
    assert set(third["access"]["resource_grants"]) == {MEMORIES, TASKS}


@pytest.mark.asyncio
async def test_incremental_agent_grants_preserve_and_merge_card_properties(tmp_path):
    h = _Harness(tmp_path)
    first = await h.service.create_access(
        USER,
        label="lg-react",
        resource_grants={MEMORIES: ["memories:read"]},
        resource_operations={MEMORIES: ["search"]},
        client_id=CLIENT,
        properties={"coordination": {"model": "shared-main"}},
    )
    assert first["ok"], first

    second = await h.service.create_access(
        USER,
        label="",
        resource_grants={TASKS: ["tasks:use"]},
        resource_operations={TASKS: ["delete"]},
        client_id=CLIENT,
        properties={
            "kdcube.application_operations": {
                "schema": "kdcube.application_operations.v1",
                "mode": "selected",
            }
        },
    )
    assert second["ok"], second
    assert second["access"]["properties"] == {
        "coordination": {"model": "shared-main"},
        "kdcube.application_operations": {
            "schema": "kdcube.application_operations.v1",
            "mode": "selected",
        },
    }

    third = await h.service.create_access(
        USER,
        label="",
        resource_grants={MEMORIES: ["memories:read"]},
        resource_operations={MEMORIES: ["search"]},
        client_id=CLIENT,
    )
    assert third["ok"], third
    assert third["access"]["properties"] == second["access"]["properties"]


@pytest.mark.asyncio
async def test_incremental_agent_grant_preserves_attached_project_control(tmp_path):
    h = _Harness(tmp_path)
    created = await h.service.create_access(
        USER,
        label="lg-react",
        resource_grants={MEMORIES: ["memories:read"]},
        resource_operations={MEMORIES: ["search"]},
        client_id=CLIENT,
    )
    access_id = created["access"]["access_id"]
    authority, handles = h.persistence.cards[access_id]
    binding = ControlCardBinding(
        control_id="project-control-one",
        issuer_ref="work:project:one",
        issuer_label="Project One",
        manage_url="/sites/problem-board/?project_ref=work%3Aproject%3Aone",
        control_revision=4,
    )
    h.persistence.cards[access_id] = (
        replace(authority, control_card=binding),
        handles,
    )

    extended = await h.service.create_access(
        USER,
        label="",
        resource_grants={TASKS: ["tasks:use"]},
        resource_operations={TASKS: ["search"]},
        client_id=CLIENT,
    )

    assert extended["ok"], extended
    assert (await h.card(access_id)).control_card == binding


@pytest.mark.asyncio
async def test_removing_the_final_resource_is_refused_and_revocation_is_the_way_out(tmp_path):
    h = _Harness(tmp_path)
    created = await h.service.create_access(
        USER, label="lg-react", resource_grants={TASKS: ["tasks:use"]},
        resource_operations={TASKS: ["search"]}, client_id=CLIENT,
    )
    access_id = created["access"]["access_id"]
    refused = await h.service.update_access(USER, access_id=access_id, resource_grants={})
    assert refused == {"ok": False, "error": "delegated_access_requires_resource_grants"}
    assert (await h.card(access_id)).card_revision == created["access"]["card_revision"]
    revoked = await h.service.revoke_access(USER, access_id=access_id)
    assert revoked["ok"] and revoked["removed"]
    assert await h.card(access_id) is None
    assert created["access_token"] in h.grant_store.revoked


@pytest.mark.asyncio
async def test_incompatible_identity_scope_never_creates_a_second_resident_card(tmp_path):
    h = _Harness(tmp_path)
    mixed = await h.service.create_access(
        USER, label="lg-react",
        resource_grants={MEMORIES: ["memories:read"], MAIL: ["mail:read"]},
        client_id=CLIENT,
    )
    assert mixed["error"] == "delegated_access_resources_have_conflicting_identity_scopes"
    assert h.persistence.persist_calls == 0

    memories = await h.service.create_access(
        USER, label="lg-react", resource_grants={MEMORIES: ["memories:read"]},
        resource_operations={MEMORIES: ["search"]}, client_id=CLIENT,
    )
    mail = await h.service.create_access(
        USER, label="lg-react", resource_grants={MAIL: ["mail:read"]},
        resource_operations={MAIL: ["read"]}, client_id=CLIENT,
    )
    assert memories["ok"]
    assert mail["ok"] is False
    assert mail["error"] == "delegated_access_resources_have_conflicting_identity_scopes"
    card = await h.card(memories["access"]["access_id"])
    assert card.resource_grants == {MEMORIES: ("memories:read",)}

    edited = await h.service.update_access(
        USER,
        access_id=memories["access"]["access_id"],
        resource_grants={MEMORIES: ["memories:read"], MAIL: ["mail:read"]},
        resource_operations={MEMORIES: ["search"], MAIL: ["read"]},
    )
    assert edited["ok"] is False
    assert edited["error"] == "delegated_access_resources_have_conflicting_identity_scopes"
    assert "existing card is unchanged" in edited["message"]
    assert len([a for a, _ in h.persistence.cards.values() if a.client_id == CLIENT]) == 1
    card = await h.card(memories["access"]["access_id"])
    assert card.resource_grants == {MEMORIES: ("memories:read",)}
    assert await h.service.agent_access_token(
        grantor_subject=GRANTOR, client_id=CLIENT, resources=[MAIL]
    ) is None


@pytest.mark.asyncio
async def test_equal_operation_names_on_two_resources_stay_qualified(tmp_path):
    h = _Harness(tmp_path)
    created = await h.service.create_access(
        USER, label="lg-react",
        resource_grants={MEMORIES: ["memories:read"], TASKS: ["tasks:use"]},
        resource_operations={MEMORIES: ["search"], TASKS: ["search"]},
        client_id=CLIENT,
    )
    access_id = created["access"]["access_id"]
    await h.policies.set_policy(
        owner_subject=GRANTOR,
        authority=InvocationAuthority(access_id=access_id, resource=TASKS, surface=SURFACE_OUTER, operation="search"),
        mode=POLICY_ONCE,
    )
    described = await h.service.describe_card(USER, access_id=access_id)
    assert described["ok"], described
    by_resource = {entry["resource"]: entry for entry in described["card"]["resources"]}
    assert by_resource[TASKS]["operations"][0]["policy"]["mode"] == "once"
    assert "policy" not in by_resource[MEMORIES]["operations"][0]
    # Narrowing memories' search leaves tasks' search and its policy alone.
    narrowed = await h.service.update_access(
        USER, access_id=access_id,
        resource_grants={MEMORIES: ["memories:read"], TASKS: ["tasks:use"]},
        resource_operations={MEMORIES: [], TASKS: ["search"]},
    )
    assert narrowed["ok"] and narrowed["access"]["resource_operations"] == {MEMORIES: [], TASKS: ["search"]}
    view = await h.service.resident_profile_card(grantor_subject=GRANTOR, client_id=CLIENT)
    assert view.resource(TASKS).operations[0].policy["mode"] == "once"


@pytest.mark.asyncio
async def test_exact_access_id_card_reader_is_owner_scoped_and_typed(tmp_path):
    h = _Harness(tmp_path)
    created = await h.service.create_access(
        USER,
        label="lg-react",
        resource_grants={MEMORIES: ["memories:read"]},
        resource_operations={MEMORIES: ["search"]},
        client_id=CLIENT,
    )
    access_id = created["access"]["access_id"]

    card = await h.service.card_for_access_id(
        grantor_subject=GRANTOR,
        access_id=access_id,
    )

    assert card is not None
    assert card.access_id == access_id
    assert card.resource(MEMORIES).operations[0].name == "search"
    assert await h.service.card_for_access_id(
        grantor_subject=OTHER,
        access_id=access_id,
    ) is None


@pytest.mark.asyncio
async def test_a_service_without_policies_reads_the_card_and_no_policy_file(tmp_path, monkeypatch):
    from connection_hub.invocation_policy import store as policy_store

    h = _Harness(tmp_path)
    created = await h.service.create_access(
        USER,
        label="lg-react",
        resource_grants={TASKS: ["tasks:use"]},
        resource_operations={TASKS: ["search"]},
        client_id=CLIENT,
    )
    access_id = created["access"]["access_id"]
    await h.policies.set_policy(
        owner_subject=GRANTOR,
        authority=InvocationAuthority(access_id=access_id, resource=TASKS, surface=SURFACE_OUTER, operation="search"),
        mode=POLICY_ONCE,
    )
    opened = []
    read = policy_store.read_json_or_none

    async def counted(path):
        opened.append(path)
        return await read(path)

    monkeypatch.setattr(policy_store, "read_json_or_none", counted)

    await h.service.card_for_access_id(grantor_subject=GRANTOR, access_id=access_id)
    assert len(opened) == 1
    opened.clear()

    h.service._invocation_policies = None  # as a host builds it without a policy service
    card = await h.service.card_for_access_id(grantor_subject=GRANTOR, access_id=access_id)
    assert card is not None and (card.access_id, card.client_id) == (access_id, CLIENT)
    assert opened == []
    assert (await h.service.revoke_access(USER, access_id=access_id))["ok"]
    assert await h.service.card_for_access_id(grantor_subject=GRANTOR, access_id=access_id) is None


@pytest.mark.asyncio
async def test_resident_profile_exact_token_lookup_returns_card_observation(tmp_path):
    h = _Harness(tmp_path)
    created = await h.service.create_access(
        USER,
        label="lg-react",
        resource_grants={MEMORIES: ["memories:read"], TASKS: ["tasks:use"]},
        resource_operations={MEMORIES: ["search"], TASKS: ["delete"]},
        client_id=CLIENT,
    )
    access_id = created["access"]["access_id"]

    exact = await h.service.resident_agent_access_token_for_access_id(
        grantor_subject=GRANTOR,
        client_id=CLIENT,
        access_id=access_id,
    )

    assert exact["access_token"] == created["access_token"]
    assert exact["access_id"] == access_id
    assert exact["card_revision"] == created["access"]["card_revision"]
    assert exact["card"]["access_id"] == access_id
    assert {row["resource"] for row in exact["card"]["resources"]} == {
        MEMORIES,
        TASKS,
    }
    assert await h.service.resident_agent_access_token_for_access_id(
        grantor_subject=OTHER,
        client_id=CLIENT,
        access_id=access_id,
    ) is None
    assert await h.service.resident_agent_access_token_for_access_id(
        grantor_subject=GRANTOR,
        client_id="kdcube-agent:workspace@1-0:other",
        access_id=access_id,
    ) is None
    assert "access_token" not in str(exact["card"])


@pytest.mark.asyncio
async def test_legacy_resident_cards_fold_once_without_widening(tmp_path):
    h = _Harness(tmp_path)
    now = int(time.time())
    legacy_a = h.legacy_authority(
        resource=MEMORIES, grants=("memories:read",), operations=("search",),
        created_at=now - 5000, expires_at=now + 40_000,
    )
    legacy_b = h.legacy_authority(
        resource=TASKS, grants=("tasks:use",), operations=("search", "delete"),
        created_at=now - 3000, expires_at=now + 20_000,
    )
    h.persistence.seed(legacy_a, access_token="old-a")
    h.persistence.seed(legacy_b, access_token="old-b")
    a_search = InvocationAuthority(access_id=legacy_a.access_id, resource=MEMORIES, surface=SURFACE_OUTER, operation="search")
    b_delete = InvocationAuthority(access_id=legacy_b.access_id, resource=TASKS, surface=SURFACE_OUTER, operation="delete")
    await h.policies.set_policy(owner_subject=GRANTOR, authority=a_search, mode=POLICY_ALWAYS)
    await h.policies.set_policy(owner_subject=GRANTOR, authority=b_delete, mode=POLICY_ONCE)
    consumed = await h.policies.begin(
        owner_subject=GRANTOR, authority=b_delete, invocation_id="inv-1",
        request_digest=canonical_request_digest({"id": "t-1"}), card_revision=2,
    )
    assert consumed.dispatch is True and consumed.policy.remaining == 0

    # Before the fold, reads still reach the legacy records.
    legacy_token = await h.service.agent_access_token(
        grantor_subject=GRANTOR, client_id=CLIENT, resources=[TASKS]
    )
    assert legacy_token["access_token"] == "old-b"

    result = await h.service.migrate_resident_profile(USER, client_id=CLIENT)
    assert result["ok"], result
    stable_id = _profile().access_id
    assert result["access_id"] == stable_id
    assert sorted(result["folded"]) == sorted([legacy_a.access_id, legacy_b.access_id])
    assert result["dropped_consumed_once"] == [{"resource": TASKS, "operation": "delete"}]
    assert result["expires_at"] == now + 20_000

    card = await h.card(stable_id)
    assert dict(card.resource_grants) == {MEMORIES: ("memories:read",), TASKS: ("tasks:use",)}
    # The spent one-use permit did not come back: `delete` is not on the card.
    assert dict(card.resource_operations) == {MEMORIES: ("search",), TASKS: ("search",)}
    assert card.expires_at == now + 20_000
    assert card.created_at == now - 5000
    lineage = card.provenance["migrated_from"]
    assert {item["access_id"] for item in lineage} == {legacy_a.access_id, legacy_b.access_id}
    assert card.provenance["dropped_consumed_once"] == [{"resource": TASKS, "operation": "delete"}]
    assert set(card.resource_acceptance) == {MEMORIES, TASKS}
    # Policies moved with their operation: `always` re-declared on the stable card.
    moved = await h.policies.get(
        owner_subject=GRANTOR,
        authority=InvocationAuthority(access_id=stable_id, resource=MEMORIES, surface=SURFACE_OUTER, operation="search"),
    )
    assert moved is not None and moved.mode == POLICY_ALWAYS
    assert await h.policies.get(
        owner_subject=GRANTOR,
        authority=InvocationAuthority(access_id=stable_id, resource=TASKS, surface=SURFACE_OUTER, operation="delete"),
    ) is None
    # Legacy cards are revoked and their bearers invalidated; the stable card
    # holds a fresh bearer that the per-turn resolver now returns.
    assert await h.card(legacy_a.access_id) is None and await h.card(legacy_b.access_id) is None
    assert {"old-a", "old-b"} <= set(h.grant_store.revoked)
    fresh = await h.service.agent_access_token(grantor_subject=GRANTOR, client_id=CLIENT, resources=[TASKS])
    assert fresh["access_token"] == h.persistence.cards[stable_id][1].access_token
    assert fresh["access_token"] not in {"old-a", "old-b"}
    assert h.grant_store.bindings[fresh["access_token"]]["registry_access_id"] == stable_id

    # Replay is a no-op, and the next consent merges into the stable card.
    again = await h.service.migrate_resident_profile(USER, client_id=CLIENT)
    assert again == {"ok": True, "access_id": stable_id, "folded": [], "noop": True}
    consent = await h.service.create_access(
        USER, label="", resource_grants={TASKS: ["tasks:use"]},
        resource_operations={TASKS: ["delete"]}, client_id=CLIENT,
    )
    assert consent["ok"] and consent["access"]["access_id"] == stable_id
    assert consent["access"]["resource_operations"][TASKS] == ["delete", "search"]


@pytest.mark.asyncio
async def test_fold_refuses_disagreeing_account_bindings_and_changes_nothing(tmp_path):
    h = _Harness(tmp_path)
    now = int(time.time())
    legacy_a = h.legacy_authority(
        resource=MEMORIES, grants=("memories:read",), operations=("search",),
        created_at=now - 100, expires_at=now + 1000,
        account_scope={"slack": {"ws-1": ("slack:post",)}},
    )
    legacy_b = h.legacy_authority(
        resource=TASKS, grants=("tasks:use",), operations=("search",),
        created_at=now - 50, expires_at=now + 1000,
        account_scope={"slack": {"ws-2": ("slack:post",)}},
    )
    h.persistence.seed(legacy_a, access_token="old-a")
    h.persistence.seed(legacy_b, access_token="old-b")
    result = await h.service.migrate_resident_profile(USER, client_id=CLIENT)
    assert result["ok"] is False
    assert result["error"] == RESIDENT_MIGRATION_CONFLICT
    assert result["reason"] == "account_scope_conflict"
    assert {item["access_id"] for item in result["candidates"]} == {legacy_a.access_id, legacy_b.access_id}
    assert await h.card(_profile().access_id) is None
    assert await h.card(legacy_a.access_id) is not None and await h.card(legacy_b.access_id) is not None
    assert h.grant_store.revoked == [] and h.persistence.persist_calls == 0
    # A consent grant for this profile reports the same conflict instead of
    # writing a stable card beside the disagreeing legacy ones.
    blocked = await h.service.create_access(
        USER, label="", resource_grants={MEMORIES: ["memories:read"]}, client_id=CLIENT,
    )
    assert blocked["error"] == "card_identity_collision"
    assert blocked["access_ids"] == sorted(
        [legacy_a.access_id, legacy_b.access_id]
    )
    assert h.persistence.persist_calls == 0


@pytest.mark.asyncio
async def test_fold_refuses_identity_scope_disagreement_instead_of_creating_two_cards(tmp_path):
    h = _Harness(tmp_path)
    now = int(time.time())
    grantor_card = h.legacy_authority(
        resource=MEMORIES,
        grants=("memories:read",),
        operations=("search",),
        created_at=now - 100,
        expires_at=now + 1000,
    )
    family_card = h.legacy_authority(
        resource=MAIL,
        grants=("mail:read",),
        operations=("read",),
        created_at=now - 50,
        expires_at=now + 1000,
        identity_scope="grantor_identity_family",
    )
    h.persistence.seed(grantor_card, access_token="old-a")
    h.persistence.seed(family_card, access_token="old-b")

    result = await h.service.migrate_resident_profile(USER, client_id=CLIENT)

    assert result["ok"] is False
    assert result["error"] == RESIDENT_MIGRATION_CONFLICT
    assert result["reason"] == "identity_scope_conflict"
    assert result["evidence"] == {
        "identity_scopes": ["grantor", "grantor_identity_family"]
    }
    assert await h.card(_profile().access_id) is None
    assert await h.card(grantor_card.access_id) is not None
    assert await h.card(family_card.access_id) is not None


@pytest.mark.asyncio
async def test_fold_refuses_when_policies_cannot_be_seen(tmp_path):
    h = _Harness(tmp_path, policies=False)
    now = int(time.time())
    h.persistence.seed(
        h.legacy_authority(
            resource=MEMORIES, grants=("memories:read",), operations=("search",),
            created_at=now - 100, expires_at=now + 1000,
        ),
        access_token="old-a",
    )
    result = await h.service.migrate_resident_profile(USER, client_id=CLIENT)
    assert result["ok"] is False and result["reason"] == "invocation_policies_unverifiable"
    assert h.persistence.persist_calls == 0


@pytest.mark.asyncio
async def test_cross_owner_cards_are_invisible_and_immutable(tmp_path):
    h = _Harness(tmp_path)
    created = await h.service.create_access(
        USER, label="lg-react", resource_grants={TASKS: ["tasks:use"]},
        resource_operations={TASKS: ["search"]}, client_id=CLIENT,
    )
    access_id = created["access"]["access_id"]
    listed = await h.service.list_access(OTHER_USER)
    assert listed["ok"] and listed["items"] == []
    assert (await h.service.update_access(
        OTHER_USER, access_id=access_id, resource_grants={TASKS: ["tasks:use"]}
    ))["error"] == "delegated_access_not_found"
    assert (await h.service.describe_card(OTHER_USER, access_id=access_id))["error"] == "delegated_access_not_found"
    assert (await h.service.revoke_access(OTHER_USER, access_id=access_id)) == {"ok": True, "removed": False}
    assert await h.service.resident_profile_card(grantor_subject=OTHER, client_id=CLIENT) is None
    assert await h.card(access_id) is not None
    # The other grantor's own profile is a different card entirely.
    assert stable_resident_access_id(OTHER, CLIENT) != access_id


@pytest.mark.asyncio
async def test_target_cannot_update_project_held_card_through_generic_endpoint(
    tmp_path,
):
    h = _Harness(tmp_path)
    identity = ProjectPersonControlIdentity.build(
        project_ref="work:project:quickstart",
        target_subject=OTHER,
    )
    authority = bind_project_person_control(
        new_credentialless_card(
            control_id=identity.control_id,
            grantor_subject=identity.project_subject,
            catalog_version=h.catalog.active.version,
            issuer_ref=identity.project_ref,
            issuer_kind="project",
            issuer_label="Quickstart member",
            now=int(time.time()),
        ),
        identity=identity,
    )
    h.persistence.seed(authority)
    writes_before = h.persistence.persist_calls

    result = await h.service.update_access(
        OTHER_USER,
        access_id=identity.control_id,
        resource_grants={TASKS: ["tasks:use"]},
    )

    assert result["error"] == "delegated_access_not_found"
    assert h.persistence.persist_calls == writes_before
    stored = h.persistence.cards[identity.control_id][0]
    assert stored == authority


@pytest.mark.asyncio
async def test_save_keeps_a_changed_selected_descriptor_for_review_until_accepted(tmp_path):
    h = _Harness(tmp_path)
    created = await h.service.create_access(
        USER, label="lg-react", resource_grants={TASKS: ["tasks:use"]},
        resource_operations={TASKS: ["search", "delete"]}, client_id=CLIENT,
    )
    access_id = created["access"]["access_id"]
    accepted_before = (await h.card(access_id)).resource_acceptance[TASKS]

    h.catalog.publish(_connections(tasks_delete_description="Delete permanently"))
    listed = await h.service.list_access(USER)
    item = listed["items"][0]
    drift = item["catalog_drift"]
    assert drift["status"] == "changed"
    assert drift["resources"][TASKS]["changed_operations"] == ["delete"]
    # A catalog row: the change stays in effect and waits for review (the call
    # never checks the accepted digest).
    assert drift["changed"]["outer_operations"][0]["effect"] == "in_effect_review"
    assert drift["resources"][TASKS]["changed_effect"] == "in_effect_review"

    # A rename does not accept the change.
    renamed = await h.service.update_access(
        USER, access_id=access_id, resource_grants={TASKS: ["tasks:use"]},
        resource_operations={TASKS: ["search", "delete"]}, label="planner",
    )
    assert renamed["ok"]
    after_rename = (await h.card(access_id)).resource_acceptance[TASKS]
    assert after_rename.operations["delete"] == accepted_before.operations["delete"]
    assert renamed["access"]["catalog_drift"]["resources"][TASKS]["changed_operations"] == ["delete"]

    # Accepting exactly that operation makes the resource current.
    accepted = await h.service.update_access(
        USER, access_id=access_id, resource_grants={TASKS: ["tasks:use"]},
        resource_operations={TASKS: ["search", "delete"]},
        accepted_operations={TASKS: ["delete"]},
    )
    assert accepted["ok"]
    assert accepted["access"]["catalog_drift"]["status"] == "current"
    assert (await h.card(access_id)).resource_acceptance[TASKS].operations["delete"] != accepted_before.operations["delete"]


@pytest.mark.asyncio
async def test_list_reports_profile_identity_and_compatible_offers(tmp_path):
    h = _Harness(tmp_path)
    await h.service.create_access(
        USER, label="lg-react", resource_grants={MEMORIES: ["memories:read"]},
        resource_operations={MEMORIES: ["search"]}, client_id=CLIENT,
    )
    listed = await h.service.list_access(USER)
    item = listed["items"][0]
    assert item["caller_profile"]["agent_id"] == "lg-react"
    assert item["caller_profile"]["access_id"] == item["access_id"]
    assert item["stable_identity"] is True
    offers = {offer["resource"]: offer for offer in item["resource_offers"]}
    assert offers[MEMORIES]["reason"] == "already_on_card"
    assert offers[TASKS]["compatible"] is True
    assert offers[MAIL]["reason"] == "identity_scope_incompatible"
    assert item["resource_acceptance"][MEMORIES]["kind"] == "catalog"

    # A legacy record reads as not yet stable.
    now = int(time.time())
    h.persistence.seed(
        h.legacy_authority(
            resource=TASKS, grants=("tasks:use",), operations=("search",),
            created_at=now - 10, expires_at=now + 1000,
        )
    )
    listed = await h.service.list_access(USER)
    by_id = {entry["access_id"]: entry for entry in listed["items"]}
    assert by_id[agent_grant_access_id(GRANTOR, CLIENT, [TASKS])]["stable_identity"] is False


@pytest.mark.asyncio
async def test_a_spent_one_use_permit_does_not_revive_when_the_operation_is_re_added(tmp_path):
    h = _Harness(tmp_path)
    created = await h.service.create_access(
        USER, label="lg-react", resource_grants={TASKS: ["tasks:use"]},
        resource_operations={TASKS: ["search", "delete"]}, client_id=CLIENT,
    )
    access_id = created["access"]["access_id"]
    delete = InvocationAuthority(access_id=access_id, resource=TASKS, surface=SURFACE_OUTER, operation="delete")
    await h.policies.set_policy(owner_subject=GRANTOR, authority=delete, mode=POLICY_ONCE)
    spent = await h.policies.begin(
        owner_subject=GRANTOR, authority=delete, invocation_id="inv-1",
        request_digest=canonical_request_digest({"id": "t-1"}), card_revision=1,
    )
    assert spent.dispatch is True
    removed = await h.service.update_access(
        USER, access_id=access_id, resource_grants={TASKS: ["tasks:use"]}, resource_operations={TASKS: ["search"]},
    )
    assert removed["ok"]
    readded = await h.service.update_access(
        USER, access_id=access_id, resource_grants={TASKS: ["tasks:use"]},
        resource_operations={TASKS: ["search", "delete"]},
    )
    assert readded["ok"]
    decision = await h.policies.begin(
        owner_subject=GRANTOR, authority=delete, invocation_id="inv-2",
        request_digest=canonical_request_digest({"id": "t-2"}), card_revision=3,
    )
    assert decision.allowed is False
    assert decision.reason == "delegated_invocation_limit_exhausted"


@pytest.mark.asyncio
async def test_application_role_overrides_are_validated_and_stored_outside_default_grants(
    tmp_path,
):
    h = _Harness(tmp_path)
    h.catalog.publish(_connections_with_application_apis())
    properties = {
        APPLICATION_OPERATIONS_PROPERTY: {
            "schema": "kdcube.application_operations.v2",
            "mode": "selected",
            "default_role": "kdcube:role:registered",
            "operation_roles": {
                APP_ADMIN: "kdcube:role:super-admin",
            },
        }
    }

    created = await h.service.create_access(
        SUPER_ADMIN_USER,
        label="application client",
        resource_grants={"*": ["kdcube:role:registered"]},
        resource_operations={"*": [APP_READ, APP_ADMIN]},
        properties=properties,
        client_id=CLIENT,
    )

    assert created["ok"], created
    access_id = created["access"]["access_id"]
    card = await h.card(access_id)
    assert card.resource_grants["*"] == ("kdcube:role:registered",)
    assert card.properties == properties
    binding = h.grant_store.bindings[created["access_token"]]
    assert binding["credential"]["attrs"]["resource_grants"]["*"] == [
        "kdcube:role:registered"
    ]
    assert binding["delegation_edges"][0]["grants"] == [
        "kdcube:role:registered",
        "kdcube:role:super-admin",
    ]

    refused = await h.service.update_access(
        SUPER_ADMIN_USER,
        access_id=access_id,
        resource_grants={"*": ["kdcube:role:registered"]},
        resource_operations={"*": [APP_READ]},
    )
    assert refused["ok"] is False
    assert refused["error"] == "application_operation_override_not_selected"

    accepted = await h.service.update_access(
        SUPER_ADMIN_USER,
        access_id=access_id,
        resource_grants={"*": ["kdcube:role:registered"]},
        resource_operations={"*": [APP_READ]},
        properties={
            APPLICATION_OPERATIONS_PROPERTY: {
                "schema": "kdcube.application_operations.v2",
                "mode": "selected",
                "default_role": "kdcube:role:registered",
                "operation_roles": {},
            }
        },
    )
    assert accepted["ok"], accepted
    assert accepted["access"]["resource_operations"] == {"*": [APP_READ]}


@pytest.mark.asyncio
async def test_application_role_policy_rejects_default_grant_mismatch(tmp_path):
    h = _Harness(tmp_path)
    h.catalog.publish(_connections_with_application_apis())

    refused = await h.service.create_access(
        SUPER_ADMIN_USER,
        label="application client",
        resource_grants={"*": ["kdcube:role:super-admin"]},
        resource_operations={"*": [APP_READ]},
        properties={
            APPLICATION_OPERATIONS_PROPERTY: {
                "schema": "kdcube.application_operations.v2",
                "mode": "selected",
                "default_role": "kdcube:role:registered",
                "operation_roles": {},
            }
        },
        client_id=CLIENT,
    )

    assert refused["ok"] is False
    assert refused["error"] == "application_default_role_mismatch"


@pytest.mark.asyncio
async def test_oauth_consent_validates_and_returns_application_role_policy(tmp_path):
    h = _Harness(tmp_path)
    h.catalog.publish(_connections_with_application_apis())
    properties = {
        APPLICATION_OPERATIONS_PROPERTY: {
            "schema": "kdcube.application_operations.v2",
            "mode": "selected",
            "default_role": "kdcube:role:registered",
            "operation_roles": {
                APP_ADMIN: "kdcube:role:super-admin",
            },
        }
    }

    resolved = await h.service.resolve_oauth_consent_authority(
        SUPER_ADMIN_USER,
        client_id="oauth-client-1",
        entry_resource=MEMORIES,
        requested_grants=["memories:read"],
        client_metadata={"kdcube_credential_use": "multi_resource"},
        resource_grants={"*": ["kdcube:role:registered"]},
        resource_operations={"*": [APP_READ, APP_ADMIN]},
        named_service_operations={},
        account_scope={},
        expected_card_revision=0,
        expected_catalog_version=h.catalog.active.version,
        properties=properties,
    )

    assert resolved["ok"], resolved
    assert resolved["resource_grants"] == {"*": ["kdcube:role:registered"]}
    assert resolved["properties"] == properties



@pytest.mark.asyncio
async def test_oauth_consent_editor_accepts_a_whole_card_without_an_entry_resource(tmp_path):
    h = _Harness(tmp_path)
    h.catalog.publish(_connections_with_application_apis())

    resolved = await h.service.resolve_oauth_consent_authority(
        SUPER_ADMIN_USER,
        client_id="oauth-client-1",
        entry_resource="",
        requested_grants=["memories:read"],
        client_metadata={"kdcube_credential_use": "multi_resource"},
        resource_grants={"*": ["kdcube:role:registered"]},
        resource_operations={"*": [APP_READ]},
        named_service_operations={},
        account_scope={},
        expected_card_revision=0,
        expected_catalog_version=h.catalog.active.version,
    )

    assert resolved["ok"], resolved
    assert resolved["resource_grants"] == {"*": ["kdcube:role:registered"]}


@pytest.mark.asyncio
async def test_oauth_consent_editor_refuses_a_first_connector_without_an_entry_resource(tmp_path):
    h = _Harness(tmp_path)
    h.catalog.publish(_connections_with_application_apis())

    resolved = await h.service.resolve_oauth_consent_authority(
        SUPER_ADMIN_USER,
        client_id="oauth-client-2",
        entry_resource="",
        requested_grants=["memories:read"],
        client_metadata={},
        resource_grants={"*": ["kdcube:role:registered"]},
        resource_operations={"*": [APP_READ]},
        named_service_operations={},
        account_scope={},
        expected_card_revision=0,
        expected_catalog_version=h.catalog.active.version,
    )

    assert resolved == {"ok": False, "error": "oauth_consent_identity_incomplete"}


@pytest.mark.asyncio
async def test_oauth_profile_marker_resolves_to_real_card_authority(tmp_path):
    h = _Harness(tmp_path, connections=_connections_with_authorization_profiles())

    resolved = await h.service.resolve_oauth_consent_authority(
        USER,
        client_id="worker-client",
        entry_resource=MEMORIES,
        requested_grants=["work:profile:worker"],
        client_metadata={},
        resource_grants={MEMORIES: ["memories:read"]},
        resource_operations={MEMORIES: ["search"]},
        named_service_operations={},
        account_scope={},
        expected_card_revision=0,
        expected_catalog_version=h.catalog.active.version,
    )

    assert resolved["ok"], resolved
    assert resolved["resource_grants"] == {MEMORIES: ["memories:read"]}
    assert resolved["resource_operations"] == {MEMORIES: ["search"]}
    assert "work:profile:worker" not in resolved["resource_grants"][MEMORIES]


@pytest.mark.asyncio
async def test_oauth_worker_profile_saves_an_operation_the_person_added(tmp_path):
    """The profile is what the consent page
    pre-ticks. The person may tick more, and the Card holds what they chose."""
    h = _Harness(tmp_path, connections=_connections_with_authorization_profiles())

    resolved = await h.service.resolve_oauth_consent_authority(
        USER,
        client_id="worker-client",
        entry_resource=MEMORIES,
        requested_grants=["work:profile:worker"],
        client_metadata={},
        resource_grants={MEMORIES: ["memories:write"]},
        resource_operations={MEMORIES: ["write"]},
        named_service_operations={},
        account_scope={},
        expected_card_revision=0,
        expected_catalog_version=h.catalog.active.version,
    )

    assert resolved["ok"] is True, resolved
    assert resolved["resource_operations"][MEMORIES] == ["write"]


@pytest.mark.asyncio
async def test_oauth_worker_profile_still_reaches_only_the_clients_services(tmp_path):
    """A profile no longer caps the selection, and the client's reach still
    does: a client that connected through one door gets no other service."""
    h = _Harness(tmp_path, connections=_connections_with_authorization_profiles())

    resolved = await h.service.resolve_oauth_consent_authority(
        USER,
        client_id="worker-client",
        entry_resource=MEMORIES,
        requested_grants=["work:profile:worker"],
        client_metadata={},
        resource_grants={TASKS: ["tasks:use"]},
        resource_operations={TASKS: ["search"]},
        named_service_operations={},
        account_scope={},
        expected_card_revision=0,
        expected_catalog_version=h.catalog.active.version,
    )

    assert resolved["ok"] is False
    assert resolved["error"] == "oauth_client_resource_unreachable"
    assert resolved["resources"] == [TASKS]


@pytest.mark.asyncio
async def test_oauth_profile_does_not_reapply_to_an_existing_card(tmp_path):
    h = _Harness(tmp_path, connections=_connections_with_authorization_profiles())
    client_id = "worker-client"
    access_id = stable_connector_access_id(GRANTOR, client_id, MEMORIES)
    h.persistence.seed(
        CardAuthority(
            access_id=access_id,
            client_id=client_id,
            grantor_subject=GRANTOR,
            delegate_subject=f"integration:{client_id}:{GRANTOR}",
            source=ACCESS_SOURCE_OAUTH,
            card_kind=CARD_KIND_CONNECTOR,
            card_revision=1,
            catalog_version=h.catalog.active.version,
            resource_grants={
                MEMORIES: ("memories:read", "memories:write"),
            },
            resource_operations={MEMORIES: ("search", "write")},
            named_service_operations=NamedServiceSelection.none(),
            entry_resource=MEMORIES,
            created_at=int(time.time()) - 60,
            expires_at=int(time.time()) + 3600,
        )
    )

    resolved = await h.service.resolve_oauth_consent_authority(
        USER,
        client_id=client_id,
        entry_resource=MEMORIES,
        requested_grants=["work:profile:worker"],
        client_metadata={},
        resource_grants={
            MEMORIES: ["memories:read", "memories:write"],
        },
        resource_operations={MEMORIES: ["search", "write"]},
        named_service_operations={},
        account_scope={},
        expected_card_revision=1,
        expected_catalog_version=h.catalog.active.version,
    )

    assert resolved["ok"], resolved
    assert resolved["access_id"] == access_id
    assert resolved["resource_operations"] == {
        MEMORIES: ["search", "write"],
    }


# -- A Control Card started from a descriptor profile ---------------------


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("profile", "operations"),
    [("coordinator", ["search", "write"]), ("worker", ["search"])],
)
async def test_a_control_card_starts_from_a_profile_without_reading_another_card(
    tmp_path, profile, operations
):
    h = _Harness(tmp_path, connections=_connections_with_authorization_profiles())

    made = await h.service.control_card_create(
        USER,
        issuer_ref="work:project:one",
        issuer_kind="application",
        issuer_label="One",
        initial_profile=profile,
    )

    assert made["ok"] is True, made
    authority = made["authority"]
    assert authority["resource_operations"] == {MEMORIES: operations}
    assert list(authority["resource_grants"]) == [MEMORIES], "only the declaring resource"
    stored = await h.card(authority["access_id"])
    assert stored.provenance["control_card_initial_selection"] == {
        "profile": profile,
        "catalog_version": h.catalog.active.version,
    }
    assert h.persistence.persist_calls == 1, "no other Card was written"
    assert made["started_from"] == {"profile": profile, "catalog_version": h.catalog.active.version}


@pytest.mark.asyncio
async def test_a_control_card_refuses_an_undeclared_profile_and_two_starts(tmp_path):
    h = _Harness(tmp_path, connections=_connections_with_authorization_profiles())

    missing = await h.service.control_card_create(
        USER, issuer_ref="work:project:one", issuer_kind="application",
        initial_profile="reviewer",
    )
    both = await h.service.control_card_create(
        USER, issuer_ref="work:project:one", issuer_kind="application",
        initial_profile="coordinator", initial_selection_access_id="aut_any",
    )

    assert missing["ok"] is False and missing["error"] == "control_card_initial_profile_not_declared"
    assert missing["profile"] == "reviewer"
    assert both["ok"] is False and both["error"] == "control_card_initial_selection_ambiguous"
    assert h.persistence.persist_calls == 0


@pytest.mark.asyncio
async def test_a_card_an_older_hub_made_empty_is_started_once_when_the_profile_is_asked_again(tmp_path):
    """An older Connection Hub ignored initial_profile and made the Card empty."""

    h = _Harness(tmp_path, connections=_connections_with_authorization_profiles())
    empty = await h.service.control_card_create(
        USER, issuer_ref="work:project:one", issuer_kind="application",
    )
    assert empty["ok"] is True and empty["started_from"] == {}
    assert empty["authority"]["resource_grants"] == {}

    started = await h.service.control_card_create(
        USER, issuer_ref="work:project:one", issuer_kind="application",
        initial_profile="coordinator",
    )

    assert started["ok"] is True, started
    assert started["started"] is True and started["created"] is False
    assert started["authority"]["access_id"] == empty["authority"]["access_id"], "the same fixed id"
    assert started["authority"]["resource_operations"] == {MEMORIES: ["search", "write"]}
    assert started["started_from"]["profile"] == "coordinator"
    stored = await h.card(started["authority"]["access_id"])
    assert stored.card_revision == empty["authority"]["card_revision"] + 1
    assert stored.provenance["control_card_initial_selection"]["profile"] == "coordinator"

    again = await h.service.control_card_create(
        USER, issuer_ref="work:project:one", issuer_kind="application",
        initial_profile="coordinator",
    )
    assert again["created"] is False and "started" not in again, "started once"
    assert (await h.card(started["authority"]["access_id"])).card_revision == stored.card_revision


@pytest.mark.asyncio
async def test_what_a_card_was_made_for_can_be_read_after_its_access_ran_out_and_not_after_its_end(tmp_path):
    h = _Harness(tmp_path)
    made = await h.service.create_access(
        USER, label="x", client_id=CLIENT, resource_grants={TASKS: ["tasks:use"]}, resource_operations={TASKS: ["search"]},
        ttl_seconds=60)
    assert made["ok"], made
    access_id = made["access"]["access_id"]
    holds = {"resource_grants": {TASKS: ["tasks:use"]}, "resource_operations": {TASKS: ["search"]}, "account_scope": {}}
    assert await h.service.agent_card_rights(grantor_subject=GRANTOR, client_id=CLIENT) == holds   # and no access in it
    for who in ({"grantor_subject": OTHER, "client_id": CLIENT}, {"grantor_subject": GRANTOR, "client_id": "another"},
                {"grantor_subject": "", "client_id": CLIENT}):
        assert await h.service.agent_card_rights(**who) is None
    authority, _handles = h.persistence.cards[access_id]
    h.persistence.seed(replace(authority, expires_at=int(time.time()) - 5))
    assert await h.service.agent_access_token(grantor_subject=GRANTOR, client_id=CLIENT, resources=[TASKS]) is None
    assert await h.service.agent_card_rights(grantor_subject=GRANTOR, client_id=CLIENT) == holds
    again = await h.service.create_access(
        USER, label="x", client_id=CLIENT, merge_existing=False, resource_grants={TASKS: ["tasks:use"]},
        resource_operations={TASKS: ["search"]}, ttl_seconds=60)
    assert again["ok"] and again["access"]["access_id"] == access_id, "the same card gets a new access, nobody is asked"
    now = await h.service.agent_access_token(grantor_subject=GRANTOR, client_id=CLIENT, resources=[TASKS])
    assert now["access_token"] == again["access_token"] and now["expires_at"] > time.time()
    assert (await h.service.revoke_access(USER, access_id=access_id))["ok"]
    assert await h.service.agent_card_rights(grantor_subject=GRANTOR, client_id=CLIENT) is None
