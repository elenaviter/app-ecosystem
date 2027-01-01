"""The project path to an agent's Card, at the app boundary.

Connection Hub asks the project host (the project host) "may this person open or
change this agent's Card" under the person's session, and serves three
operations that act through that answer.
"""

from __future__ import annotations

import asyncio
from pathlib import Path
from types import SimpleNamespace

import pytest
import yaml

from connection_hub.delegated_credentials.project_agent_card_access import (
    AgentCardAuthorizationError,
    AgentCardDecision,
    RefusingAgentCardAuthorizationPort,
)
from kdcube_ai_app.apps.chat.sdk.runtime.dynamic_module_loader import (
    load_dynamic_module_for_path,
)

BUNDLE_ROOT = Path(__file__).resolve().parents[1]
OPERATIONS = ("project_agent_card_get", "project_agent_card_update", "project_agent_card_apply_profile")


@pytest.fixture(autouse=True)
def _earlier_platform(monkeypatch):
    """Here the platform has no general approval yet; with it: ``test_person_device_approval.py``."""
    from kdcube_ai_app.apps.chat.sdk.integrations.connection_hub.delegated_credentials.oauth.http import routes

    for name in ("prepare_device_approval", "approve_device_for_person"):
        monkeypatch.delattr(routes, name, raising=False)


def _entrypoint_module():
    _name, module = load_dynamic_module_for_path(BUNDLE_ROOT / "entrypoint.py")
    return module


def _membership_module():
    _name, module = load_dynamic_module_for_path(BUNDLE_ROOT / "services" / "project_membership.py")
    return module


def test_the_agent_card_question_goes_to_the_project_host_under_the_session():
    module = _membership_module()
    calls = []

    async def caller(**kwargs):
        calls.append(kwargs)
        return {"ok": True, "decision": {
            "allowed": True, "via": "project_admin", "grantor_subject": "owner-one",
            "access_id": "aut_a", "project_ref": "work:project:one", "action": "write",
        }}

    port = module.BundleOperationAgentCardAuthorizer(bundle_id="problem-board@1-0", caller=caller)
    decision = asyncio.run(port.authorize_agent_card(access_id="aut_a", project_ref="work:project:one", action="write"))
    assert calls == [{"bundle_id": "problem-board@1-0", "operation": "project_agent_card_authorize",
                      "data": {"access_id": "aut_a", "scope_ref": "work:project:one",
                               "project_ref": "work:project:one", "action": "write"}}]
    assert decision.allowed and decision.via == "project_admin" and decision.grantor_subject == "owner-one"


def test_host_refusals_and_failures():
    module = _membership_module()

    async def refusing(**_kwargs):
        return {"ok": False, "error": {"code": "work_identity_required"}}

    refused = asyncio.run(module.BundleOperationAgentCardAuthorizer(bundle_id="pb", caller=refusing)
                          .authorize_agent_card(access_id="aut_a", project_ref="", action="read"))
    assert refused.allowed is False and refused.reason == "work_identity_required"

    async def broken(**_kwargs):
        raise RuntimeError("down")

    with pytest.raises(AgentCardAuthorizationError) as down:
        asyncio.run(module.BundleOperationAgentCardAuthorizer(bundle_id="pb", caller=broken)
                    .authorize_agent_card(access_id="aut_a", project_ref="", action="read"))
    assert down.value.reason == "project_agent_card_provider_unavailable"

    async def bad(**_kwargs):
        return {"ok": True, "decision": {"allowed": True, "via": "owner"}}

    with pytest.raises(AgentCardAuthorizationError):
        asyncio.run(module.BundleOperationAgentCardAuthorizer(bundle_id="pb", caller=bad)
                    .authorize_agent_card(access_id="aut_a", project_ref="", action="read"))


def test_the_descriptor_names_the_operation_and_fails_closed_without_a_provider():
    module = _membership_module()
    configured = SimpleNamespace(bundle_props={"project_membership": {"provider": {
        "bundle_id": "problem-board@1-0", "operation": "project_membership_resolve",
        "agent_card_operation": "project_agent_card_authorize"}}})
    port = module.descriptor_agent_card_port(configured)
    assert isinstance(port, module.BundleOperationAgentCardAuthorizer)
    assert isinstance(module.descriptor_agent_card_port(SimpleNamespace(bundle_props={})), RefusingAgentCardAuthorizationPort)

    # The template configures this port through its named agent_card authority.
    template = yaml.safe_load((BUNDLE_ROOT / "config" / "bundles.template.yaml").read_text())
    from_template = module.descriptor_agent_card_port(SimpleNamespace(bundle_props=template["bundles"]["items"][0]["config"]))
    assert isinstance(from_template, module.BundleOperationAgentCardAuthorizer)
    assert from_template._operation == "project_agent_card_authorize"


def test_the_three_operations_are_csrf_protected_posts():
    module = _entrypoint_module()
    for alias in OPERATIONS:
        method = getattr(getattr(module.ConnectionHubEntrypoint, alias), "__bundle_api_method__")
        assert method.alias == alias and method.http_method == "POST"
        assert alias in module.CSRF_PROTECTED_OPERATION_ALIASES


def _serve_catalog(monkeypatch, version="c1"):
    """The serving readers a running chat-proc gives the carrier: here one catalog, unchanged since her consent."""
    from kdcube_ai_app.apps.chat.sdk.integrations.connection_hub.delegated_credentials import serving

    class Catalog:
        async def resolve_active(self):
            return SimpleNamespace(version=version, connections=None)

    async def build(*, redis, tenant, project):
        return serving.DelegatedServingResolvers(catalog=Catalog(), cards=None)

    monkeypatch.setattr(serving, "build_delegated_serving_resolvers", build)


def test_board_peer_approves_the_exact_device_with_recorded_consent(monkeypatch):
    from starlette.responses import JSONResponse
    from kdcube_ai_app.apps.chat.sdk.infra.bundle_operations import bind_peer_caller_bundle_id
    from kdcube_ai_app.apps.chat.sdk.integrations.connection_hub.delegated_credentials.oauth.http import routes

    module = _entrypoint_module()
    instance = module.ConnectionHubEntrypoint.__new__(module.ConnectionHubEntrypoint)
    instance.bundle_props = {
        "project_membership": {"provider": {"bundle_id": "problem-board@1-0", "operation": "project_membership_resolve"}},
        "connections": {"delegated_credentials": {"oauth": {"issuer": "https://hub.example/oauth"}}},
    }
    instance.runtime_identity = lambda: {"tenant": "tenant", "project": "host"}
    calls = []

    async def bind_config(_entrypoint, request):
        assert dict(request.headers) == {}
        assert request.cookies == {}
        assert str(request.url) == "https://hub.example/oauth"

    async def permission(_entrypoint, data, *, tenant_project, owner_cards, include_approval_profile):
        assert tenant_project == ("tenant", "host")
        assert include_approval_profile and data["action"] == "approve"
        assert await owner_cards("owner", "work:project:one", "problem_board", ["project.link_worker"])
        return {
            "ok": True, "grant_version": "v1",
            "approval_profile": {"resource": "problem_board", "catalog_version": "c1", "permissions": ["work:relay"]},
        }

    async def owner_cards(_entrypoint, request, owner, project, resource, grants):
        assert request.cookies == {}
        return (owner, project, resource, grants) == ("owner", "work:project:one", "problem_board", ["project.link_worker"])

    async def device(request, **decision):
        assert dict(request.headers) == {}
        calls.append(decision)
        return JSONResponse({"ok": True, "approval": {"actor_principal": "card:earlier", "grant_version": "v0"}})

    monkeypatch.setattr(module, "_bind_delegated_client_request_config", bind_config)
    monkeypatch.setattr(module, "agent_launch_permission", permission)
    monkeypatch.setattr(module.ConnectionHubEntrypoint, "_launch_owner_cards", owner_cards)
    monkeypatch.setattr(routes, "approve_board_launch_device", device)
    _serve_catalog(monkeypatch)
    target = {
        "project_ref": "work:project:one", "machine": "machine-a", "runtime": "codex",
        "runtime_session_id": "session-one", "run_request_id": "run-one",
        "account_fingerprint": "selected-account", "user_code": "ABCD-EFGH",
    }
    payload = {
        **target, "owner_subject": "owner", "resource": "problem_board", "delegated": True,
        "actor_principal": "card:coordinator",
    }

    with bind_peer_caller_bundle_id("another-bundle"):
        refused = asyncio.run(instance.project_agent_launch_approve(data=payload))
    assert refused["status"] == 403
    assert calls == []

    with bind_peer_caller_bundle_id("problem-board@1-0"):
        approved = asyncio.run(instance.project_agent_launch_approve(data=payload))
    assert approved == {"ok": True, "approval": {"actor_principal": "card:earlier", "grant_version": "v0"}}
    assert calls == [{
        **target, "owner": {"user_id": "owner", "permissions": ["work:relay"]},
        "board_bundle": "problem-board@1-0", "resource": "problem_board", "catalog_version": "c1",
        "actor_principal": "card:coordinator", "grant_version": "v1",
    }]


def test_taking_over_from_another_agent_asks_for_its_own_permission_and_names_both_cards(monkeypatch):
    """The request names the Card that proves who asks and the one that is the ceiling; nothing else passes."""
    from starlette.responses import JSONResponse
    from kdcube_ai_app.apps.chat.sdk.infra.bundle_operations import bind_peer_caller_bundle_id
    from kdcube_ai_app.apps.chat.sdk.integrations.connection_hub.delegated_credentials.oauth.http import routes

    instance, payload, _built = _in_process_launch_setup(monkeypatch, catalog_version="c1")
    owner = type(instance).project_agent_launch_approve.__globals__
    instance.pg_pool, asked, given = object(), [], []
    names = {"proof_access_id": "card-new", "predecessor_access_id": "card-old"}

    async def permission(_entrypoint, data, **_):
        asked.append(data["action"])
        return {"ok": True, "grant_version": "v1",
                "approval_profile": {"resource": payload["resource"], "catalog_version": "c1", "permissions": []}}

    async def succeeding(request, **decision):
        given.append(decision)
        return JSONResponse({"ok": True})

    monkeypatch.setitem(owner, "agent_launch_permission", permission)
    monkeypatch.setitem(owner, "card_succession_store", lambda _entrypoint, *scope: scope)
    monkeypatch.setattr(routes, "approve_succeeding_device", succeeding, raising=False)

    host, kept = instance.bundle_props["project_membership"]["provider"]["bundle_id"], []

    async def keep(_entrypoint, _request, owner_subject, access_id, user_code):
        assert not given   # before the new Card is given
        kept.append((owner_subject, access_id, user_code))

    monkeypatch.setitem(owner, "_keep_project_account_no", keep)

    def approve(**changes):
        with bind_peer_caller_bundle_id(host):
            return asyncio.run(instance.project_agent_launch_approve(data={**payload, "succeeds": names, **changes}))

    assert approve() == {"ok": True} and asked == ["rotate_shared"]
    [decision] = given
    assert kept == [(payload["owner_subject"], "card-old", payload["user_code"])]

    async def lost(*_):
        raise RuntimeError("the database is away")

    # What the owner chose about the project's accounts can't be kept: no new Card.
    monkeypatch.setitem(owner, "_keep_project_account_no", lost)
    assert approve()["status"] == 503 and len(given) == 1
    asked.pop()
    given.clear()
    given.append(decision)
    monkeypatch.setitem(owner, "_keep_project_account_no", lambda *_: asyncio.sleep(0))
    assert {key: decision[key] for key in names} == names and decision["claims"] == ("tenant", "host")
    assert decision["project_ref"] == payload["project_ref"] and decision["machine"] == payload["machine"]

    for changes in ({"succeeds": {}}, {"succeeds": {**names, "ceiling": "none"}}, {"delegated": False},
                    {"succeeds": {**names, "predecessor_access_id": ""}}):
        assert approve(**changes)["error"] == "agent_launch_consent_request_invalid"
    monkeypatch.setitem(owner, "card_succession_store", None)
    assert approve()["error"] == "agent_launch_approval_unavailable"
    assert len(given) == 1


def test_delegated_approve_in_process_reaches_the_real_device_store(monkeypatch):
    """The board calls the Hub in-process, with no HTTP request.

    The Hub builds a carrier request, and the SDK's ``approve_board_launch_device``
    reads the device store through ``request.app.state``. A carrier without
    ``scope["app"]`` raised ``KeyError('app')`` there, which the board reported as
    ``connection_hub_unavailable``. Here the real SDK function and the real
    ``get_grant_store`` run with the PostgreSQL authority (as live servers do):
    the Hub's request binding puts the resolved grant store on ``request.state``
    (``_bind_delegated_client_request_config``), so the SDK takes that bound store and
    never refuses with ``postgresql_store_not_bound``. Only the device store at the
    end is a fake: a recorded approval replays.
    """
    from kdcube_ai_app.apps.chat.sdk.infra.bundle_operations import bind_peer_caller_bundle_id
    from kdcube_ai_app.apps.chat.sdk.integrations.connection_hub.delegated_credentials.oauth.http import device

    module = _entrypoint_module()
    instance = module.ConnectionHubEntrypoint.__new__(module.ConnectionHubEntrypoint)
    instance.bundle_props = {
        "project_membership": {"provider": {"bundle_id": "problem-board@1-0", "operation": "project_membership_resolve"}},
        "connections": {"delegated_credentials": {"oauth": {"issuer": "https://hub.example/oauth"}}},
    }
    instance.runtime_identity = lambda: {"tenant": "tenant", "project": "host"}
    seen = []

    bound = SimpleNamespace(redis=object())

    async def bind_config(_entrypoint, request):
        # What the real binding sets for this request, with Redis present.
        request.state.oauth_authority_backend = "postgresql"
        request.state.oauth_grant_store = bound

    async def permission(_entrypoint, data, *, tenant_project, owner_cards, include_approval_profile):
        return {
            "ok": True, "grant_version": "v1",
            "approval_profile": {"resource": "problem_board", "catalog_version": "c1", "permissions": ["work:relay"]},
        }

    async def owner_cards(_entrypoint, request, owner, project, resource, grants):
        return True

    class Store:
        async def approval_receipt(self, receipt):
            seen.append(receipt)
            return {"actor_principal": "card:coordinator", "grant_version": "v1"}

    monkeypatch.setattr(module, "_bind_delegated_client_request_config", bind_config)
    monkeypatch.setattr(module, "agent_launch_permission", permission)
    monkeypatch.setattr(module.ConnectionHubEntrypoint, "_launch_owner_cards", owner_cards)
    monkeypatch.setattr(device, "oauth_tenant_project", lambda request: ("tenant", "host"))
    def device_store(redis, tenant, project):
        assert redis is bound.redis and (tenant, project) == ("tenant", "host")
        return Store()

    monkeypatch.setattr(device, "DeviceGrantStore", device_store)
    _serve_catalog(monkeypatch)
    payload = {
        "project_ref": "work:project:one", "machine": "machine-a", "runtime": "codex",
        "runtime_session_id": "session-one", "run_request_id": "run-one",
        "account_fingerprint": "selected-account", "user_code": "ABCD-EFGH",
        "owner_subject": "owner", "resource": "problem_board", "delegated": True,
        "actor_principal": "card:coordinator",
    }

    with bind_peer_caller_bundle_id("problem-board@1-0"):
        answer = asyncio.run(instance.project_agent_launch_approve(data=payload))
    assert answer["ok"] is True and answer["state"] == "approved" and answer["replayed"] is True
    assert answer["approval"] == {"actor_principal": "card:coordinator", "grant_version": "v1"}
    assert len(seen) == 1


def _in_process_launch_setup(monkeypatch, *, catalog_version, catalogs=None, permission_answer=None):
    """The in-process approve with the real SDK path up to the device-code read."""
    from kdcube_ai_app.apps.chat.sdk.integrations.connection_hub.delegated_credentials import serving
    from kdcube_ai_app.apps.chat.sdk.integrations.connection_hub.delegated_credentials.oauth.http import device

    module = _entrypoint_module()
    instance = module.ConnectionHubEntrypoint.__new__(module.ConnectionHubEntrypoint)
    instance.bundle_props = {
        "project_membership": {"provider": {"bundle_id": "problem-board@1-0", "operation": "project_membership_resolve"}},
        "connections": {"delegated_credentials": {"oauth": {"issuer": "https://hub.example/oauth"}}},
    }
    instance.runtime_identity = lambda: {"tenant": "tenant", "project": "host"}
    bound = SimpleNamespace(redis=object())
    built = []

    async def bind_config(_entrypoint, request):
        request.state.oauth_authority_backend = "postgresql"
        request.state.oauth_grant_store = bound

    async def permission(_entrypoint, data, *, tenant_project, owner_cards, include_approval_profile):
        return permission_answer or {
            "ok": True, "grant_version": "v1",
            "approval_profile": {"resource": "problem_board", "catalog_version": "c1", "permissions": ["work:relay"]},
        }

    async def owner_cards(_entrypoint, request, owner, project, resource, grants):
        return True

    class Store:
        async def approval_receipt(self, receipt):
            return None

        async def read_user_code(self, user_code, *, attempt_key):
            return SimpleNamespace(status="not_found", request=None)

    documents = dict(catalogs or {})

    class Catalog:
        async def resolve_active(self):
            return SimpleNamespace(version=catalog_version, connections=documents.get(catalog_version))

        async def resolve_version(self, version):
            return SimpleNamespace(version=version, connections=documents[version]) if version in documents else None

    async def build(*, redis, tenant, project):
        built.append((tenant, project))
        return serving.DelegatedServingResolvers(catalog=Catalog(), cards=None)

    monkeypatch.setattr(module, "_bind_delegated_client_request_config", bind_config)
    monkeypatch.setattr(module, "agent_launch_permission", permission)
    monkeypatch.setattr(module.ConnectionHubEntrypoint, "_launch_owner_cards", owner_cards)
    monkeypatch.setattr(device, "oauth_tenant_project", lambda request: ("tenant", "host"))
    monkeypatch.setattr(device, "DeviceGrantStore", lambda redis, tenant, project: Store())
    monkeypatch.setattr(serving, "build_delegated_serving_resolvers", build)
    payload = {
        "project_ref": "work:project:one", "machine": "machine-a", "runtime": "codex",
        "runtime_session_id": "session-one", "run_request_id": "run-one",
        "account_fingerprint": "selected-account", "user_code": "ABCD-EFGH",
        "owner_subject": "owner", "resource": "problem_board", "delegated": True,
        "actor_principal": "card:coordinator",
    }
    return instance, payload, built


def test_delegated_approve_in_process_reads_the_active_catalog(monkeypatch):
    """The carrier gets the delegated serving readers chat-proc keeps on its own app.

    Without them the active catalog read as "" and every approve was refused with
    ``consent_catalog_changed``. With them the consent's catalog matches, and the
    approve goes on to the device-code read (here: no such code).
    """
    from kdcube_ai_app.apps.chat.sdk.infra.bundle_operations import bind_peer_caller_bundle_id

    instance, payload, built = _in_process_launch_setup(monkeypatch, catalog_version="c1")
    with bind_peer_caller_bundle_id("problem-board@1-0"):
        first = asyncio.run(instance.project_agent_launch_approve(data=payload))
        second = asyncio.run(instance.project_agent_launch_approve(data=payload))
    assert first == {"ok": False, "error": "oauth_device_decision_unavailable", "status": 409}
    assert second == first
    assert built == [("tenant", "host")]


def _board_catalog(*, description="Resume or stop a member agent", operations=("worker.publish", "project.agent.control")):
    return {"delegated_credentials": {"oauth": {
        "enabled": True,
        "capabilities": [{"grant": "work:relay", "label": "Relay"}, {"grant": "work:coordinate", "label": "Coordinate"}],
        "resources": [{
            "resource": "problem_board", "label": "Problem Board", "grants": ["work:relay", "work:coordinate"],
            "tools": {
                "worker.publish": {"label": "Publish", "grants": ["work:relay"]},
                "project.agent.control": {"label": "Control", "description": description, "grants": ["work:relay"]},
                "assignment.assign": {"label": "Assign", "grants": ["work:coordinate"]},
            },
            "authorization_profiles": {"worker": {"scope": "work:profile:worker", "label": "Worker",
                                                  "operations": list(operations)}},
        }],
    }}}


def test_a_reworded_catalog_keeps_her_launch_consent(monkeypatch):
    """Her consent names catalog c1; c2 only rewords a description, so the approve goes on under c2."""
    from kdcube_ai_app.apps.chat.sdk.infra.bundle_operations import bind_peer_caller_bundle_id

    catalogs = {"c1": _board_catalog(), "c2": _board_catalog(description="Resume, stop or start it fresh")}
    instance, payload, _built = _in_process_launch_setup(monkeypatch, catalog_version="c2", catalogs=catalogs)
    with bind_peer_caller_bundle_id("problem-board@1-0"):
        answer = asyncio.run(instance.project_agent_launch_approve(data=payload))
    assert answer == {"ok": False, "error": "oauth_device_decision_unavailable", "status": 409}


def _approve_seen(monkeypatch, *, catalogs, knows_within=True, permission_answer=None, succeeds=None):
    """One delegated approve; what the platform's approval was called with, or ``None`` when it was not called."""
    from kdcube_ai_app.apps.chat.sdk.infra.bundle_operations import bind_peer_caller_bundle_id
    from kdcube_ai_app.apps.chat.sdk.integrations.connection_hub.delegated_credentials.oauth.http import routes
    from starlette.responses import JSONResponse

    instance, payload, _built = _in_process_launch_setup(
        monkeypatch, catalog_version="c2", catalogs=catalogs, permission_answer=permission_answer)
    seen = []
    if succeeds:
        monkeypatch.setitem(type(instance).project_agent_launch_approve.__globals__, "_keep_project_account_no",
                            lambda *_: asyncio.sleep(0))
        payload = {**payload, "succeeds": succeeds}
        instance.pg_pool = object()
        monkeypatch.setitem(type(instance).project_agent_launch_approve.__globals__, "card_succession_store",
                            lambda *_: "claims")

    async def approve_succeeding(request, *, claims, proof_access_id, predecessor_access_id, **launch):
        assert (claims, proof_access_id, predecessor_access_id) == ("claims", *succeeds.values())
        return await routes.approve_board_launch_device(request, **launch)

    async def approve(request, *, catalog_version, within=None, **fields):
        seen.append({"catalog_version": catalog_version, "within": within, "owner": fields["owner"]})
        return JSONResponse({"ok": True, "state": "approved"})

    async def approve_before(request, *, catalog_version, **fields):
        seen.append({"catalog_version": catalog_version, "owner": fields["owner"]})
        return JSONResponse({"ok": True, "state": "approved"})

    monkeypatch.setattr(routes, "approve_board_launch_device", approve if knows_within else approve_before)
    monkeypatch.setattr(routes, "approve_succeeding_device", approve_succeeding, raising=False)
    with bind_peer_caller_bundle_id("problem-board@1-0"):
        answer = asyncio.run(instance.project_agent_launch_approve(data=payload))
    return answer, seen


_WIDER = ("worker.publish", "project.agent.control", "assignment.assign")


def test_a_new_right_stops_no_start_and_is_not_given(monkeypatch):
    catalogs = {"c1": _board_catalog(), "c2": _board_catalog(operations=_WIDER)}
    answer, seen = _approve_seen(monkeypatch, catalogs=catalogs)
    assert answer == {"ok": True, "state": "approved"}
    assert seen == [{
        "catalog_version": "c2", "owner": {"user_id": "owner", "permissions": ["work:relay"]},
        "within": {"resource_operations": {"problem_board": ["project.agent.control", "worker.publish"]},
                   "resource_grants": {"problem_board": ["work:relay"]}, "named_service_operations": {}},
    }]


def test_a_new_right_stops_no_succession_and_is_not_given(monkeypatch):
    """The agent that takes over is held to both: what was approved, and the Card it takes over from."""
    catalogs = {"c1": _board_catalog(), "c2": _board_catalog(operations=_WIDER)}
    answer, seen = _approve_seen(
        monkeypatch, catalogs=catalogs, succeeds={"proof_access_id": "card-new", "predecessor_access_id": "card-old"})
    assert answer == {"ok": True, "state": "approved"}
    assert seen[0]["within"]["resource_operations"] == {"problem_board": ["project.agent.control", "worker.publish"]}


def test_a_removed_right_stops_no_start(monkeypatch):
    catalogs = {"c1": _board_catalog(), "c2": _board_catalog(operations=("worker.publish",))}
    answer, seen = _approve_seen(monkeypatch, catalogs=catalogs)
    assert answer["ok"] is True
    assert seen[0]["within"]["resource_operations"] == {"problem_board": ["worker.publish"]}


def test_a_reworded_right_stops_no_start_and_sets_no_limit(monkeypatch):
    catalogs = {"c1": _board_catalog(), "c2": _board_catalog(description="Reworded")}
    answer, seen = _approve_seen(monkeypatch, catalogs=catalogs)
    assert answer["ok"] is True and seen[0]["within"] is None and seen[0]["catalog_version"] == "c2"


def test_a_platform_that_cannot_keep_the_limit_is_not_asked(monkeypatch):
    """This app can be reloaded before the platform under it: it then refuses, and never gives the wider profile."""
    catalogs = {"c1": _board_catalog(), "c2": _board_catalog(operations=_WIDER)}
    answer, seen = _approve_seen(monkeypatch, catalogs=catalogs, knows_within=False)
    assert (answer["error"], answer["status"], seen) == ("consent_catalog_changed", 409, [])
    assert answer["change"]["operations"] == {"added": ["assignment.assign"], "removed": []}
    assert (answer["saved_catalog_version"], answer["active_catalog_version"]) == ("c1", "c2")


def test_a_saved_version_that_is_gone_or_nothing_left_refuses(monkeypatch):
    answer, seen = _approve_seen(monkeypatch, catalogs={"c2": _board_catalog()})
    assert (answer["error"], answer["change"], seen) == ("consent_catalog_changed", {"reason": "baseline_missing"}, [])
    catalogs = {"c1": _board_catalog(), "c2": _board_catalog(operations=("assignment.assign",))}
    answer, seen = _approve_seen(monkeypatch, catalogs=catalogs)
    assert (answer["error"], seen) == ("consent_catalog_changed", [])


def test_a_consent_withdrawn_before_the_decision_refuses_whatever_the_catalog(monkeypatch):
    catalogs = {"c1": _board_catalog(), "c2": _board_catalog(operations=_WIDER)}
    withdrawn = {"ok": False, "error": "agent_launch_consent_required", "status": 403}
    answer, seen = _approve_seen(monkeypatch, catalogs=catalogs, permission_answer=withdrawn)
    assert (answer, seen) == (withdrawn, [])


def test_the_carrier_carries_the_serving_process_app(monkeypatch):
    """The carrier's ``request.app`` is the app of the process it runs in.

    What chat-proc installed on its app (here the serving readers) is what the
    approve reads, so nothing is built for the carrier.
    """
    import sys
    from starlette.datastructures import State
    from kdcube_ai_app.apps.chat.sdk.infra.bundle_operations import bind_peer_caller_bundle_id
    from kdcube_ai_app.apps.chat.sdk.integrations.connection_hub.delegated_credentials import serving

    class Catalog:
        async def resolve_active(self):
            return SimpleNamespace(version="c1")

    state = State()
    setattr(state, serving.SERVING_RESOLVERS_ATTR, serving.DelegatedServingResolvers(catalog=Catalog(), cards=None))
    app = SimpleNamespace(state=state)
    monkeypatch.setitem(sys.modules, "kdcube_ai_app.apps.chat.proc.web_app", SimpleNamespace(app=app))

    instance, payload, built = _in_process_launch_setup(monkeypatch, catalog_version="c9")
    seen = []
    original = instance._launch_peer_request

    def carrier(request):
        made = original(request)
        seen.append(made.app)
        return made

    instance._launch_peer_request = carrier
    with bind_peer_caller_bundle_id("problem-board@1-0"):
        answer = asyncio.run(instance.project_agent_launch_approve(data=payload))
    assert seen == [app]
    assert answer == {"ok": False, "error": "oauth_device_decision_unavailable", "status": 409}
    assert built == []


def test_delegated_approve_in_process_refuses_a_changed_catalog(monkeypatch):
    from kdcube_ai_app.apps.chat.sdk.infra.bundle_operations import bind_peer_caller_bundle_id

    instance, payload, _built = _in_process_launch_setup(monkeypatch, catalog_version="c2")
    with bind_peer_caller_bundle_id("problem-board@1-0"):
        answer = asyncio.run(instance.project_agent_launch_approve(data=payload))
    assert (answer["ok"], answer["error"], answer["status"]) == (False, "consent_catalog_changed", 409)
    assert answer["change"] == {"reason": "baseline_missing"}


def test_the_operations_pass_the_person_and_the_body_to_the_project_path(monkeypatch):
    module = _entrypoint_module()
    calls = []

    class Access:
        async def get(self, user, **kwargs):
            calls.append(("get", user, kwargs))
            return {"ok": True}

        async def update(self, user, **kwargs):
            calls.append(("update", user, kwargs))
            return {"ok": True}

        async def apply_profile(self, user, **kwargs):
            calls.append(("apply_profile", user, kwargs))
            return {"ok": True}

    async def access(_self, _request):
        return Access()

    monkeypatch.setattr(module.ConnectionHubEntrypoint, "_project_agent_card_access", access)
    monkeypatch.setattr(module, "_platform_user_payload", lambda *a, **kw: {"user_id": "second-admin"})
    monkeypatch.setattr(module, "_audit_request_id", lambda _request: "req-1")
    instance = module.ConnectionHubEntrypoint.__new__(module.ConnectionHubEntrypoint)
    base = {"access_id": " aut_a ", "project_ref": "work:project:one"}

    asyncio.run(module.ConnectionHubEntrypoint.project_agent_card_get(instance, data=base))
    asyncio.run(module.ConnectionHubEntrypoint.project_agent_card_update(
        instance, data={**base, "resource_grants": {"problem_board": ["work:relay"]}, "expected_card_revision": 4}))
    asyncio.run(module.ConnectionHubEntrypoint.project_agent_card_apply_profile(
        instance, data={**base, "profile": "coordinator", "expected_card_revision": 5}))

    assert [name for name, *_ in calls] == ["get", "update", "apply_profile"]
    assert all(user == {"user_id": "second-admin"} for _, user, _ in calls)
    assert calls[0][2] == {"access_id": "aut_a", "project_ref": "work:project:one"}
    assert calls[1][2]["resource_grants"] == {"problem_board": ["work:relay"]}
    assert calls[1][2]["expected_card_revision"] == 4 and calls[1][2]["request_id"] == "req-1"
    assert calls[2][2]["profile"] == "coordinator" and calls[2][2]["expected_card_revision"] == 5



def test_an_accept_only_agent_update_keeps_the_omitted_selection_omitted(monkeypatch):
    """An acceptance alone forwards no selection; an explicit empty one is still sent."""
    module = _entrypoint_module()
    calls = []

    class Access:
        async def update(self, user, **kwargs):
            calls.append(kwargs)
            return {"ok": True}

    async def access(_self, _request):
        return Access()

    monkeypatch.setattr(module.ConnectionHubEntrypoint, "_project_agent_card_access", access)
    monkeypatch.setattr(module, "_platform_user_payload", lambda *a, **kw: {"user_id": "second-admin"})
    monkeypatch.setattr(module, "_audit_request_id", lambda _request: "req-1")
    instance = module.ConnectionHubEntrypoint.__new__(module.ConnectionHubEntrypoint)
    base = {"access_id": "aut_a", "project_ref": "work:project:one", "expected_card_revision": 4}
    asyncio.run(module.ConnectionHubEntrypoint.project_agent_card_update(
        instance, data={**base, "accepted_operations": {"problem_board": ["worker.restore"]}}))
    asyncio.run(module.ConnectionHubEntrypoint.project_agent_card_update(
        instance, data={**base, "resource_grants": {}}))
    assert calls[0]["resource_grants"] is None
    assert calls[0]["accepted_operations"] == {"problem_board": ["worker.restore"]}
    assert calls[1]["resource_grants"] == {}

def test_a_decision_needs_its_owner():
    assert AgentCardDecision.from_mapping({"allowed": False}).allowed is False


SHARE_OPERATIONS = ("agent_card_share", "agent_card_unshare", "agent_card_shares")


def test_the_share_operations_are_posts_and_only_the_read_is_csrf_exempt():
    module = _entrypoint_module()
    for alias in (*SHARE_OPERATIONS, "agent_card_shared_with_me"):
        method = getattr(getattr(module.ConnectionHubEntrypoint, alias), "__bundle_api_method__")
        assert method.alias == alias and method.http_method == "POST"
    assert set(SHARE_OPERATIONS) <= module.CSRF_PROTECTED_OPERATION_ALIASES
    assert "agent_card_shared_with_me" in module.CSRF_EXEMPT_POST_OPERATION_ALIASES
    assert "agent_card_shared_with_me" not in module.CSRF_PROTECTED_OPERATION_ALIASES


def test_the_share_operations_pass_the_person_and_fail_closed_without_storage(monkeypatch):
    module = _entrypoint_module()
    calls = []

    class Shares:
        async def share(self, user, **kwargs):
            calls.append(("share", user, kwargs))
            return {"ok": True}

        async def unshare(self, user, **kwargs):
            calls.append(("unshare", user, kwargs))
            return {"ok": True}

        async def shares(self, user, **kwargs):
            calls.append(("shares", user, kwargs))
            return {"ok": True}

        async def shared_with_me(self, user):
            calls.append(("shared_with_me", user, {}))
            return {"ok": True}

    monkeypatch.setattr(module, "_platform_user_payload", lambda *a, **kw: {"user_id": "owner-one"})
    instance = module.ConnectionHubEntrypoint.__new__(module.ConnectionHubEntrypoint)
    monkeypatch.setattr(module.ConnectionHubEntrypoint, "_agent_card_shares", lambda _self: Shares())
    E = module.ConnectionHubEntrypoint
    asyncio.run(E.agent_card_share(instance, data={"access_id": " aut_a ", "grantee_subject": "ada", "level": "edit"}))
    asyncio.run(E.agent_card_unshare(instance, data={"access_id": "aut_a", "grantee_subject": "ada"}))
    asyncio.run(E.agent_card_shares(instance, data={"access_id": "aut_a"}))
    asyncio.run(E.agent_card_shared_with_me(instance, data={}))
    assert [name for name, *_ in calls] == ["share", "unshare", "shares", "shared_with_me"]
    assert calls[0][2] == {"access_id": "aut_a", "grantee_subject": "ada", "level": "edit"}
    assert all(user == {"user_id": "owner-one"} for _, user, _ in calls)

    monkeypatch.setattr(module.ConnectionHubEntrypoint, "_agent_card_shares", lambda _self: None)
    down = asyncio.run(E.agent_card_shared_with_me(instance, data={}))
    assert down["ok"] is False and down["error"] == "agent_card_shares_unavailable"


def test_the_owners_no_goes_over_also_where_an_agent_is_replaced_in_one_project(monkeypatch):
    """Such an agent starts like any new one, without ``succeeds``: the board only names the Card it replaces."""
    from kdcube_ai_app.apps.chat.sdk.infra.bundle_operations import bind_peer_caller_bundle_id
    from kdcube_ai_app.apps.chat.sdk.integrations.connection_hub.delegated_credentials.oauth.http import device, routes
    from starlette.responses import JSONResponse

    instance, payload, _built = _in_process_launch_setup(monkeypatch, catalog_version="c1")
    scope = type(instance).project_agent_launch_approve.__globals__
    steps, held, code = [], {"card-old": SimpleNamespace(card="the old Card")}, {"status": "found"}

    class Device:
        async def read_user_code(self, user_code, *, attempt_key):
            assert user_code == payload["user_code"]
            return SimpleNamespace(status=code["status"], request={"client_id": "client-new"} if code["status"] == "found" else None)

    class Service:
        async def held_card(self, *, grantor_subject, access_id):
            assert grantor_subject == payload["owner_subject"]   # never another person's Card
            return held.get(access_id)

    class Switch:
        said = True

        async def said_no(self, *, owner):
            return self.said

        async def keep_no(self, **word):
            steps.append(word)

    async def service(_entrypoint, _request):
        return Service()

    async def approve_device(request, **decision):
        steps.append("approved")
        return JSONResponse({"ok": True})

    monkeypatch.setattr(device, "get_device_grant_store", lambda _request: Device())
    monkeypatch.setattr(routes, "approve_board_launch_device", approve_device)
    monkeypatch.setitem(scope, "_automation_access_service", service)
    monkeypatch.setitem(scope, "_project_account_switch", lambda _entrypoint: Switch())

    def approve(**changes):
        steps.clear()
        with bind_peer_caller_bundle_id(instance.bundle_props["project_membership"]["provider"]["bundle_id"]):
            return asyncio.run(instance.project_agent_launch_approve(data={**payload, **changes}))

    owner = payload["owner_subject"]
    assert approve(replaces_access_id="card-old")["ok"] is True
    assert steps == [{"owner": owner, "earlier": "the old Card", "client_id": "client-new"}, "approved"]
    assert approve(replaces_access_id="card-gone")["ok"] is True
    assert steps == [{"owner": owner, "earlier": None, "client_id": "client-new"}, "approved"]
    assert approve()["ok"] is True and steps == ["approved"]   # a board that names none: as before
    code["status"] = "not_found"   # the repeated call of one that was decided
    assert approve(replaces_access_id="card-old")["ok"] is True and steps == ["approved"]
    code["status"] = "rate_limited"
    assert approve(replaces_access_id="card-old")["status"] == 503 and steps == []
    Switch.said = False   # who never said no: nothing else is read, so nothing of it can stop a replacement
    assert approve(replaces_access_id="card-old")["ok"] is True and steps == ["approved"]
    assert approve(replaces_access_id=7)["status"] == 400 and steps == []
