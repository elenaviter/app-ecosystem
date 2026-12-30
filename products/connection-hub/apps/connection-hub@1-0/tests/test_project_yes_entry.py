# SPDX-License-Identifier: MIT
# Copyright (c) 2026 Elena Viter

"""Who gets through at `project_server_project_yes`: the real entry point, the real ProjectYes and the real way to the Control Card.
Made up are only the board's answer (who may change this Card) and the store of Cards."""
import asyncio
from types import SimpleNamespace

import pytest

from hub_services import hub_service
from test_project_servers_entrypoint import app, module  # noqa: F401
from test_waiting_calls_entrypoint import hub, module as module_
from test_project_yes import KITES, MAIL, NEW, NOW, OLD, OTHER, PROJECT, CARD
from connection_hub.delegated_credentials.project_control_card_access import ProjectControlCardAccess, ProjectControlCardDecision

import sys
yes = sys.modules[module_.ProjectYes.__module__]
ROLES = {"ana": "owner", "ben": "project_admin", "cem": "project_member"}   # dora belongs to no project
ASK = {"project_ref": PROJECT, "control_id": CARD, "service": KITES, "tools": ["fly"]}


class Board:
    """As the board answers: it takes the person from their own session, never from what was sent."""
    def __init__(self, who): self.who, self.asked = who, []

    async def authorize_project_control_card(self, *, control_id, project_ref, action, access_id=""):
        self.asked.append((self.who, action))
        via = ROLES.get(self.who, "")
        ok = bool(via) and (action == "read" or via in ("owner", "project_admin"))
        return ProjectControlCardDecision(allowed=ok, via=via if ok else "", reason="" if ok else "project_control_card_denied",
                                          grantor_subject="ana", control_id=control_id, project_ref=project_ref, action=action)


class Store:
    def __init__(self):
        self.given, self.saved = {"fly": OLD, "look": OTHER}, []
        self.operations, self.grants = {MAIL: ["fly", "look"]}, {MAIL: ["kites:fly", "kites:look"]}

    async def _offer_config(self, **_): return None

    async def control_card_get(self, _owner, **_):
        return {"ok": True, "authority": self, "access": {"card_revision": 7, "catalog_drift": {"current_version": "v1"}}}

    async def control_card_update(self, _owner, **asked):
        self.saved.append(asked); self.given.update({name: NOW[name][1] for name in asked["accepted_operations"][MAIL]})
        return {"ok": True}


@pytest.fixture
def ask(app, monkeypatch):  # noqa: F811
    monkeypatch.setattr(yes, "CardAuthority", SimpleNamespace(from_mapping=lambda one: SimpleNamespace(
        resource_operations=one.operations, resource_grants=one.grants, accepted_access={MAIL: one.given})))
    monkeypatch.setattr(module, "ServiceNames", lambda _: SimpleNamespace(at=lambda _s: KITES))

    async def secret(_): return "s" * 40
    async def kinds(): return [(KITES, MAIL, {n: o[0] for n, o in NOW.items()}, {n: o[1] for n, o in NOW.items()})]
    async def servers(*_): return SimpleNamespace(ticked_kinds=kinds)

    def lender(instance):
        async def uses(project_ref, owner, asked):
            assert project_ref == PROJECT and owner == instance.comm_context.user.user_id
            assert asked == [{"subject": owner, "service": KITES, "own_agents": True}]
            return [SimpleNamespace(chosen=not instance.shared_service)]
        return SimpleNamespace(uses=uses)

    monkeypatch.setattr(module, "_project_account_lender", lender)
    monkeypatch.setattr(module, "_delegated_to_kdcube_oauth_state_secret", secret)
    monkeypatch.setattr(module, "_platform_servers", servers)

    async def answer(*, renew, session, **asked):   # the question's yes: the project's part first, as the real one does
        if not session: raise yes.ProjectAccountRefused("project_account_requires_person")   # the real one: see take()
        if renew: await renew(PROJECT, KITES, True)
        return {"ok": True}

    async def mine(**_):
        return {"ok": True, "loans": []}

    async def end_links(*_):
        pass

    monkeypatch.setattr(module, "_project_servers_for_people", lambda _: SimpleNamespace(answer=answer, mine=mine))
    monkeypatch.setattr(module, "_end_links_left_behind", end_links)

    def do(who, caller=None, session="s", name="project_server_project_yes", *, shared=False, **more):
        store, board = Store(), Board(who)
        made = hub(caller or {}, session); made.comm_context.user.user_id = who
        made.bundle_props = {}
        made.shared_service = shared
        monkeypatch.setattr(module.ConnectionHubEntrypoint, 'comm', SimpleNamespace(user_id=who), raising=False)

        async def way(_request): return ProjectControlCardAccess(store, board)
        made._project_control_card_access = way
        said = asyncio.run(getattr(made, name)(data={**ASK, **more}))
        print(f"{name:34} {who:5} {str(caller or 'own browser')[:95]:95} session={session!r}: ok={said.get('ok')} "
              f"{said.get('error', '')} {said.get('status', '')} saved={len(store.saved)}")
        return said, store, board
    return do


WAYS = [("project_server_project_yes", {}), ("project_server_question_answer", {"question": "q", "allow": True, "project_tools": ["fly"]})]


@pytest.mark.parametrize("name, more", WAYS)
@pytest.mark.parametrize("caller, session", [
    ({"authority": {"authority_id": "delegated_client", "grantor_user_id": "ana"}}, "s"),
    ({"authority": {"authority_id": "kdcube.platform", "grantor_user_id": "ana"}}, "s"),
    ({"authority": {"authority_id": "kdcube.platform", "delegated_card_binding": {"access_id": "agent"}}}, "s"),
    ({"authority": {"authority_id": "kdcube.platform", "delegate_identity": "agent"}}, "s"),
    ({"username": "integration:dcr-x:ana"}, "s"), ({"user_type": "anonymous"}, "s"), ({}, "")])
def test_a_card_of_the_owner_and_nobody_without_a_browser_gets_through(ask, name, more, caller, session):
    said, store, board = ask("ana", caller, session, name, **more)
    assert (said["ok"], said["error"], said["status"]) == (False, "project_account_requires_person", 403)
    assert store.saved == [] and board.asked == [], "refused before the board is even asked"


@pytest.mark.parametrize("name, more", WAYS)
@pytest.mark.parametrize("who", ["cem", "dora"])
def test_who_is_no_owner_or_admin_is_refused_whatever_they_send(ask, name, more, who):
    for lie in ({}, {"owner": "ana", "user_id": "ana", "subject": "ana", "via": "owner", "can_edit": True, "user": {"user_id": "ana"}}):
        said, store, board = ask(who, name=name, **more, **lie)
        assert said["ok"] is False and store.saved == []
        assert said["error"] in ("project_account_owner_or_admin_required", "project_account_member_required")
        assert {one[0] for one in board.asked} == {who}


@pytest.mark.parametrize("name, more", WAYS)
@pytest.mark.parametrize("who", ["ana", "ben"])
def test_owner_and_admin_in_their_own_browser_get_through(ask, name, more, who):
    said, store, board = ask(who, name=name, **more)
    assert said["ok"] is True and len(store.saved) == 1 and store.saved[0]["accepted_operations"] == {MAIL: ["fly"]}
    assert store.saved[0]["_acting_user"]["user_id"] == who and (who, "write") in board.asked


def test_both_presses_need_the_browsers_token():
    assert {name for name, _ in WAYS} <= module.CSRF_PROTECTED_OPERATION_ALIASES


def test_another_apps_server_is_refused_there_and_at_the_older_function(ask):
    """The platform hands it the person and their session, and asks it for no token. So the operation itself refuses."""
    from kdcube_ai_app.apps.chat.sdk.infra.bundle_operations import bind_peer_caller_bundle_id
    older = {"resource_operations": {MAIL: ["fly", "look", "burn"]}, "accepted_operations": {MAIL: ["fly"]}, "expected_card_revision": 7}
    with bind_peer_caller_bundle_id("another-app"):
        said = [ask("ana"), ask("ana", name="project_server_question_answer", **WAYS[1][1]), ask("ana", name="project_control_card_update", **older)]
    for answer, store, board in said:
        assert answer == {"ok": False, "error": "person_press_required", "status": 403} and store.saved == [] and board.asked == []


@pytest.mark.parametrize("shared", [True, False])
@pytest.mark.parametrize("who", ["ana", "cem"])
def test_account_list_filters_the_project_approval_using_the_current_project_mode(ask, shared, who):
    said, store, _ = ask(who, name="project_server_loans_mine", shared=shared)

    assert said["ok"] is True and store.saved == []
    assert said["project_yes"] == ([] if shared else [
        {"service": KITES, "tools": [], "files": ["fly"], "may_renew": who == "ana"},
    ])


def test_the_standalone_allow_will_not_renew_a_hidden_shared_tool(ask):
    said, store, _ = ask("ana", shared=True, own_agents=True)
    assert said["ok"] is False and said["error"] == "project_server_tool_changed"
    assert store.saved == []
