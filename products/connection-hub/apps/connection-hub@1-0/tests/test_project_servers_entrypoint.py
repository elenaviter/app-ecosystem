"""How the app puts the loan of an outside MCP server together, and that removing a server ends its loans first."""

from __future__ import annotations

import asyncio
from pathlib import Path
from types import SimpleNamespace

import pytest

from kdcube_ai_app.apps.chat.sdk.runtime.dynamic_module_loader import load_dynamic_module_for_path

_name, module = load_dynamic_module_for_path(Path(__file__).resolve().parents[1] / "entrypoint.py")
LIBRARY = "work:project:library"
ON = {"project_servers": {"enabled": True, "own_hosts": ["hub.example"]},
      "project_accounts": {"enabled": True},
      "remote_mcp": {"outbound": {"allow_http": True, "allowed_hosts": ["inner.example"]}}}


OPERATIONS = ("open", "read", "shared", "mine", "uses", "trace", "question", "answer", "lower", "end", "describe", "write_to",
              "used_before")


async def act(**_):
    return {"ok": True}


@pytest.fixture
def app(monkeypatch, tmp_path):
    entrypoint = SimpleNamespace(pg_pool=object(), redis=object(), connections=ON, bundle_storage_root=lambda: tmp_path)
    monkeypatch.setattr(module, "_connections_config", lambda one: one.connections)
    monkeypatch.setattr(module, "_runtime_tenant_project", lambda _: ("tenant", "project"))
    return entrypoint


def test_it_is_put_together_only_when_every_setting_is_there(app):
    assert module._project_servers_for_people(app) is not None
    assert module._project_server_tools(app)._door._counts_for(LIBRARY)
    assert module._project_server_tools(app)._door._from_here is False
    app.connections = {**ON, "project_servers": {**ON["project_servers"], "all_calls_from_here": True}}
    assert module._project_server_tools(app)._door._from_here is True   # read anew for each request
    for missing in ("enabled", "own_hosts"):
        app.connections = {**ON, "project_servers": {**ON["project_servers"], missing: None}}
        assert module._project_server_tools(app) is None
    app.connections = {**ON, "project_accounts": {}}
    assert module._project_server_tools(app) is None   # an agent's owner would have no switch to take it out


def test_a_request_gives_an_access_that_may_be_kept_only_after_the_start_accepted_it(app, monkeypatch):
    """This object never started anything, as with every request."""
    publisher = object()
    monkeypatch.setattr(module, "_application_rights_core", lambda _: (publisher, object))
    monkeypatch.setattr(module, "_ACCEPTED_ISSUANCE", {("tenant", "another"): object()})
    door = module._project_server_tools(app)._door
    assert (door._issuance, door._rights_publisher) == (None, None)
    accepted = module.application_rights.IssuanceSettings(1, True, False)
    module._ACCEPTED_ISSUANCE[("tenant", "project")] = accepted
    door = module._project_server_tools(app)._door
    assert (door._issuance, door._rights_publisher) == (accepted, publisher)


@pytest.mark.parametrize("caller", [
    {"authority": {"authority_id": "delegated_client", "grantor_user_id": "ana"}},
    {"authority": {"authority_id": "kdcube.platform", "delegated_card_binding": {"access_id": "agent"}}},
    {"authority": {"authority_id": "kdcube.platform", "delegate_identity": "agent"}},
    {"username": "integration:dcr-x:ana"}, {"user_type": "anonymous"}, {}])
def test_an_agents_card_is_never_taken_for_its_person_at_any_of_these_operations(app, monkeypatch, caller):
    """The Card of ana's agent carries her id. It can neither open, read nor answer a question, nor change what she allowed."""
    names = [name for name in vars(module.ConnectionHubEntrypoint)
             if name.startswith(("project_server_loan", "project_server_question", "project_server_project", "project_server_project", "project_account_loan", "project_account_question"))]
    assert len(names) == 21 and "project_server_question_answer" in names
    reached = []

    async def answered(act):
        act.close()
        reached.append(True)
        return {"ok": True}
    monkeypatch.setattr(module.project_accounts, "answered", answered)
    monkeypatch.setattr(module, "_project_accounts_for_people", lambda _: SimpleNamespace(**{name: act for name in OPERATIONS}))
    monkeypatch.setattr(module, "_project_servers_for_people", lambda _: SimpleNamespace(**{name: act for name in OPERATIONS}))
    hub = module.ConnectionHubEntrypoint.__new__(module.ConnectionHubEntrypoint)
    hub.pg_pool, hub.redis, hub.connections = object(), object(), ON
    hub.comm_context = SimpleNamespace(routing=SimpleNamespace(session_id="s"), user=SimpleNamespace(
        user_id="ana", username=caller.get("username", "ana"), user_type=caller.get("user_type", "registered"),
        identity_authority=caller.get("authority", {})))
    for name in names:
        said = asyncio.run(getattr(hub, name)(data={"question": "q", "allow": True, "project_ref": LIBRARY, "loan_id": "one"}))
        assert said["ok"] is (not caller), (name, said)
    assert len(reached) == (0 if caller else len(names))


def test_while_servers_are_off_a_person_still_finds_and_takes_back_what_they_allowed(app, monkeypatch):
    async def listed(**_):
        return {"ok": True, "checked": True, "loans": [{"loan_id": "one"}]}

    async def nothing(*_):
        return None
    people = SimpleNamespace(**{**{name: act for name in OPERATIONS}, "mine": listed})
    monkeypatch.setattr(module, "_project_servers_for_people", lambda _: people)
    monkeypatch.setattr(module, "_protected_lifecycle_actor", lambda _: "ana")
    monkeypatch.setattr(module, "_end_links_left_behind", nothing)
    hub = module.ConnectionHubEntrypoint.__new__(module.ConnectionHubEntrypoint)
    hub.pg_pool, hub.redis, hub.connections = object(), object(), {}
    do = lambda name: asyncio.run(getattr(hub, f"project_server_{name}")(data={"project_ref": LIBRARY, "loan_id": "one"}))
    mine = do("loans_mine")   # an application that asks here whether servers are on still hears "off", and the list with it
    assert (mine["ok"], mine["error"], mine["loans"]) == (False, "project_servers_off", [{"loan_id": "one"}])
    assert do("loan_lower")["ok"] and do("loan_end")["ok"]
    for name in ("loan_open", "loans_read", "loans_shared", "loan_uses", "question_read", "question_answer", "loan_describe"):
        assert do(name)["error"] == "project_servers_off"
    hub.connections = ON
    assert do("loans_mine")["ok"] is True


def test_an_agent_gets_the_name_its_lender_gave_the_service(app, monkeypatch):
    class Names:
        async def of(self, owner):
            return {"https://notes.example/mcp": "Notes"} if owner == "ana" else {}
    monkeypatch.setattr(module, "_service_names", lambda _: Names())
    named = module._project_server_tools(app)._door._service_name
    assert [asyncio.run(named(*asked)) for asked in (
        ("ana", "https://NOTES.example/mcp/"), ("ana", "https://other.example/mcp"), ("ben", "https://notes.example/mcp"))] == ["Notes", "", ""]


def test_the_question_names_the_service_beside_the_account(app, monkeypatch):
    class Servers:
        async def question(self, *, owner, session, name):
            return {"ok": True, "server": {"name": "Company", "endpoint": "https://NOTES.example/mcp/", "known_as": "https://NOTES.example/mcp/"}}

    class Names:
        async def of(self, owner):
            if owner == "cleo":
                raise OSError("away")
            return {"https://notes.example/mcp": "Notes"} if owner == "ana" else {}
    monkeypatch.setattr(module, "_service_names", lambda _: Names())
    monkeypatch.setattr(module, "_browser_session", lambda _: "session")
    read = next(vars(one)["project_server_question_read"] for one in vars(module).values()
                if isinstance(one, type) and "project_server_question_read" in vars(one))

    def service(owner):
        app._project_servers = lambda act: act(Servers(), owner)
        return asyncio.run(read(app, {"question": "q"}))["server"]["service"]
    assert [service(owner) for owner in ("ana", "ben", "cleo")] == ["Notes", "", ""]


def test_a_lent_server_is_never_reached_by_what_is_allowed_for_ones_own(app):
    async def refused(service, address):
        with pytest.raises(Exception) as failure:
            await service._endpoint_policy.validate(address)
        return failure.value
    lent = module._lent_servers(app)
    asyncio.run(refused(lent, "http://inner.example/mcp"))
    asyncio.run(refused(lent, "https://127.0.0.1/mcp"))


def test_a_server_is_removed_only_after_its_loans_ended(app, monkeypatch):
    order, broken, heard, said = [], [], [], [""]

    class Loans:
        async def open_of_lender(self, _owner):
            return [{"project_ref": where, "own_agents": own, "connector_id": name} for where, own, name in
                    ((LIBRARY, False, "mcp_1"), ("work:project:choir", True, "mcp_1"), ("work:project:garden", False, "mcp_2"))]

        async def end_server(self, **what):
            if broken:
                raise ConnectionError("db.example")
            order.append(("loans", what))

    class Servers:
        async def remove(self, **what):
            order.append(("server", what["connector_id"]))
            return SimpleNamespace(endpoint="https://notes.example/mcp", address_missing=False, to_public_dict=lambda: {}), said[0]
    monkeypatch.setattr(module, "_platform_user_id", lambda *_a, **_k: "ana")
    monkeypatch.setattr(module, "_project_server_loans", lambda _: Loans())
    monkeypatch.setattr(module, "_remote_mcp_service", lambda _: Servers())

    async def changed(*what):
        heard.append(what)
    monkeypatch.setattr(module, "_project_account_lender", lambda _: SimpleNamespace(changed=changed))
    app.connections = {}   # also while lending is switched off

    def remove():
        return asyncio.run(module.ConnectionHubEntrypoint.remote_mcp_connector_delete(
            app, data={"connector_id": "mcp_1", "expected_revision": 1}))
    assert remove()["error"] == "project_use_not_ended"   # what it lent can't be read: nothing is removed yet
    assert [what for what, _ in order] == ["loans"]
    order.clear(), heard.clear()

    async def end_of_account(*about):
        order.append(("apps", about))
    monkeypatch.setattr(module, "_lent_apps", lambda _: SimpleNamespace(end_of_account=end_of_account))
    gone = remove()
    assert gone["removed"] is True and "provider_access" not in gone
    assert order == [("loans", {"lender_subject": "ana", "connector_id": "mcp_1", "ended_by": "ana"}),
                     ("apps", ("ana", "mcp_1")), ("server", "mcp_1")]
    assert sorted(heard) == [("work:project:choir", "ana", True), (LIBRARY, "ana", False)]   # running agents of just these
    said[0] = "not_confirmed"   # its service was asked to end the access, and it is gone here all the same
    gone = remove()
    assert (gone["removed"], gone["provider_access"]) == (True, "not_confirmed")
    order.clear(), heard.clear()
    broken.append(True)
    assert remove() == {"ok": False, "error": "project_use_not_ended", "status": 503, "retryable": True}
    assert order == [] and heard == []


def test_the_persons_own_list_says_which_server_refused_the_sign_in(app, monkeypatch):
    def server(name, sign_in):
        return SimpleNamespace(connector_id=name, endpoint=f"https://{name}.example/mcp", credential_mode="oauth", address_missing=False,
                               credential_ref=sign_in, to_public_dict=lambda: {"connector_id": name})
    servers = [server("refused", "now"), server("fine", "now"), server("signed-in-anew", "new"), server("not-lent", "now")]
    loans = [{"connector_id": one.connector_id, "incarnation": module.incarnation_of(one), "sign_in_refused_at": at}
             for one, at in ((servers[0], None), (servers[0], "since"), (servers[1], None), (server("signed-in-anew", "old"), "since"))]
    asked = []

    class Loans:
        async def open_of_lender(self, owner):
            asked.append(owner)
            if loans is None:
                raise ConnectionError("db.example")
            return loans

    class Servers:
        async def list(self, *, owner_subject):
            return servers
    monkeypatch.setattr(module, "_platform_user_id", lambda *_a, **_k: "ana")
    monkeypatch.setattr(module, "_project_server_loans", lambda _: Loans())
    monkeypatch.setattr(module, "_remote_mcp_service", lambda _: Servers())

    def refused():
        answer = asyncio.run(module.ConnectionHubEntrypoint.remote_mcp_connectors_list(app))
        assert answer["ok"] and len(answer["items"]) == 4
        return [one["connector_id"] for one in answer["items"] if one["sign_in_refused"]]
    assert refused() == ["refused"] and asked == ["ana"]
    loans = None
    assert refused() == [], "the list comes all the same"
    app.connections = {}
    assert refused() == [] and len(asked) == 2, "nothing is read while lending is off"
