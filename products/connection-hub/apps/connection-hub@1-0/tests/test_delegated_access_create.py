"""Delegated access create and recovery preserve the complete card contract."""

from __future__ import annotations

import dataclasses
import inspect
from contextlib import asynccontextmanager
from pathlib import Path
from types import SimpleNamespace

import pytest

from kdcube_ai_app.apps.chat.sdk.runtime.dynamic_module_loader import (
    load_dynamic_module_for_path,
)
from connection_hub.delegated_credentials.automation_access import (
    AutomationAccessService,
)
from connection_hub.invocation_policy import (
    POLICY_ONCE,
    SURFACE_OUTER,
    BundleStorageInvocationPolicyStore,
    InvocationAuthority,
    InvocationPolicyService,
    canonical_request_digest,
)

ACCOUNT_SCOPE = {"linkedin": {"linkedin_acc_1": ["linkedin:post"]}}


def _entrypoint_module():
    bundle_root = Path(__file__).resolve().parents[1]
    _name, module = load_dynamic_module_for_path(bundle_root / "entrypoint.py")
    return module


class _RecordingService:
    def __init__(self) -> None:
        self.calls: list[dict] = []

    async def create_access(self, user, **kwargs):
        self.calls.append({"user": user, **kwargs})
        return {"ok": True}

    async def update_access(self, user, **kwargs):
        self.calls.append({"method": "update", "user": user, **kwargs})
        return {"ok": True}

    async def update_agent_capability_selection(self, user, **kwargs):
        self.calls.append(
            {"method": "update_agent_capability_selection", "user": user, **kwargs}
        )
        return {"ok": True}

    async def extend_client_access(self, user, **kwargs):
        self.calls.append({"method": "extend", "user": user, **kwargs})
        return {"ok": True}

    async def apply_authorization_profile(self, user, **kwargs):
        self.calls.append({"method": "apply_profile", "user": user, **kwargs})
        return {"ok": True}


@pytest.fixture()
def entrypoint(monkeypatch):
    module = _entrypoint_module()
    service = _RecordingService()

    async def _access_service(*_args, **_kwargs):
        return service

    monkeypatch.setattr(module, "_automation_access_service", _access_service)
    monkeypatch.setattr(
        module, "_platform_user_payload", lambda *a, **kw: {"user_id": "google:1"}
    )
    instance = module.ConnectionHubEntrypoint.__new__(module.ConnectionHubEntrypoint)
    return SimpleNamespace(module=module, instance=instance, service=service)


def test_service_still_accepts_account_scope():
    # Guards the other side of the contract: a renamed/removed service
    # parameter must fail here, not silently drop bindings at runtime.
    assert "account_scope" in inspect.signature(AutomationAccessService.create_access).parameters


def test_service_accepts_card_properties_on_create():
    assert "properties" in inspect.signature(
        AutomationAccessService.create_access
    ).parameters


def test_service_accepts_resource_qualified_operations_on_every_grant_path():
    assert "resource_operations" in inspect.signature(
        AutomationAccessService.create_access
    ).parameters
    assert "resource_operations" in inspect.signature(
        AutomationAccessService.extend_client_access
    ).parameters
    assert "access_id" in inspect.signature(
        AutomationAccessService.extend_client_access
    ).parameters


def test_service_accepts_per_operation_descriptor_acceptance():
    assert "accepted_operations" in inspect.signature(
        AutomationAccessService.update_access
    ).parameters


@pytest.mark.asyncio
async def test_service_factory_injects_invocation_policy_service(monkeypatch):
    module = _entrypoint_module()
    captured: dict = {}
    redis = object()
    policies = object()
    project_authorization = object()
    invitation_binding = object()

    class RecordingFactory:
        def __init__(self, **kwargs):
            captured.update(kwargs)

        def bind_issuer_registry(self, registry, *, actor_subject):
            captured["issuer_registry"] = registry
            captured["issuer_actor_subject"] = actor_subject

        def bind_issuer_read_registry(self, registry, **host):
            captured["issuer_read_registry"] = registry
            captured["issuer_read_host"] = host

        def bind_issuer_snapshot_registry(self, registry, **host):
            captured["issuer_snapshot_registry"] = registry
            captured["issuer_snapshot_host"] = host

        def bind_project_authorization_port(self, port):
            captured["project_authorization_port"] = port

        def bind_project_invitation_binding_resolver(self, resolver):
            captured["project_invitation_binding_resolver"] = resolver

    monkeypatch.setattr(module, "AutomationAccessService", RecordingFactory)
    monkeypatch.setattr(module, "_runtime_tenant_project", lambda _entrypoint: ("t", "p"))
    monkeypatch.setattr(module, "_delegated_catalog_resolver", lambda *_args: object())
    async def _card_persistence(*_args):
        return object()

    async def _grant_store(_entrypoint):
        return grant_store

    monkeypatch.setattr(module, "_delegated_card_persistence", _card_persistence)
    monkeypatch.setattr(module, "_invocation_policy_service", lambda _entrypoint: policies)
    grant_store = object()
    monkeypatch.setattr(module, "_oauth_grant_store", _grant_store)

    await module._automation_access_service_for(
        SimpleNamespace(
            redis=redis,
            project_authorization_port=project_authorization,
            project_invitation_binding_resolver=invitation_binding,
        ),
        object(),
    )

    assert captured["redis"] is redis
    assert captured["grant_store"] is grant_store
    assert captured["invocation_policy_service"] is policies
    assert captured["project_authorization_port"] is project_authorization
    assert captured["project_invitation_binding_resolver"] is invitation_binding
    from connection_hub.delegated_credentials.issuer_snapshot import IssuerSnapshotRegistry
    assert type(captured["issuer_snapshot_registry"]) is IssuerSnapshotRegistry
    assert captured["issuer_snapshot_registry"] is not captured["issuer_read_registry"]
    # An unavailable protected context does not borrow the legacy scope helper.
    assert captured["issuer_snapshot_host"] == dict(actor_subject="", actor_classification="", tenant="", project="")


@pytest.mark.asyncio
async def test_oauth_grant_store_stays_on_redis_before_migration_cutover(monkeypatch):
    module = _entrypoint_module()
    redis = object()
    entrypoint = SimpleNamespace(
        redis=redis,
        pg_pool=object(),
        bundle_props={
            "connections": {
                "delegated_credentials": {
                    "authority": {"backend": "redis-migration-source"}
                }
            }
        },
    )
    monkeypatch.setattr(
        module,
        "_runtime_tenant_project",
        lambda _entrypoint: ("demo-tenant", "demo-project"),
    )

    store = await module._oauth_grant_store(entrypoint)

    assert store._r is redis
    assert store._authority_store is None


@pytest.mark.asyncio
async def test_oauth_grant_store_uses_the_prepared_postgresql_authority(monkeypatch):
    module = _entrypoint_module()
    redis = object()
    oauth_authority = object()
    readiness_checks = []
    store = object()

    async def _resolve():
        readiness_checks.append(True)
        return store

    durable = SimpleNamespace(
        oauth=oauth_authority,
        oauth_grants=SimpleNamespace(resolve=_resolve),
    )
    entrypoint = SimpleNamespace(
        redis=redis,
        pg_pool=object(),
        _durable_authority=durable,
        bundle_props={
            "connections": {
                "delegated_credentials": {
                    "authority": {
                        "backend": "postgresql",
                        "generation_id": "durable-authority-v1",
                    }
                }
            }
        },
    )
    monkeypatch.setattr(
        module,
        "_runtime_tenant_project",
        lambda _entrypoint: ("demo-tenant", "demo-project"),
    )

    resolved = await module._oauth_grant_store(entrypoint)

    assert resolved is store
    assert readiness_checks == [True]


def test_entrypoint_registers_delegated_gateway_contract():
    module = _entrypoint_module()
    mcp_spec = getattr(
        module.ConnectionHubEntrypoint.delegated_mcp_gateway,
        "__bundle_mcp_endpoint__",
    )
    api_spec = getattr(
        module.ConnectionHubEntrypoint.delegated_mcp_gateway_access,
        "__bundle_api_method__",
    )
    instance = module.ConnectionHubEntrypoint.__new__(module.ConnectionHubEntrypoint)
    defaults = instance.configuration_defaults()

    assert mcp_spec.alias == "delegated_mcp_gateway"
    assert mcp_spec.route == "public"
    assert mcp_spec.auth_config == (
        "surfaces.as_provider.mcp.delegated_mcp_gateway.auth"
    )
    assert api_spec.alias == "delegated_mcp_gateway_access"
    assert api_spec.route == "public"
    assert defaults["surfaces"]["as_provider"]["mcp"][
        "delegated_mcp_gateway"
    ]["auth"] == {
        "mode": "delegated_proxy",
        "authority_id": "delegated_client",
    }
    assert defaults["connections"]["delegated_credentials"]["gateway"] == {
        "requestable_discovery": {"caller_types": ["resident"]}
    }
    assert defaults["connections"]["delegated_credentials"]["authority"] == {
        "backend": "redis-migration-source",
    }
    gateway_rows = [
        row
        for row in defaults["connections"]["delegated_credentials"]["oauth"][
            "resources"
        ]
        if "delegated_mcp_gateway" in row["resource"]
    ]
    assert gateway_rows == [
        {
            "resource": "*/api/integrations/bundles/*/*/connection-hub@1-0/public/mcp/delegated_mcp_gateway*",
            "label": "Connection Hub delegated MCP gateway",
            "identity_scope": "grantor",
            "resource_selection": True,
        }
    ]


@pytest.mark.asyncio
async def test_entrypoint_builds_request_scoped_delegated_gateway(monkeypatch):
    module = _entrypoint_module()
    instance = module.ConnectionHubEntrypoint.__new__(module.ConnectionHubEntrypoint)
    binding = SimpleNamespace(
        gateway=object(),
        resolve_caller=lambda request: request,
    )
    captured: dict = {}

    async def _binding(**kwargs):
        captured["binding"] = kwargs
        return binding

    async def _surface(**kwargs):
        captured["surface"] = kwargs
        return "gateway-app"

    monkeypatch.setattr(module, "build_hosted_gateway_binding", _binding)
    monkeypatch.setattr(module, "build_delegated_mcp_gateway_app", _surface)
    monkeypatch.setattr(module, "_runtime_tenant_project", lambda _entrypoint: ("t", "p"))

    async def _access_service(*_args):
        return "cards"

    monkeypatch.setattr(module, "_automation_access_service", _access_service)
    remote = SimpleNamespace(one_call="one place for a whole call")
    monkeypatch.setattr(module, "_remote_mcp_service", lambda _entrypoint: remote)
    monkeypatch.setattr(module, "_remote_a2a_service", lambda _entrypoint: "remote-a2a")
    monkeypatch.setattr(module, "_invocation_policy_service", lambda _entrypoint: "policy")
    monkeypatch.setattr(module, "_connections_config", lambda _entrypoint: {"gateway": True})
    request = object()

    result = await module.ConnectionHubEntrypoint.delegated_mcp_gateway(
        instance,
        request=request,
    )

    assert result == "gateway-app"
    assert captured["binding"] == {
        "request": request,
        "access_service": "cards",
        "remote_mcp_service": remote, "one_call": remote.one_call,
        "remote_a2a_service": "remote-a2a", "a2a_limits": "remote-a2a",
        "invocation_policy_service": "policy",
        "tenant": "t",
        "project": "p",
        "connections": {"gateway": True},
        "project_accounts": None, "project_servers": None,   # off
    }
    assert captured["surface"] == {
        "request": request,
        "gateway": binding.gateway,
        "caller_resolver": binding.resolve_caller,
    }


@pytest.mark.asyncio
async def test_gateway_access_api_fails_before_composition_on_auth_denial(monkeypatch):
    module = _entrypoint_module()
    instance = module.ConnectionHubEntrypoint.__new__(module.ConnectionHubEntrypoint)
    denial = object()
    async def _bind(*_args):
        return {}

    monkeypatch.setattr(module, "_bind_delegated_client_request_config", _bind)

    async def _deny(**kwargs):
        assert kwargs["body"] == b"{}"
        return denial

    async def _unexpected(**kwargs):
        raise AssertionError(f"gateway composed after denial: {kwargs}")

    monkeypatch.setattr(module, "authorize_delegated_mcp_proxy_request", _deny)
    monkeypatch.setattr(module, "build_hosted_gateway_binding", _unexpected)

    result = await module.ConnectionHubEntrypoint.delegated_mcp_gateway_access(
        instance,
        request=SimpleNamespace(),
    )

    assert result is denial


@pytest.mark.asyncio
async def test_account_scope_is_forwarded_to_the_service(entrypoint):
    await entrypoint.module.ConnectionHubEntrypoint.delegated_access_create(
        entrypoint.instance,
        data={
            "label": "Automation access",
            "resource_grants": {"res": ["named_services:use"]},
            "account_scope": ACCOUNT_SCOPE,
        },
    )
    call = entrypoint.service.calls[-1]
    assert call["account_scope"] == ACCOUNT_SCOPE


@pytest.mark.asyncio
async def test_absent_account_scope_stays_none(entrypoint):
    await entrypoint.module.ConnectionHubEntrypoint.delegated_access_create(
        entrypoint.instance,
        data={"label": "x", "resource_grants": {"res": ["named_services:use"]}},
    )
    assert entrypoint.service.calls[-1]["account_scope"] is None


@pytest.mark.asyncio
async def test_card_properties_are_forwarded_to_create(entrypoint):
    properties = {
        "kdcube.application_operations": {
            "schema": "kdcube.application_operations.v1",
            "mode": "selected",
        }
    }
    await entrypoint.module.ConnectionHubEntrypoint.delegated_access_create(
        entrypoint.instance,
        data={
            "label": "x",
            "resource_grants": {"*": ["kdcube:role:registered"]},
            "resource_operations": {"*": []},
            "properties": properties,
        },
    )
    assert entrypoint.service.calls[-1]["properties"] == properties


@pytest.mark.asyncio
async def test_update_forwards_explicit_empty_account_scope(entrypoint):
    await entrypoint.module.ConnectionHubEntrypoint.delegated_access_update(
        entrypoint.instance,
        data={
            "access_id": "aut_1",
            "resource_grants": {"res": ["named_services:use"]},
            "account_scope": {},
        },
    )
    assert entrypoint.service.calls[-1]["method"] == "update"
    assert entrypoint.service.calls[-1]["account_scope"] == {}



@pytest.mark.asyncio
async def test_a_limit_for_the_projects_accounts_is_kept_before_the_card_is_saved(entrypoint, monkeypatch):
    seen = []

    async def keep(_entrypoint, _service, _user, access_id, grants):
        assert not entrypoint.service.calls
        seen.append((access_id, grants))

    save = lambda: entrypoint.module.ConnectionHubEntrypoint.delegated_access_update(
        entrypoint.instance, data={"access_id": "aut_1", "resource_grants": {"res": []}})
    monkeypatch.setattr(entrypoint.module, "_keep_project_account_limit", keep)
    await save()
    assert seen == [("aut_1", {"res": []})] and entrypoint.service.calls[-1]["method"] == "update"

    async def lost(*_):
        raise RuntimeError("the database is away")

    entrypoint.service.calls.clear()
    monkeypatch.setattr(entrypoint.module, "_keep_project_account_limit", lost)
    assert (await save())["status"] == 503 and not entrypoint.service.calls


@pytest.mark.asyncio
async def test_a_control_is_saved_while_a_project_may_use_accounts(entrypoint, monkeypatch):
    """The whole save with the real check, which answers for no Card without a credential."""
    from connection_hub.delegated_credentials.cache_io import encode_cache_value
    from connection_hub.delegated_credentials.cards.cache import CARD_CACHE_KIND_CARD
    from connection_hub.delegated_credentials.cards.model import ControlCardBinding
    from connection_hub.delegated_credentials.controls.model import new_credentialless_card

    def control(access_id, kind, **more):
        return dataclasses.replace(new_credentialless_card(
            grantor_subject="google:1", catalog_version="cat-1", control_id=access_id, issuer_ref="library",
            issuer_kind=kind), **more)

    above = control("ctl_above", "application")
    held = {card.access_id: card for card in (above, control("ctl_own", "project", control_card=ControlCardBinding(
        control_id="ctl_above", issuer_ref="library", issuer_kind="application")))}

    class Redis:
        async def get(self, key):
            access_id = key.rsplit(":", 1)[-1]
            card = held.get(access_id)
            return card and encode_cache_value({
                "kind": CARD_CACHE_KIND_CARD, "card_revision": card.card_revision, "authority": card.to_dict()})

    async def held_card(*, grantor_subject, access_id):
        assert grantor_subject == "google:1"
        return SimpleNamespace(card=held[access_id])

    module, instance = entrypoint.module, entrypoint.instance
    monkeypatch.setattr(entrypoint.service, "held_card", held_card, raising=False)
    monkeypatch.setattr(module, "_runtime_tenant_project", lambda _: ("tenant", "project"))
    monkeypatch.setattr(module, "_connections_config", lambda _: {
        "project_accounts": {"enabled": True}})
    instance.pg_pool, instance.redis = object(), Redis()

    for access_id in held:
        with pytest.raises(Exception, match="agent_card_unavailable"):   # why a Control is never asked about
            await module._project_account_door(instance).loses_a_service(
                access_id=access_id, client_id=held[access_id].client_id, grants={})
        saved = await module.ConnectionHubEntrypoint.delegated_access_update(
            instance, data={"access_id": access_id, "resource_grants": {"res": ["named_services:use"]}})
        assert saved["ok"] is True and entrypoint.service.calls[-1]["access_id"] == access_id


@pytest.mark.asyncio
async def test_the_owners_save_keeps_what_was_granted(entrypoint):
    """Only the owner's Save opts into keeping the granted union."""
    await entrypoint.module.ConnectionHubEntrypoint.delegated_access_update(
        entrypoint.instance,
        data={"access_id": "aut_1", "resource_grants": {"res": ["named_services:use"]}},
    )
    assert entrypoint.service.calls[-1]["method"] == "update"
    assert entrypoint.service.calls[-1]["_keep_grants"] is True


@pytest.mark.asyncio
async def test_update_dispatches_agent_capability_selection_without_generic_grants(
    entrypoint,
):
    selection = {
        "schema": "connection_hub.agent_capability_policy.v1",
        "resource": "urn:kdcube:app:tenant:project:bundle:agent",
        "capabilities": {"tools": ["web/search"]},
    }
    await entrypoint.module.ConnectionHubEntrypoint.delegated_access_update(
        entrypoint.instance,
        data={
            "access_id": "agent-card-1",
            "selected_capabilities": selection,
            "expected_card_revision": 4,
        },
    )

    assert entrypoint.service.calls[-1] == {
        "method": "update_agent_capability_selection",
        "user": {"user_id": "google:1"},
        "access_id": "agent-card-1",
        "selected_capabilities": selection,
        "expected_card_revision": 4,
        "revoke": False,
    }


@pytest.mark.asyncio
async def test_update_dispatches_agent_reset_to_control_defaults(entrypoint):
    await entrypoint.module.ConnectionHubEntrypoint.delegated_access_update(
        entrypoint.instance,
        data={
            "access_id": "agent-card-1",
            "reset_to_control_defaults": True,
            "expected_card_revision": 4,
        },
    )

    assert entrypoint.service.calls[-1] == {
        "method": "update_agent_capability_selection",
        "user": {"user_id": "google:1"},
        "access_id": "agent-card-1",
        "selected_capabilities": None,
        "reset_to_control_defaults": True,
        "expected_card_revision": 4,
    }


@pytest.mark.asyncio
async def test_update_forwards_per_operation_descriptor_acceptance(entrypoint):
    accepted = {"urn:resource:one": ["search"]}
    await entrypoint.module.ConnectionHubEntrypoint.delegated_access_update(
        entrypoint.instance,
        data={
            "access_id": "aut_1",
            "resource_grants": {"urn:resource:one": ["external_mcp:use"]},
            "accepted_operations": accepted,
        },
    )
    assert entrypoint.service.calls[-1]["accepted_operations"] == accepted


@pytest.mark.asyncio
async def test_an_accept_only_update_keeps_the_omitted_selection_omitted(entrypoint):
    """An acceptance alone is no "remove every grant"; the service reads None as unchanged."""
    accepted = {"urn:resource:one": ["search"]}
    await entrypoint.module.ConnectionHubEntrypoint.delegated_access_update(
        entrypoint.instance,
        data={"access_id": "aut_1", "accepted_operations": accepted, "expected_card_revision": 3},
    )
    assert entrypoint.service.calls[-1]["method"] == "update"
    assert entrypoint.service.calls[-1]["resource_grants"] is None
    assert entrypoint.service.calls[-1]["accepted_operations"] == accepted


@pytest.mark.asyncio
async def test_absent_operation_acceptance_stays_none(entrypoint):
    await entrypoint.module.ConnectionHubEntrypoint.delegated_access_update(
        entrypoint.instance,
        data={
            "access_id": "aut_1",
            "resource_grants": {"urn:resource:one": ["external_mcp:use"]},
        },
    )
    assert entrypoint.service.calls[-1]["accepted_operations"] is None


@pytest.mark.asyncio
async def test_external_client_grant_forwards_explicit_empty_account_scope(entrypoint):
    await entrypoint.module.ConnectionHubEntrypoint.delegated_agent_grant_create(
        entrypoint.instance,
        data={
            "client_id": "external-client",
            "resource": "res",
            "claims": ["named_services:use"],
            "account_scope": {},
            "replace": True,
        },
    )
    assert entrypoint.service.calls[-1]["method"] == "extend"
    assert entrypoint.service.calls[-1]["account_scope"] == {}


@pytest.mark.asyncio
async def test_external_client_grant_forwards_exact_outer_operation(entrypoint):
    result = await entrypoint.module.ConnectionHubEntrypoint.delegated_agent_grant_create(
        entrypoint.instance,
        data={
            "client_id": "external-client",
            "resource": "https://service.example/mcp",
            "claims": [],
            "outer_operation": "records_export",
        },
    )

    assert result["ok"] is True
    call = entrypoint.service.calls[-1]
    assert call["method"] == "extend"
    assert call["resource_operations"] == {
        "https://service.example/mcp": ["records_export"]
    }


@pytest.mark.asyncio
async def test_external_client_recovery_forwards_exact_card_identity(entrypoint):
    result = await entrypoint.module.ConnectionHubEntrypoint.delegated_agent_grant_create(
        entrypoint.instance,
        data={
            "client_id": "automation:manual-caller",
            "access_id": "aut_exact_card",
            "resource": "https://service.example/mcp",
            "claims": [],
            "outer_operation": "records_export",
        },
    )

    assert result["ok"] is True
    call = entrypoint.service.calls[-1]
    assert call["method"] == "extend"
    assert call["access_id"] == "aut_exact_card"


@pytest.mark.asyncio
async def test_named_service_operations_keep_their_absent_semantics(entrypoint):
    await entrypoint.module.ConnectionHubEntrypoint.delegated_access_create(
        entrypoint.instance,
        data={"label": "x", "resource_grants": {"res": ["named_services:use"]}},
    )
    assert entrypoint.service.calls[-1]["named_service_operations"] is None


@pytest.mark.asyncio
async def test_operation_only_agent_grant_authors_exact_operation(
    entrypoint, monkeypatch
):
    from kdcube_ai_app.apps.chat.sdk.integrations.connection_hub.delegated_to_kdcube import (
        consent_demand,
    )

    calls: list[dict] = []

    async def author(**kwargs):
        calls.append(kwargs)
        return 1

    monkeypatch.setattr(consent_demand, "author_consent_granted_events", author)
    monkeypatch.setattr(
        entrypoint.module,
        "_platform_user_payload",
        lambda *args, **kwargs: {"sub": "user-1", "user_id": "user-1"},
    )
    entrypoint.instance.redis = object()
    resource = "*/kdcube-services@1-0/public/mcp/named_services*"

    result = await entrypoint.module.ConnectionHubEntrypoint.delegated_agent_grant_create(
        entrypoint.instance,
        data={
            "client_id": "kdcube-agent:workspace@1-0:main",
            "resource": resource,
            "claims": [],
            "named_service_operations": {
                "slack": ["object.action.upload_file"]
            },
        },
    )

    assert result["ok"] is True
    assert calls[0]["granted_claims"] == []
    assert calls[0]["granted_named_service_operations"] == {
        "slack": ["object.action.upload_file"]
    }
    assert calls[0]["granted_resource"] == resource


@pytest.mark.asyncio
async def test_outer_operation_only_agent_grant_authors_exact_operation(
    entrypoint, monkeypatch
):
    from kdcube_ai_app.apps.chat.sdk.integrations.connection_hub.delegated_to_kdcube import (
        consent_demand,
    )

    calls: list[dict] = []

    async def author(**kwargs):
        calls.append(kwargs)
        return 1

    monkeypatch.setattr(consent_demand, "author_consent_granted_events", author)
    monkeypatch.setattr(
        entrypoint.module,
        "_platform_user_payload",
        lambda *args, **kwargs: {"sub": "user-1", "user_id": "user-1"},
    )
    entrypoint.instance.redis = object()
    resource = "https://service.example/mcp"

    result = await entrypoint.module.ConnectionHubEntrypoint.delegated_agent_grant_create(
        entrypoint.instance,
        data={
            "client_id": "kdcube-agent:workspace@1-0:main",
            "resource": resource,
            "claims": [],
            "outer_operation": "records_export",
        },
    )

    assert result["ok"] is True
    call = entrypoint.service.calls[-1]
    assert call["resource_operations"] == {resource: ["records_export"]}
    assert calls[0]["granted_resource_operations"] == {
        resource: ["records_export"]
    }
    assert calls[0]["granted_resource"] == resource


@pytest.mark.asyncio
async def test_agent_grant_without_any_authority_is_rejected(entrypoint):
    result = await entrypoint.module.ConnectionHubEntrypoint.delegated_agent_grant_create(
        entrypoint.instance,
        data={
            "client_id": "kdcube-agent:workspace@1-0:main",
            "resource": "*/kdcube-services@1-0/public/mcp/named_services*",
            "claims": [],
        },
    )

    assert result == {
        "ok": False,
        "error": "delegated_agent_grant_requires_resource_and_claims",
    }
    assert entrypoint.service.calls == []


@pytest.mark.asyncio
async def test_claim_only_agent_grant_remains_valid(entrypoint):
    result = await entrypoint.module.ConnectionHubEntrypoint.delegated_agent_grant_create(
        entrypoint.instance,
        data={
            "client_id": "kdcube-agent:workspace@1-0:main",
            "resource": "*/kdcube-services@1-0/public/mcp/named_services*",
            "claims": ["named_services:use"],
        },
    )

    assert result["ok"] is True
    assert entrypoint.service.calls[-1]["resource_grants"] == {
        "*/kdcube-services@1-0/public/mcp/named_services*": [
            "named_services:use"
        ]
    }
    assert entrypoint.service.calls[-1]["named_service_operations"] is None


@pytest.mark.asyncio
async def test_operation_grant_and_once_policy_stay_fail_closed_until_both_commit(
    monkeypatch,
    tmp_path,
):
    module = _entrypoint_module()
    resource = "https://reference.example.test/customers"
    catalog_resource = f"{resource}*"
    access_id = "access_demo"
    client_id = "claude-code"

    class ExistingClientService:
        def __init__(self):
            self.extend_calls = 0
            self.card = {
                "access_id": access_id,
                "client_id": client_id,
                "resource_grants": {resource: ["external_mcp:use"]},
                "resource_operations": {resource: ["status"]},
                "catalog_row_by_resource": {resource: catalog_resource},
                "card_revision": 3,
            }

        async def list_access(self, user):
            assert user["sub"] == "user-1"
            return {
                "ok": True,
                "platform_user_id": "user-1",
                "items": [dict(self.card)],
                "resources": [
                    {
                        "resource": catalog_resource,
                        "operations": [
                            {"name": "status"},
                            {"name": "restart"},
                        ],
                    }
                ],
            }

        async def extend_client_access(self, user, **kwargs):
            assert user["sub"] == "user-1"
            assert kwargs["access_id"] == access_id
            self.extend_calls += 1
            selected = list(
                kwargs["resource_operations"].get(resource, [])
            )
            self.card["resource_operations"] = {
                resource: sorted(
                    set(self.card["resource_operations"][resource])
                    | set(selected)
                )
            }
            self.card["card_revision"] += 1
            return {
                "ok": True,
                "access_id": access_id,
                "access": dict(self.card),
            }

    class Locks:
        @staticmethod
        @asynccontextmanager
        async def lock(**_kwargs):
            yield {}

    policies = InvocationPolicyService(
        store=BundleStorageInvocationPolicyStore(tmp_path),
        mutation_lock=Locks.lock,
    )

    class FailFirstCommit:
        def __init__(self):
            self.failed = False

        async def prepare_policy_change(self, **kwargs):
            return await policies.prepare_policy_change(**kwargs)

        async def commit_policy_change(self, **kwargs):
            if not self.failed:
                self.failed = True
                raise RuntimeError("simulated interruption after card commit")
            return await policies.commit_policy_change(**kwargs)

        async def get(self, **kwargs):
            return await policies.get(**kwargs)

    access = ExistingClientService()
    policy_port = FailFirstCommit()
    from kdcube_ai_app.apps.chat.sdk.integrations.connection_hub.delegated_to_kdcube import (
        consent_demand,
    )

    authored: list[dict] = []

    async def author(**kwargs):
        authored.append(kwargs)
        return 1

    monkeypatch.setattr(consent_demand, "author_consent_granted_events", author)
    async def _access_service(*_args, **_kwargs):
        return access

    monkeypatch.setattr(module, "_automation_access_service", _access_service)
    monkeypatch.setattr(module, "_invocation_policy_service", lambda *a, **kw: policy_port)
    monkeypatch.setattr(
        module,
        "_platform_user_payload",
        lambda *a, **kw: {"sub": "user-1", "user_id": "user-1"},
    )
    instance = module.ConnectionHubEntrypoint.__new__(module.ConnectionHubEntrypoint)
    instance.redis = object()
    payload = {
        "client_id": client_id,
        "access_id": access_id,
        "resource": resource,
        "claims": [],
        "resource_operations": {resource: ["restart"]},
        "invocation_mode": POLICY_ONCE,
        "invocation_change_id": "grant-restart-1",
    }

    interrupted = await module.ConnectionHubEntrypoint.delegated_agent_grant_create(
        instance,
        data=payload,
    )
    assert authored == []
    authority = InvocationAuthority(
        access_id=access_id,
        resource=resource,
        surface=SURFACE_OUTER,
        operation="restart",
    )
    blocked = await policies.begin(
        owner_subject="user-1",
        authority=authority,
        invocation_id="invoke-restart-1",
        request_digest=canonical_request_digest({"service": "api"}),
    )
    completed = await module.ConnectionHubEntrypoint.delegated_agent_grant_create(
        instance,
        data=payload,
    )
    replay = await module.ConnectionHubEntrypoint.delegated_agent_grant_create(
        instance,
        data=payload,
    )

    assert interrupted["error"] == "delegated_invocation_policy_unavailable"
    # The answer says the Card change was saved and the policy is pending, never "nothing saved".
    assert interrupted["outcome"] == "card_committed_policy_pending"
    assert interrupted["access_id"] == access_id and interrupted["access"]["card_revision"] == 4
    assert "restart" in access.card["resource_operations"][resource]
    assert blocked.reason == "delegated_invocation_policy_changing"
    assert completed["invocation_policy"]["mode"] == POLICY_ONCE
    assert completed["invocation_policy"]["remaining"] == 1
    assert replay["replay"] is True
    assert access.extend_calls == 2
    assert len(authored) == 2
    assert all(call["invocation_policy_mode"] == POLICY_ONCE for call in authored)
    assert all(call["invocation_change_id"] == "grant-restart-1" for call in authored)


# -- save preconditions ---------------------------------------------------------


def test_service_still_accepts_the_save_preconditions():
    parameters = inspect.signature(AutomationAccessService.update_access).parameters
    assert "expected_card_revision" in parameters
    assert "expected_catalog_version" in parameters


@pytest.mark.asyncio
async def test_update_forwards_the_editor_preconditions(entrypoint):
    await entrypoint.module.ConnectionHubEntrypoint.delegated_access_update(
        entrypoint.instance,
        data={
            "access_id": "aut_1",
            "resource_grants": {"res": ["named_services:use"]},
            "expected_card_revision": 8,
            "expected_catalog_version": "delegated_catalog_2026-08-14-10-00-00-000_abcdef012345",
        },
    )
    call = entrypoint.service.calls[-1]
    assert call["expected_card_revision"] == 8
    assert call["expected_catalog_version"] == (
        "delegated_catalog_2026-08-14-10-00-00-000_abcdef012345"
    )


@pytest.mark.asyncio
async def test_a_revision_sent_as_a_string_is_accepted(entrypoint):
    await entrypoint.module.ConnectionHubEntrypoint.delegated_access_update(
        entrypoint.instance,
        data={
            "access_id": "aut_1",
            "resource_grants": {"res": ["named_services:use"]},
            "expected_card_revision": "8",
        },
    )
    assert entrypoint.service.calls[-1]["expected_card_revision"] == 8


@pytest.mark.asyncio
async def test_absent_preconditions_stay_none(entrypoint):
    await entrypoint.module.ConnectionHubEntrypoint.delegated_access_update(
        entrypoint.instance,
        data={"access_id": "aut_1", "resource_grants": {"res": ["named_services:use"]}},
    )
    call = entrypoint.service.calls[-1]
    assert call["expected_card_revision"] is None
    assert call["expected_catalog_version"] is None


@pytest.mark.asyncio
async def test_a_malformed_revision_is_a_bad_request_not_a_conflict(entrypoint):
    """A conflict means the editor is stale; a broken field is neither."""
    result = await entrypoint.module.ConnectionHubEntrypoint.delegated_access_update(
        entrypoint.instance,
        data={
            "access_id": "aut_1",
            "resource_grants": {"res": ["named_services:use"]},
            "expected_card_revision": "not-a-number",
        },
    )
    assert result["ok"] is False
    assert result["error"] == "invalid_delegated_access_request"
    assert entrypoint.service.calls == []


# -- surviving a catalog change -------------------------------------------------


def test_a_withdrawn_service_never_freezes_a_card():
    """A card outlives the catalog version it was written against.

    A card records the catalog version it was saved under. When a service is
    withdrawn after that, the card still names it, and the editor does not show
    those entries, so a person cannot remove them. Rejecting the save on them
    made the card permanently unsavable by a change nobody in the editor made.

    On 2026-09-12 renaming one MCP service did exactly this to two live worker
    cards: every edit answered delegated_access_unknown_named_service_resources
    and no amount of clicking could clear it.

    Dropping is safe because it can only narrow: an operation filed under a
    resource the card does not grant confers nothing. And the reconciliation
    immediately above already states this rule for itself, in its own comment:
    "values absent from the active catalog are pruned, not rejected".
    """

    source = inspect.getsource(AutomationAccessService)

    assert "delegated_access_unknown_named_service_resources" not in source, (
        "A selection naming a withdrawn service must be pruned, not rejected: "
        "rejecting leaves the card uneditable forever."
    )
    assert source.count("pruning named-service operations") >= 1


def test_pruned_selections_are_reported_rather_than_silently_removed():
    """Anything removed from a save is named in the result.

    The grantor is entitled to know their card came back smaller than they sent
    it. A save that quietly discards part of a card while reporting success is
    worse than one that fails, because the record of what was granted stops
    matching what a person believes they granted.
    """

    source = inspect.getsource(AutomationAccessService)
    assert "reconciled.pruned_named_service_operations.append" in source
    assert '"reason": "resource_not_selected"' in source


def test_an_ordinary_edit_never_revokes_a_card():
    """Destroying an authorization is deliberate, never a side effect.

    Saving a card whose remaining selections are all unknown to the catalog used
    to revoke it. An operator removing one service from a card lost the card,
    the credential, and the agent's access in a single click, with no
    confirmation, and recovered only through a full re-consent.

    Refusing leaves the card exactly as it was, which is always recoverable.
    Revoking is not. Revocation has its own command and that is where it
    belongs.
    """

    source = inspect.getsource(AutomationAccessService)
    assert "revoke rather than keep an empty card" not in source
    assert "An edit that leaves nothing recognised is REFUSED" in source
    assert "delegated_access_requires_resource_grants" in source


# -- the Card lever ----------------------------------------------


@pytest.mark.asyncio
async def test_apply_profile_forwards_the_card_the_profile_and_the_revision(entrypoint, monkeypatch):
    monkeypatch.setattr(entrypoint.module, "_audit_request_id", lambda _request: "req-1")
    result = await entrypoint.module.ConnectionHubEntrypoint.delegated_access_apply_profile(
        entrypoint.instance,
        data={"access_id": "aut_1", "profile": "coordinator", "expected_card_revision": "4"},
    )
    assert result == {"ok": True}
    call = entrypoint.service.calls[-1]
    assert call["method"] == "apply_profile"
    assert call["access_id"] == "aut_1"
    assert call["profile"] == "coordinator"
    assert call["expected_card_revision"] == 4
    assert call["request_id"] == "req-1"
    assert call["resources"] is None, "no scope in the request, none passed"


@pytest.mark.asyncio
async def test_apply_profile_forwards_a_resource_scope_and_refuses_a_malformed_one(entrypoint):
    """The board's lever scopes the reset to its own resource."""

    scoped = await entrypoint.module.ConnectionHubEntrypoint.delegated_access_apply_profile(
        entrypoint.instance,
        data={"access_id": "aut_1", "profile": "worker", "resources": ["*/problem_board*"]},
    )
    assert scoped == {"ok": True}
    assert entrypoint.service.calls[-1]["resources"] == ["*/problem_board*"]
    before = len(entrypoint.service.calls)
    bad = await entrypoint.module.ConnectionHubEntrypoint.delegated_access_apply_profile(
        entrypoint.instance,
        data={"access_id": "aut_1", "profile": "worker", "resources": "*/problem_board*"},
    )
    assert bad["ok"] is False and bad["error"] == "invalid_delegated_access_request"
    assert len(entrypoint.service.calls) == before


@pytest.mark.asyncio
async def test_apply_profile_with_a_malformed_revision_is_a_bad_request(entrypoint):
    result = await entrypoint.module.ConnectionHubEntrypoint.delegated_access_apply_profile(
        entrypoint.instance,
        data={"access_id": "aut_1", "profile": "worker", "expected_card_revision": "not-a-number"},
    )
    assert result["ok"] is False
    assert result["error"] == "invalid_delegated_access_request"
    assert entrypoint.service.calls == []


@pytest.mark.asyncio
async def test_the_screens_update_hands_the_project_policy_to_update_access(entrypoint):
    # The owner's Save of a bound agent Card is decided by its project's policy.
    asked = []

    class AgentCards:
        async def authorize_write(self, user, *, access_id, project_ref):
            asked.append((user["user_id"], access_id, project_ref))
            return {"ok": False, "error": "denied"}

    async def agent_card_access(_request):
        return AgentCards()

    entrypoint.instance._project_agent_card_access = agent_card_access
    await entrypoint.module.ConnectionHubEntrypoint.delegated_access_update(
        entrypoint.instance, data={"access_id": "aut_1", "resource_grants": {"res": ["use"]}})
    authorize = entrypoint.service.calls[-1]["_authorize_agent_card"]
    assert await authorize("aut_1", "work:project:synthetic") == {"ok": False, "error": "denied"}
    assert asked == [("google:1", "aut_1", "work:project:synthetic")]


@pytest.mark.asyncio
async def test_w1018_agent_grant_event_carries_the_resulting_account_scope(entrypoint, monkeypatch):
    """A consent that binds the account
    hands the matcher the Card's resulting account scope, and never the Card id as
    an account; an account-binding demand must not close while the account is unbound."""
    from kdcube_ai_app.apps.chat.sdk.integrations.connection_hub.delegated_to_kdcube import (
        consent_demand,
    )

    calls: list[dict] = []

    async def author(**kwargs):
        calls.append(kwargs)
        return 1

    monkeypatch.setattr(consent_demand, "author_consent_granted_events", author)
    monkeypatch.setattr(
        entrypoint.module,
        "_platform_user_payload",
        lambda *args, **kwargs: {"sub": "user-1", "user_id": "user-1"},
    )
    entrypoint.instance.redis = object()
    resource = "*/kdcube-services@1-0/public/mcp/named_services*"
    scope = {"google": {"google_acct_1": ["slides:read"]}}
    # The Card after the merge: an earlier binding kept beside the new one. A malformed
    # entry (claims not a list) is not passed on as coverage.
    resulting = {"google": {"google_acct_0": ["drive:read"], "google_acct_1": ["slides:read"], "bad": "slides:read"}}
    service_create = entrypoint.service.create_access

    async def create_access(user, **kwargs):
        await service_create(user, **kwargs)
        return {"ok": True, "access_id": "agent-1", "access": {
            "access_id": "agent-1", "resource_grants": {resource: ["named_services:use", "slides:read"]},
            "account_scope": resulting,
        }}

    entrypoint.service.create_access = create_access

    result = await entrypoint.module.ConnectionHubEntrypoint.delegated_agent_grant_create(
        entrypoint.instance,
        data={
            "client_id": "kdcube-agent:workspace@1-0:main",
            "resource": resource,
            "claims": ["named_services:use", "slides:read"],
            "account_scope": scope,
        },
    )

    assert result["ok"] is True
    assert entrypoint.service.calls[-1]["account_scope"] == scope
    assert calls and calls[0]["account_id"] == "", "the Card id is not a provider account"
    assert calls[0]["granted_account_scope"] == {
        "google": {"google_acct_0": ["drive:read"], "google_acct_1": ["slides:read"]},
    }
    assert calls[0]["granted_claims"] == ["named_services:use", "slides:read"]


@pytest.mark.asyncio
async def test_w1018_agent_grant_event_is_not_authored_through_a_scope_blind_sdk(entrypoint, monkeypatch, caplog):
    """An SDK whose completion matcher cannot take the account scope is never
    called: its resource-only match is the false completion this avoids. The
    approval still succeeds, and a bounded diagnostic names why no event was sent."""
    from kdcube_ai_app.apps.chat.sdk.integrations.connection_hub.delegated_to_kdcube import (
        consent_demand,
    )

    calls: list[dict] = []

    async def author(*, redis, user_id, provider_id, granted_claims, granted_named_service_operations=None,
                     granted_resource_operations=None, granted_resource="", connector_app_id="", account_id="",
                     invocation_policy_mode="", invocation_policy_revision=0, invocation_change_id="",
                     connection_hub_bundle_id="", source_factory=None):
        calls.append({"account_id": account_id, "granted_claims": list(granted_claims)})
        return 1

    monkeypatch.setattr(consent_demand, "author_consent_granted_events", author)
    monkeypatch.setattr(
        entrypoint.module,
        "_platform_user_payload",
        lambda *args, **kwargs: {"sub": "user-1", "user_id": "user-1"},
    )
    entrypoint.instance.redis = object()

    result = await entrypoint.module.ConnectionHubEntrypoint.delegated_agent_grant_create(
        entrypoint.instance,
        data={
            "client_id": "kdcube-agent:workspace@1-0:main",
            "resource": "*/kdcube-services@1-0/public/mcp/named_services*",
            "claims": ["named_services:use"],
            "account_scope": {"google": {"google_acct_1": ["slides:read"]}},
        },
    )

    assert result["ok"] is True
    assert calls == [], "the scope-blind matcher is not called"
    assert "sdk_completion_without_account_scope" in caplog.text


def test_w1018_accepts_keyword_reads_the_signature(entrypoint):
    accepts = entrypoint.module._accepts_keyword

    def explicit(*, a, b=None):
        return a, b

    def open_ended(*, a, **rest):
        return a, rest

    assert accepts(explicit, "b") is True
    assert accepts(explicit, "granted_account_scope") is False
    assert accepts(open_ended, "granted_account_scope") is True
    assert accepts(object(), "x") is False



@pytest.mark.asyncio
async def test_revoke_unticked_turns_off_keeping_what_was_granted(entrypoint):
    """Save keeps the granted union; Save with revoke writes the selection as the grants."""
    await entrypoint.module.ConnectionHubEntrypoint.delegated_access_update(
        entrypoint.instance,
        data={"access_id": "aut_1", "resource_grants": {"res": ["named_services:use"]}, "revoke": True},
    )
    assert entrypoint.service.calls[-1]["method"] == "update"
    assert entrypoint.service.calls[-1]["_keep_grants"] is False


@pytest.mark.asyncio
async def test_revoke_reaches_the_agent_capability_selection_write(entrypoint):
    selection = {"schema": "connection_hub.agent_capability_policy.v1", "resource": "urn:a", "capabilities": {}}
    await entrypoint.module.ConnectionHubEntrypoint.delegated_access_update(
        entrypoint.instance,
        data={"access_id": "agent-card-1", "selected_capabilities": selection, "expected_card_revision": 4,
              "revoke": True},
    )
    assert entrypoint.service.calls[-1]["method"] == "update_agent_capability_selection"
    assert entrypoint.service.calls[-1]["revoke"] is True


@pytest.mark.asyncio
@pytest.mark.parametrize("way", ["delegated_mcp_gateway", "remote_mcp_proxy"])
async def test_an_agent_that_uses_its_persons_own_service_straight_is_known_to_have_read(monkeypatch, way):
    """Both addresses that lead past the projects' door keep it before the service is asked."""
    module = _entrypoint_module()
    instance = module.ConnectionHubEntrypoint.__new__(module.ConnectionHubEntrypoint)
    steps, given = [], {}

    class Remote:
        one_call = None

        async def call_tool(self, **_asked):
            steps.append("called")
            return {}

    class Servers:
        async def gave_others_text(self, *, access_id, client_id):
            steps.append((access_id, client_id))

    async def built(**kwargs):
        given.update(kwargs)
        return SimpleNamespace(gateway=object(), resolve_caller=None)

    async def cards(*_args):
        return "cards"
    for name in ("build_hosted_gateway_binding", "build_delegated_mcp_gateway_app", "build_remote_mcp_proxy_app"):
        monkeypatch.setattr(module, name, built)
    monkeypatch.setattr(module, "_runtime_tenant_project", lambda _entrypoint: ("t", "p"))
    monkeypatch.setattr(module, "_automation_access_service", cards)
    monkeypatch.setattr(module, "_remote_mcp_service", lambda _entrypoint: Remote())
    monkeypatch.setattr(module, "_remote_a2a_service", lambda _entrypoint: None)
    monkeypatch.setattr(module, "_invocation_policy_service", lambda _entrypoint: "policy")
    monkeypatch.setattr(module, "_connections_config", lambda _entrypoint: {})
    monkeypatch.setattr(module, "_project_account_tools", lambda _entrypoint: None)
    monkeypatch.setattr(module, "_project_server_tools", lambda _entrypoint: Servers())
    monkeypatch.setattr(module.DelegatedCredentialView, "from_request",
                        classmethod(lambda _cls, _request: SimpleNamespace(registry_access_id="a1", client_id="c1")))
    await getattr(module.ConnectionHubEntrypoint, way)(instance, request=object())
    service = given["remote_mcp_service"] if way == "delegated_mcp_gateway" else given["service"]
    assert steps == []
    await service.call_tool(connector="one", tool_name="search", arguments={})
    assert steps == [("a1", "c1"), "called"]
