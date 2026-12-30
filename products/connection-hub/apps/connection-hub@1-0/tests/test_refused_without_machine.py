# SPDX-License-Identifier: MIT
# Copyright (c) 2026 Elena Viter

"""With ``refuse_without_machine`` a call that no machine can make is refused with its reason, and this server doesn't make it."""

import pytest
from connection_hub.remote_mcp import AUTH_BEARER, AUTH_NONE, AUTH_OAUTH

from hub_services import hub_service
from test_always_at_an_added_service import TOOL
from test_call_permit import opened, reason, signed_in, world  # noqa: F401 - world is the fixture
from test_project_servers import go

EVERY = ["disconnect_discard_v1", "endless_access_v1", "every_connector_v1"]
KEY = {"credential_mode": AUTH_BEARER, "credential_value": "a-typed-in-key"}
NONE = {"credential_mode": AUTH_NONE, "credential_value": ""}


def oauth(ends_in):
    return {"credential_mode": AUTH_OAUTH, "credential_value": signed_in(ends_in)}


UPDATE, OWNER = "project_server_machine_needs_update", "project_server_owners_machine_only"
LONG, SOON = "project_server_access_lasts_too_long", "project_server_access_ends_too_soon"
WHY = [(KEY, EVERY[:2], "ana", UPDATE), (NONE, EVERY[:2], "ana", UPDATE), (oauth(0), EVERY[:1], "ana", UPDATE), (oauth(8 * 3600), [], "ana", UPDATE),
       (oauth(48 * 3600), EVERY, "ana", LONG), (KEY, EVERY, "ben", OWNER), (oauth(0), EVERY, "ben", OWNER),
       (oauth(3000), EVERY, "ben", OWNER)]


async def ready(world, sign_in, person="ana", always=(TOOL,)):
    world.refuse_without_machine = world.shared_connectors_on_machines = True
    world.person = person
    if person != "ana":
        world.modes["https://notes.example/mcp"] = "project"
    return await world.ready(own_agents=person == "ana", always=always, **sign_in)


def nothing_happened(world):
    return world.server.seen == [] and world.kept_rows == {} and world.waiting.rows == {}


@pytest.mark.parametrize("always", [(TOOL,), ()], ids=["always", "once"])
@pytest.mark.parametrize("sign_in, words, person, why", WHY)
def test_the_agent_hears_why_and_nobody_is_asked(world, sign_in, words, person, why, always):
    async def body():
        tool = await ready(world, sign_in, person, always)
        world.shared_connectors_on_machines = why != OWNER   # off: a teammate's machine gets none, of whatever kind
        assert (await world.listed())[0].gateway.machine_calls(tool.route), "the machine asks, and so it hears why"
        for arguments in (None, {"text": "hello"}):
            answer = await world.ask(tool, arguments, capabilities=words)
            assert reason(answer) == why and answer.structured_content["message"] and answer.structured_content["retryable"] is False
        assert nothing_happened(world) and {said for _, said in world.rows} == {why}
    go(body())


def test_a_sign_in_that_is_about_to_end_and_one_that_was_renewed_meanwhile(world, monkeypatch):
    use = hub_service("project_server_use")
    permit = hub_service("call_permit")

    async def body():
        tool = await ready(world, oauth(3000))
        for why, said, again in ((permit.ENDS_TOO_SOON, SOON, False), (permit.CHANGED, "project_server_unavailable", True),
                                 (permit.NO_WAY, "project_server_no_machine_way", False)):
            async def nothing(self, loan, *_, _why=why, **__):
                self._not_there[loan["loan_id"]] = _why
            monkeypatch.setattr(use.ProjectServerDoor, "_access", nothing)
            answer = await world.ask(tool, {"text": "hello"}, capabilities=EVERY)
            assert reason(answer) == said and answer.structured_content["retryable"] is again
        assert nothing_happened(world)
    go(body())


def test_a_program_that_never_asks_for_a_permit_is_refused_too(world):
    async def body():
        tool = await ready(world, oauth(3000))
        assert reason(await world.ask(tool, {"text": "hello"}, name=tool.name)) == UPDATE
        world.said_key = ""   # one that asks, on a machine whose key isn't known: no update helps
        answer = await world.ask(tool, {"text": "hello"}, capabilities=EVERY)
        assert reason(answer) == "project_server_machine_not_known" and answer.structured_content["retryable"] is True
        assert nothing_happened(world)
    go(body())


@pytest.mark.parametrize("sign_in", [KEY, NONE, oauth(0), oauth(3000)])
def test_what_a_machine_can_call_goes_as_before(world, sign_in):
    async def body():
        tool = await ready(world, sign_in)
        assert opened(world.key, (await world.ask(tool, capabilities=EVERY)).structured_content["permit"])["tool"] == TOOL
        assert world.server.seen == []
    go(body())


def test_once_still_asks_the_owner_and_their_yes_goes_to_the_machine(world):
    async def body():
        tool = await ready(world, KEY, always=())
        assert reason(await world.ask(tool, capabilities=EVERY)) == "project_server_words_needed"
        asked = await world.ask(tool, {"text": "hello"}, capabilities=EVERY)
        assert reason(asked) == "project_waits_for_owner" and world.kept_rows == {}
        name = asked.structured_content["waiting"]["id"]
        world.waiting.rows[name]["state"] = "approved"
        given = await world.ask(tool, {"text": "hello"}, waiting_id=name, capabilities=EVERY)
        assert opened(world.key, given.structured_content["permit"])["arguments"] == {"text": "hello"} and world.server.seen == []
    go(body())


def test_without_the_setting_or_with_all_calls_from_here_this_server_makes_it(world):
    async def body():
        tool = await ready(world, KEY)
        world.refuse_without_machine = False
        assert (await world.ask(tool, {"text": "hello"}, capabilities=EVERY[:2])).structured_content == {"found": 2}
        world.refuse_without_machine = world.all_calls_from_here = True
        assert (await world.ask(tool, {"text": "hello"}, call="d" * 20, capabilities=EVERY)).structured_content == {"found": 2}
        assert len(world.server.seen) == 2
    go(body())


@pytest.mark.parametrize("said, on", [(True, True), (False, False), (None, False), ("true", False), (1, False)])
def test_the_setting_is_off_unless_it_says_true(said, on):
    config = hub_service("project_servers").ProjectServersConfig
    assert config.read({"project_servers": {"refuse_without_machine": said}}).refuse_without_machine is on
