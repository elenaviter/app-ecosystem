"""W2642: a person allows the coordinator to hand its role over. Only who may move the role can allow it."""

from __future__ import annotations

import asyncio
import importlib.util
import sys
from pathlib import Path
from types import SimpleNamespace

import pytest

from kdcube_ai_app.apps.chat.sdk.runtime.dynamic_module_loader import load_dynamic_module_for_path

BUNDLE_ROOT = Path(__file__).resolve().parents[1]
_name, _entrypoint = load_dynamic_module_for_path(BUNDLE_ROOT / "entrypoint.py")
service = sys.modules[_entrypoint.agent_launch_pool.__module__]

BOARD, PROJECT = "problem-board@1-0", "work:project:one"
# A consent saved before this option existed.
SCOPE = {"machines": ["studio"], "accounts": [{"runtime": "codex", "account": "ana@example.test"}],
         "actions": ["run", "approve", "link"], "capacity": 2, "expires_at": None}
WITH_IT = {**SCOPE, "actions": ["run", "hand_over"]}


@pytest.fixture
def hub(monkeypatch):
    """The consent operations over one saved scope; ``host`` is what the project host answers of this person."""
    state = SimpleNamespace(scope=None, saves=0, host={"may_hand_over": True})

    class Store:
        async def read(self, **_):
            return None if state.saves == 0 else {
                "grant_id": f"g{state.saves}", "revision": state.saves, "version": "v", "scope": state.scope}

        async def save(self, *, scope, **_):
            state.scope, state.saves = scope and scope.to_dict(), state.saves + 1
            return await self.read()

    async def call(**_):
        return {"ok": True, "owner_subject": "ana", "resource": "board", "machines": [], **state.host}

    monkeypatch.setattr(service, "launch_consent_store", lambda *_: Store())
    monkeypatch.setattr(service, "project_membership_config", lambda _: SimpleNamespace(provider_bundle_id=BOARD))
    monkeypatch.setattr(service, "call_bundle_operation", call)
    monkeypatch.setattr(service, "normalize_bundle_operation_result", lambda _operation, answer: answer)
    monkeypatch.setattr(service, "current_peer_caller_bundle_id", lambda: BOARD)
    entrypoint = SimpleNamespace(pg_pool=object())

    async def profile(_resource):
        return {"ok": True, "catalog_version": "c1", "permissions": []}

    async def cards(*_):
        return True

    def consent(action, scope=None):
        return asyncio.run(service.agent_launch_consent(
            entrypoint, {"project_ref": PROJECT, "action": action, "scope": scope, "expected_revision": state.saves},
            owner="ana", tenant_project=("t", "p"), approval_profile=profile))

    def permits(action="hand_over", **changes):
        from connection_hub.delegated_credentials.agent_launch_consent import fingerprint_account
        return asyncio.run(service.agent_launch_permission(entrypoint, {
            "project_ref": PROJECT, "owner_subject": "ana", "machine": "studio", "runtime": "codex",
            "account_fingerprint": fingerprint_account("ana@example.test"), "action": action, "resource": "board",
            "required_grants": [], **changes}, tenant_project=("t", "p"), owner_cards=cards))

    return SimpleNamespace(state=state, consent=consent, permits=permits)


def test_ticked_allows_it_for_that_machine_and_account_only(hub):
    assert hub.consent("grant", WITH_IT)["ok"] is True
    assert hub.permits()["ok"] is True
    assert hub.permits(machine="laptop")["error"] == "agent_launch_consent_outside_scope"
    assert hub.permits(account_fingerprint="other")["error"] == "agent_launch_consent_outside_scope"


def test_a_consent_saved_before_does_not_include_it(hub):
    assert hub.consent("grant", SCOPE)["ok"] is True
    assert hub.permits("run")["ok"] is True
    assert hub.permits()["error"] == "agent_launch_consent_outside_scope"


def test_unticked_or_revoked_ends_it_at_once(hub):
    hub.consent("grant", WITH_IT)
    hub.consent("grant", SCOPE)
    assert hub.permits()["error"] == "agent_launch_consent_outside_scope"
    hub.consent("grant", WITH_IT)
    hub.consent("revoke")
    assert hub.permits()["error"] == "agent_launch_consent_required"


@pytest.mark.parametrize("host", [{}, {"may_hand_over": False}, {"may_hand_over": "yes"}])
def test_only_who_may_move_the_role_can_allow_it(hub, host):
    """A host that says nothing (one from before this option) is a no; the person's other choices still save."""
    hub.state.host = host
    assert hub.consent("read")["may_hand_over"] is False
    refused = hub.consent("grant", WITH_IT)
    assert (refused["error"], refused["status"]) == ("agent_launch_consent_hand_over_not_allowed", 403)
    assert hub.state.saves == 0
    assert hub.consent("grant", SCOPE)["ok"] is True


def test_the_form_hears_that_this_person_may_allow_it(hub):
    assert hub.consent("read")["may_hand_over"] is True


@pytest.mark.parametrize("host, offered", [({"may_rotate_shared": True}, True), ({}, False), ({"may_rotate_shared": "yes"}, False)])
def test_replacing_a_shared_agent_is_offered_when_the_host_can_do_it(hub, monkeypatch, host, offered):
    hub.state.host = host
    assert hub.consent("read")["may_rotate_shared"] is offered
    monkeypatch.setattr(service, "card_succession_store", None)   # the package under the app is older
    assert hub.consent("read")["may_rotate_shared"] is False


def test_beside_a_package_from_before_it_the_app_loads_and_never_offers_it(hub, monkeypatch):
    """The app is reloaded alone at times; one that needed the newer package would leave nobody able to sign in."""
    spec = importlib.util.spec_from_file_location(service.__name__, service.__file__)
    alone = importlib.util.module_from_spec(spec)
    with monkeypatch.context() as before:
        before.delattr(service.consent_package, "HAND_OVER")
        spec.loader.exec_module(alone)
    assert alone.HAND_OVER == ""
    monkeypatch.setattr(service, "HAND_OVER", alone.HAND_OVER)
    assert hub.consent("read")["may_hand_over"] is False
    assert hub.consent("grant", SCOPE)["ok"] is True


def test_replacing_a_shared_agent_is_allowed_by_its_own_name_only(hub):
    """A permission for launches, today's included, doesn't cover it, and the hand-over one doesn't either."""
    hub.consent("grant", {**SCOPE, "actions": ["run", "approve", "link", "hand_over"]})
    assert hub.permits("approve")["ok"] is True
    assert hub.permits("rotate_shared")["error"] == "agent_launch_consent_outside_scope"
    hub.consent("grant", {**SCOPE, "actions": ["run", "rotate_shared"]})
    assert hub.permits("rotate_shared")["ok"] is True
    assert hub.permits("rotate_shared", machine="laptop")["error"] == "agent_launch_consent_outside_scope"
    assert hub.permits("approve")["error"] == "agent_launch_consent_outside_scope"
