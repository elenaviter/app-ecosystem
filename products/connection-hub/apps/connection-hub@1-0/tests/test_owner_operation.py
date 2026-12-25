"""The project host asks about one exact operation of an absent person's Cards, and hears apart when a Card can't be read."""

from __future__ import annotations

import asyncio
import sys
from pathlib import Path
from types import SimpleNamespace

import pytest

from kdcube_ai_app.apps.chat.sdk.infra import bundle_operations
from kdcube_ai_app.apps.chat.sdk.runtime.dynamic_module_loader import load_dynamic_module_for_path

_name, _entrypoint = load_dynamic_module_for_path(Path(__file__).resolve().parents[1] / "entrypoint.py")
service = sys.modules[_entrypoint.agent_launch_pool.__module__]
HOST = "projects-of-somebody@1-0"
LAUNCH = {"project_ref": "work:project:one", "owner_subject": "ana", "resource": "board", "required_grants": ["work:admin"],
          "machine": "studio", "runtime": "codex", "account_fingerprint": "f", "action": "run"}
ONE = {**{key: LAUNCH[key] for key in ("project_ref", "owner_subject", "resource", "required_grants")},
       "owner_operation": "project.role.manage"}
UNREADABLE = {"ok": True, "allowed": False, "reason": "my_card_unavailable", "retryable": True}
NO_EDGE = {"ok": False, "error": "project_identity_edge_unavailable", "retryable": True, "status": 503}


@pytest.fixture
def hub(monkeypatch):
    """The operation itself; ``answer`` is what the Cards say, ``asked`` what they were asked."""
    state = SimpleNamespace(answer={"ok": True, "allowed": True}, asked=[], lent=0, caller=HOST)
    hub_class = next(value for value in vars(_entrypoint).values()
                     if isinstance(value, type) and hasattr(value, "project_agent_launch_pool"))

    class Cards:
        async def project_operation_authorize(self, user, **asked):
            state.asked.append((user["user_id"], asked["operation"], asked["required_grants"]))
            if isinstance(state.answer, Exception):
                raise state.answer
            return state.answer

    class Lent:
        async def read(self, **_):
            state.lent += 1

    async def access(*_):
        return Cards()

    monkeypatch.setattr(_entrypoint, "_automation_access_service", access)
    monkeypatch.setattr(_entrypoint, "_runtime_tenant_project", lambda _self: ("t", "p"))
    monkeypatch.setattr(service, "launch_consent_store", lambda *_: Lent())
    monkeypatch.setattr(service, "current_peer_caller_bundle_id", lambda: state.caller)
    instance = hub_class.__new__(hub_class)
    instance.bundle_props = {"project_membership": {
        "provider": {"bundle_id": HOST, "operation": "project_membership_resolve"}, "administrative_roles": ["owner"]}}
    monkeypatch.setattr(hub_class, "pg_pool", object(), raising=False)
    state.instance = instance
    state.ask = lambda data: asyncio.run(instance.project_agent_launch_authorize(data=dict(data)))
    return state


@pytest.mark.parametrize("allowed", [True, False])
def test_the_exact_operation_is_asked_and_answered(hub, allowed):
    hub.answer = {"ok": True, "allowed": allowed, "retryable": False}
    assert hub.ask(ONE) == {"ok": True, "owner_operation": "project.role.manage", "allowed": allowed}
    assert hub.asked == [("ana", "project.role.manage", ["work:admin"])]
    assert hub.lent == 0, "what the person lent for launches has nothing to do with it"


@pytest.mark.parametrize("answer", [UNREADABLE, NO_EDGE, RuntimeError("down")])
@pytest.mark.parametrize("question", [ONE, LAUNCH])
def test_a_card_that_cannot_be_read_is_neither_yes_nor_no(hub, question, answer):
    hub.answer = answer
    assert hub.ask(question) == {"ok": False, "error": "agent_launch_consent_unavailable", "status": 503}


def test_a_launch_is_asked_as_before(hub):
    assert hub.ask(LAUNCH)["error"] == "agent_launch_consent_required"
    assert hub.asked == [("ana", "project.link_worker", ["work:admin"])] and hub.lent == 1
    hub.answer = {"ok": True, "allowed": False, "retryable": False}
    assert hub.ask(LAUNCH) == {"ok": False, "error": "agent_launch_consent_owner_card_required", "status": 403}
    assert hub.lent == 1


@pytest.mark.parametrize("wrong", [{"owner_operation": ""}, {"owner_operation": None}, {"owner_operation": ["x"]},
                                   {"owner_operation": "x" * 513}, {"owner_subject": ""}, {"project_ref": None},
                                   {"required_grants": None}, {"required_grants": [""]}])
def test_an_unclear_question_reads_no_card(hub, wrong):
    """An empty operation too: it never falls back to the question of a launch."""
    assert hub.ask({**LAUNCH, **ONE, **wrong})["error"] == "agent_launch_consent_request_invalid"
    assert hub.asked == []


@pytest.mark.parametrize("caller", ["", None, "another-app@1-0"])
def test_only_the_project_host_may_ask(hub, caller):
    hub.caller = caller
    assert hub.ask(ONE)["error"] == "agent_launch_consent_project_host_required"
    assert hub.asked == []


@pytest.mark.parametrize("answer,error,status", [
    (UNREADABLE, "agent_launch_consent_unavailable", 503),
    ({"ok": True, "allowed": False, "retryable": False}, "agent_launch_consent_owner_card_required", 403)])
def test_a_person_who_approves_a_device_hears_the_same_difference(hub, monkeypatch, answer, error, status):
    async def nothing(*_):
        return None

    hub.answer = answer
    monkeypatch.setattr(bundle_operations, "current_peer_caller_bundle_id", lambda: HOST)
    monkeypatch.setattr(_entrypoint, "_bind_delegated_client_request_config", nothing)
    monkeypatch.setattr(_entrypoint, "_protected_lifecycle_actor", lambda _self: "ana")
    monkeypatch.setattr(type(hub.instance), "_launch_peer_request", lambda _self, request: request)
    monkeypatch.setattr(type(hub.instance), "_bind_launch_serving_resolvers", nothing)
    refused = asyncio.run(hub.instance.project_agent_launch_approve(data={
        **LAUNCH, "runtime_session_id": "s", "run_request_id": "r", "user_code": "c", "actor_principal": "user:ana"}))
    assert (refused["error"], refused["status"]) == (error, status)
    assert hub.asked == [("ana", "project.link_worker", ["work:admin"])]
