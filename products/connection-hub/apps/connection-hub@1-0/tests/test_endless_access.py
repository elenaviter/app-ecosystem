# SPDX-License-Identifier: MIT
# Copyright (c) 2026 Elena Viter

"""An access that the service names no end for: given to a machine only with both words, for one call: the owner's, and a
teammate's for a shared account while the setting for shared connectors is on."""

import pytest
from connection_hub.remote_mcp import AUTH_BEARER, AUTH_OAUTH

from hub_services import hub_service
from test_always_at_an_added_service import TOOL
from test_call_permit import LONG, opened, reason, signed_in, world  # noqa: F401 - world is the fixture
from test_project_servers import go

call_permit = hub_service("call_permit")
# the words as the client sends them: the contract, not the constant, so that a missing constant fails the test itself
ENDLESS = "endless_access_v1"
BOTH = [call_permit.DISCONNECT_DISCARD_V1, ENDLESS]
NO_END = {"credential_mode": AUTH_OAUTH, "credential_value": signed_in(0)}


def test_owner_with_both_words_gets_one_permit_that_names_no_end(world):
    async def body():
        tool = await world.ready(**NO_END)
        answer = await world.ask(tool, capabilities=BOTH)
        permit = opened(world.key, answer.structured_content["permit"])
        assert permit["version"] == 4 and permit["access_has_no_end"] is True
        assert "access_ends_at" not in permit and "stays" not in permit and "arguments" not in permit
        assert permit["within_seconds"] == call_permit.CALL_SECONDS and permit["headers"]
        assert world.server.seen == [], "the machine makes the call, not the server"
        assert world.kept_rows, "the permit is written down before it is given"
    go(body())


def test_the_mark_for_the_owner_says_the_machine_calls(world):
    async def body():
        tool = await world.ready(**NO_END)
        binding, _ = await world.listed()
        assert binding.gateway.machine_calls(tool.route)
    go(body())


def test_without_the_endless_word_a_no_end_access_is_called_from_here_as_before(world):
    async def body():
        tool = await world.ready(**NO_END)
        assert reason(await world.ask(tool, capabilities=[call_permit.DISCONNECT_DISCARD_V1])) == "project_server_words_needed"
        answer = await world.ask(tool, {"text": "hello"}, capabilities=[call_permit.DISCONNECT_DISCARD_V1])
        assert "permit" not in (answer.structured_content or {}) and world.server.seen and world.kept_rows == {}
    go(body())


def test_the_endless_word_alone_is_not_enough(world):
    async def body():
        tool = await world.ready(**NO_END)
        answer = await world.ask(tool, {"text": "hello"}, capabilities=[ENDLESS])
        assert "permit" not in (answer.structured_content or {}) and len(world.server.seen) == 1 and world.kept_rows == {}
    go(body())


def test_a_teammate_gets_none_while_the_shared_switch_is_off(world):
    async def body():
        world.modes["https://notes.example/mcp"] = "project"
        world.person = "ben"
        tool = await world.ready(own_agents=False, **NO_END)
        binding, _ = await world.listed()
        assert not binding.gateway.machine_calls(tool.route), "the mark must say what happens: the server"
        answer = await world.ask(tool, {"text": "hello"}, capabilities=BOTH)
        assert "permit" not in (answer.structured_content or {}) and len(world.server.seen) == 1 and world.kept_rows == {}
    go(body())


def test_the_setting_that_calls_from_here_takes_the_machine_away(world):
    async def body():
        world.all_calls_from_here = True
        tool = await world.ready(**NO_END)
        answer = await world.ask(tool, {"text": "hello"}, capabilities=BOTH)
        assert "permit" not in (answer.structured_content or {}) and len(world.server.seen) == 1 and world.kept_rows == {}
    go(body())


def test_one_permit_one_call_even_when_reusable_access_is_asked_for(world):
    async def body():
        tool = await world.ready(**NO_END)
        keeps = [*BOTH, call_permit.KEEPS_ACCESS_V1]
        first = opened(world.key, (await world.ask(tool, capabilities=keeps)).structured_content["permit"])
        second = opened(world.key, (await world.ask(tool, capabilities=keeps)).structured_content["permit"])
        for permit in (first, second):
            assert permit["version"] == 4 and "stays" not in permit
        assert first["id"] != second["id"]
    go(body())


@pytest.mark.parametrize("seconds, version", [(8 * 3600, 2)])
def test_an_access_with_an_end_keeps_its_version(world, seconds, version):
    async def body():
        tool = await world.ready(credential_mode=AUTH_OAUTH, credential_value=signed_in(seconds))
        permit = opened(world.key, (await world.ask(tool, capabilities=BOTH)).structured_content["permit"])
        assert permit["version"] == version and permit["access_ends_at"] and "access_has_no_end" not in permit
    go(body())


def test_an_access_over_twenty_five_hours_stays_as_before(world):
    async def body():
        tool = await world.ready(**LONG)
        assert reason(await world.ask(tool, capabilities=BOTH)) == "project_server_words_needed"
        answer = await world.ask(tool, {"text": "hello"}, capabilities=BOTH)
        assert "permit" not in (answer.structured_content or {}) and len(world.server.seen) == 1
    go(body())


def test_a_typed_key_is_not_a_sign_in_and_stays_as_before(world):
    async def body():
        tool = await world.ready(credential_mode=AUTH_BEARER, credential_value="a-typed-in-key")
        answer = await world.ask(tool, {"text": "hello"}, capabilities=BOTH)
        assert "permit" not in (answer.structured_content or {}) and len(world.server.seen) == 1
    go(body())


def test_a_sign_in_stored_from_a_token_without_expires_in_is_no_end_too(world):
    async def body():
        # a token answer without expires_in is stored with expires_at 0: the same "no end" as above
        tool = await world.ready(credential_mode=AUTH_OAUTH, credential_value=signed_in(0))
        permit = opened(world.key, (await world.ask(tool, capabilities=BOTH)).structured_content["permit"])
        assert permit["version"] == 4 and permit["access_has_no_end"] is True and world.server.seen == []
    go(body())


def test_the_word_names_no_end_in_the_list_of_machine_capabilities(world):
    assert ENDLESS in hub_service("project_server_tools").ProjectServerTools.machine_call_capabilities


def test_the_permit_for_no_end_holds_no_end_in_its_wire_form(world):
    permit = call_permit.permit(key=world.said_key, access=call_permit.Access({"authorization": "x"}, 0, 0, True),
                                call="c" * 20, connector=_Connector(), tool=TOOL, arguments=None, waiting_id="", invocation="",
                                now=1_000_000)
    inside = opened(world.key, permit.answer["permit"])
    assert inside["version"] == 4 and inside["until"] == call_permit.until_at(1_000_000 + call_permit.BEGIN_SECONDS)
    assert "access_ends_at" not in inside and inside["access_has_no_end"] is True and "stays" not in inside


class _Connector:
    endpoint = "https://notes.example/mcp"
    transport = "http"
    label = "notes"
