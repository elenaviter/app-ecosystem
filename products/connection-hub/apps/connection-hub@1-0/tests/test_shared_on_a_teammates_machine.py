# SPDX-License-Identifier: MIT
# Copyright (c) 2026 Elena Viter

"""While ``shared_connectors_on_machines`` is on, a teammate's own machine calls every kind of added service that is shared with the
project: one permit for one call, nothing of it kept. Off: as before, no permit for any of them."""

import time
from types import SimpleNamespace

import pytest
from connection_hub.delegated_gateway.models import DelegatedGatewayError
from connection_hub.remote_mcp import AUTH_BEARER, AUTH_HEADER, AUTH_NONE, AUTH_OAUTH
from hub_services import hub_service
from test_always_at_an_added_service import TOOL
from test_call_permit import opened, reason, signed_in, world  # noqa: F401 - world is the fixture
from test_project_servers import go

EVERY = ["disconnect_discard_v1", "endless_access_v1", "every_connector_v1"]
KEEPS = [*EVERY, "keeps_access_v1"]
PLAIN = "https://notes.example/mcp"
SECRET = PLAIN + "?api_key=7f3a9c21d84e56b0a1c2"
KEY = {"credential_mode": AUTH_BEARER, "credential_value": "a-typed-in-key"}
KINDS = {   # the address, the sign-in, what the permit says of it
    "a typed key": (PLAIN, KEY, {"access_kind": "key", "headers": {"Authorization": "Bearer a-typed-in-key"}}),
    "a key in a header": (PLAIN, {"credential_mode": AUTH_HEADER, "credential_value": "a-typed-in-key", "credential_header": "X-Api-Key"},
                          {"access_kind": "key", "headers": {"X-Api-Key": "a-typed-in-key"}}),
    "no sign-in": (PLAIN, {"credential_mode": AUTH_NONE, "credential_value": ""}, {"access_kind": "none", "headers": {}}),
    "a sign-in without an end": (PLAIN, {"credential_mode": AUTH_OAUTH, "credential_value": signed_in(0)},
                                 {"headers": {"Authorization": "Bearer oauth-one"}}),
    "a key in the address": (SECRET, {"credential_mode": AUTH_NONE, "credential_value": ""}, {"access_kind": "none", "address_is_secret": True}),
}
every_kind = pytest.mark.parametrize("kind", KINDS)


class Allows(dict):
    """The project allows every service: for everybody in it (``project``) or for each person's own agents (``own``)."""

    def __init__(self, mode):
        super().__init__()
        self.mode = mode

    def get(self, _service, _other=None):
        return self.mode


async def gets_nothing(world, tool, arguments=None, *, why=""):
    """Refused before anything of the account is looked at: the agent has no such tool (any more)."""
    before = dict(world.kept_rows)
    with pytest.raises(DelegatedGatewayError, match=why):
        await world.ask(tool, arguments, call="d" * 20, capabilities=EVERY)
    return world.kept_rows == before and world.server.seen == []


async def shared(world, kind, *, on=True, always=(TOOL,), own_agents=False, person="ben"):
    """Ana shares her account with the project, and Ben's agent calls."""
    address, sign_in, _ = KINDS[kind]
    world.shared_connectors_on_machines, world.modes = on, Allows("own" if own_agents else "project")
    await world.lend(await world.add(endpoint=address, **sign_in), names=(TOOL, "search"), own_agents=own_agents, always=list(always))
    world.person = "ana" if own_agents else person
    tool = (await world.listed())[1][TOOL]
    world.person = person
    return tool


@every_kind
def test_a_teammates_machine_gets_one_permit_for_one_call(world, kind):
    async def body():
        tool = await shared(world, kind)
        assert (await world.listed())[0].gateway.machine_calls(tool.route), "the mark says what happens"
        permits = [opened(world.key, (await world.ask(tool, call=call * 20, capabilities=KEEPS)).structured_content["permit"]) for call in "cd"]
        for permit in permits:
            assert permit["version"] == 4 and permit["access_has_no_end"] is True and "stays" not in permit and "access_ends_at" not in permit
            assert {name: permit[name] for name in KINDS[kind][2]} == KINDS[kind][2] and permit["endpoint"] == KINDS[kind][0]
        assert permits[0]["id"] != permits[1]["id"] and len(world.kept_rows) == 2 and world.server.seen == []
    go(body())


@pytest.mark.parametrize("refuse", [False, True])
@every_kind
def test_with_the_setting_off_it_is_as_before(world, kind, refuse):
    async def body():
        world.refuse_without_machine = refuse
        tool = await shared(world, kind, on=False)
        assert (await world.listed())[0].gateway.machine_calls(tool.route) is refuse
        answer = await world.ask(tool, {"text": "hello"}, capabilities=EVERY)
        if refuse:
            assert reason(answer) == "project_server_owners_machine_only" and world.server.seen == []
        else:
            assert answer.structured_content == {"found": 2} and len(world.server.seen) == 1
        assert world.kept_rows == {}
    go(body())


@every_kind
def test_an_account_for_its_owners_own_agents_goes_to_no_teammate(world, kind):
    async def body():
        tool = await shared(world, kind, own_agents=True)
        assert await gets_nothing(world, tool, {"text": "hello"})
    go(body())


@every_kind
def test_after_the_sharing_ends_the_next_call_gets_no_permit(world, kind):
    async def body():
        tool = await shared(world, kind)
        assert (await world.ask(tool, capabilities=EVERY)).structured_content["permit"]
        [loan] = world.records.rows.values()
        loan["ended_at"] = "now"
        for arguments in (None, {"text": "hello"}):
            assert await gets_nothing(world, tool, arguments)
    go(body())


@every_kind
def test_an_account_its_owner_chose_the_server_for_goes_to_no_machine(world, kind):
    async def body():
        world.server_only = True
        tool = await shared(world, kind)
        assert not (await world.listed())[0].gateway.machine_calls(tool.route)
        answer = await world.ask(tool, {"text": "hello"}, capabilities=EVERY)
        assert "permit" not in (answer.structured_content or {}) and world.kept_rows == {}
    go(body())


@every_kind
def test_who_is_paused_or_whose_machine_is_not_known_gets_none(world, kind):
    async def body():
        world.refuse_without_machine = True
        tool = await shared(world, kind)
        world.said_key = ""   # so says the application of somebody taken off, too
        assert reason(await world.ask(tool, capabilities=EVERY)) == "project_server_machine_not_known"
        world.said_key, world.way_closed = "unused", True
        assert (await world.ask(tool, call="d" * 20, capabilities=EVERY)).is_error
        assert world.kept_rows == {} and world.server.seen == []
    go(body())


@pytest.mark.parametrize("words", [[], EVERY[:1], EVERY[2:], EVERY[:2]])
def test_a_typed_key_needs_all_three_words(world, words):
    async def body():
        tool = await shared(world, "a typed key")
        answer = await world.ask(tool, {"text": "hello"}, capabilities=words)
        assert answer.structured_content == {"found": 2} and world.kept_rows == {}
    go(body())


@every_kind
def test_an_agent_with_the_list_from_before_the_setting_goes_on_after_reading_it_anew(world, kind):
    async def body():
        old = await shared(world, kind, on=False)
        assert not (await world.listed())[0].gateway.machine_calls(old.route)
        world.shared_connectors_on_machines = world.refuse_without_machine = True
        answer = await world.ask(old, {"text": "hello"}, name=old.name)   # the old list has no mark, so its program asks for no permit
        assert reason(answer) == "project_server_machine_needs_update" and world.server.seen == [] and world.kept_rows == {}
        binding, tools = await world.listed()
        assert binding.gateway.machine_calls(tools[TOOL].route)
        assert opened(world.key, (await world.ask(tools[TOOL], capabilities=EVERY)).structured_content["permit"])["tool"] == TOOL
    go(body())


def test_once_asks_its_owner_and_their_yes_goes_to_the_teammates_machine(world):
    async def body():
        tool = await shared(world, "a typed key", always=())
        asked = await world.ask(tool, {"text": "hello"}, capabilities=EVERY)
        assert reason(asked) == "project_waits_for_owner" and world.kept_rows == {}
        name = asked.structured_content["waiting"]["id"]
        world.waiting.rows[name]["state"] = "approved"
        given = await world.ask(tool, {"text": "hello"}, waiting_id=name, capabilities=EVERY)
        assert opened(world.key, given.structured_content["permit"])["arguments"] == {"text": "hello"} and world.server.seen == []
    go(body())


ENDS = {"credential_mode": AUTH_OAUTH, "credential_value": signed_in(3000)}
SHARED = {**{name: kind[1] for name, kind in KINDS.items() if name != "a key in the address"}, "a sign-in with an end": ENDS}
NEW = {"a typed key": {**KEY, "credential_value": "typed-in-later"},
       "a key in a header": {**KINDS["a key in a header"][1], "credential_value": "typed-in-later"},
       "no sign-in": {**KEY, "credential_value": "typed-in-later"},
       "a sign-in without an end": {"credential_mode": AUTH_OAUTH, "credential_value": signed_in(0, access_token="typed-in-later")},
       "a sign-in with an end": {"credential_mode": AUTH_OAUTH, "credential_value": signed_in(3000, access_token="typed-in-later")}}


def while_it_is_decided(world, monkeypatch, happens, at):
    """``happens`` once, after the account was looked at: before the access is read (0), between its two reads (1), after them (2)."""
    use = hub_service("project_server_use")
    access, read = use.ProjectServerDoor._access, use.ProjectServerDoor._credential
    state = {"inside": False, "reads": 0, "done": False}

    async def now():
        if state["inside"] and not state["done"] and state["reads"] == at:
            state["done"] = True
            await happens()

    async def watched(self, *given, **more):
        state["inside"] = True
        await now()
        try:
            return await access(self, *given, **more)
        finally:
            state["inside"] = False

    async def credential(self, loan):
        got = await read(self, loan)
        if state["inside"]:
            state["reads"] += 1
            await now()
        return got
    monkeypatch.setattr(use.ProjectServerDoor, "_access", watched)
    monkeypatch.setattr(use.ProjectServerDoor, "_credential", credential)
    return state


async def lent(world, sign_in):
    world.shared_connectors_on_machines = world.refuse_without_machine = True
    world.modes = Allows("project")
    await world.lend(await world.add(**sign_in), names=(TOOL, "search"), own_agents=False, always=[TOOL])
    world.person = "ben"
    return (await world.listed())[1][TOOL]


@pytest.mark.parametrize("at", [0, 1, 2])
@pytest.mark.parametrize("kind", SHARED)
def test_what_the_owner_saves_while_a_teammates_call_is_decided_goes_to_nobody_else(world, monkeypatch, kind, at):
    async def body():
        tool = await lent(world, SHARED[kind])

        async def saves():
            await world.servers.replace_credential(owner_subject="ana", connector_id=world.connector.connector_id,
                                                   expected_revision=world.connector.revision, **NEW[kind])
        state = while_it_is_decided(world, monkeypatch, saves, at)
        answer = await world.ask(tool, {"text": "hello"}, capabilities=EVERY)
        permit = (answer.structured_content or {}).get("permit")
        assert permit is None, opened(world.key, permit)["headers"]
        assert state["done"] and reason(answer) == "project_server_unavailable" and answer.structured_content["retryable"] is True
        assert world.kept_rows == {} and world.server.seen == []
        assert await gets_nothing(world, tool, {"text": "hello"}, why="lender_must_allow_again")
    go(body())


@pytest.mark.parametrize("at", [0, 2])
@pytest.mark.parametrize("ends_in", [0, 3000])
def test_a_sign_in_renewed_meanwhile_is_still_the_shared_one(world, monkeypatch, ends_in, at):
    async def body():
        tool = await lent(world, {"credential_mode": AUTH_OAUTH, "credential_value": signed_in(ends_in)})

        async def renews():
            await world.servers._secret_store.set(owner_subject="ana", secret_ref=world.connector.credential_ref,
                                                  value=signed_in(ends_in, access_token="renewed"))
        state = while_it_is_decided(world, monkeypatch, renews, at)
        permit = opened(world.key, (await world.ask(tool, capabilities=EVERY)).structured_content["permit"])
        assert state["done"] and permit["headers"] == {"Authorization": "Bearer oauth-one" if at else "Bearer renewed"}
    go(body())


@pytest.mark.parametrize("way", ["switched off", "removed"])
def test_an_account_switched_off_or_removed_meanwhile_gives_nothing(world, monkeypatch, way):
    async def body():
        tool = await lent(world, KEY)
        about = {"owner_subject": "ana", "connector_id": world.connector.connector_id, "expected_revision": world.connector.revision}

        async def ends():
            await (world.servers.remove(**about) if way == "removed" else world.servers.set_enabled(**about, enabled=False))
        state = while_it_is_decided(world, monkeypatch, ends, 2)
        answer = await world.ask(tool, {"text": "hello"}, capabilities=EVERY)
        assert state["done"] and answer.is_error and world.kept_rows == {} and world.server.seen == []
    go(body())


def test_a_teammates_machine_gets_a_far_end_too_for_one_call(world):
    async def body():
        world.shared_connectors_on_machines, world.modes = True, Allows("project")
        account = await world.add(endpoint=PLAIN, credential_mode=AUTH_OAUTH, credential_value=signed_in(30 * 86400))
        await world.lend(account, names=(TOOL,), own_agents=False, always=[TOOL])
        world.person = "ben"
        tool = (await world.listed())[1][TOOL]
        permit = opened(world.key, (await world.ask(tool, capabilities=KEEPS)).structured_content["permit"])
        assert permit["version"] == 4 and permit["access_ends_at"] and not {"access_has_no_end", "stays"} & set(permit)
        assert world.server.seen == []
    go(body())


HIDDEN = {"teammates_no_end": True}


@pytest.mark.parametrize("address, sign_in, told", [
    (PLAIN, KEY, HIDDEN), (PLAIN, {"credential_mode": AUTH_OAUTH, "credential_value": signed_in(0)}, HIDDEN),
    (PLAIN, {"credential_mode": AUTH_NONE, "credential_value": ""}, {}), (SECRET, {"credential_mode": AUTH_NONE, "credential_value": ""}, HIDDEN),
    (PLAIN, {"credential_mode": AUTH_OAUTH, "credential_value": signed_in(30 * 86400, issued_at=int(time.time()))}, {"teammates_hours": 720}),
    (SECRET, {"credential_mode": AUTH_OAUTH, "credential_value": signed_in(3600)}, HIDDEN)])
def test_whoever_shares_can_be_told_that_the_access_has_no_end(world, address, sign_in, told):
    async def body():
        account = await world.add(endpoint=address, **sign_in)
        connector = await world.door()._servers.get(owner_subject="ana", connector_id=getattr(account, "connector_id", account))
        people = hub_service("project_servers").ProjectServers
        for on in (True, False):
            page = SimpleNamespace(_shared_connectors_on_machines=on, _servers=world.door()._servers)
            assert await people.teammates_hours(page, "ana", connector) == (told if on else {})
    go(body())
