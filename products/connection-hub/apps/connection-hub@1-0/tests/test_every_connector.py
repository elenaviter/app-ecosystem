# SPDX-License-Identifier: MIT
# Copyright (c) 2026 Elena Viter

"""With the third word a machine calls every kind of added service: a typed-in key, none, a key in the address. The owner's own, and
a teammate's for a shared account while the setting for shared connectors is on (``test_shared_on_a_teammates_machine``)."""

import pytest
from connection_hub.remote_mcp import AUTH_BEARER, AUTH_HEADER, AUTH_NONE, AUTH_OAUTH

from hub_services import hub_service
from test_always_at_an_added_service import TOOL
from test_call_permit import Everywhere, opened, signed_in, world  # noqa: F401 - world is the fixture
from test_project_servers import go

call_permit = hub_service("call_permit")
# the words as the client sends them: the contract, not the constant
EVERY = ["disconnect_discard_v1", "endless_access_v1", "every_connector_v1"]
TYPED = "a-typed-in-key"
KINDS = {
    "key": ({"credential_mode": AUTH_BEARER, "credential_value": TYPED}, {"Authorization": f"Bearer {TYPED}"}),
    "key in a header": ({"credential_mode": AUTH_HEADER, "credential_value": TYPED, "credential_header": "X-Api-Key"}, {"X-Api-Key": TYPED}),
    "none": ({"credential_mode": AUTH_NONE, "credential_value": ""}, {}),
}


@pytest.mark.parametrize("kind", KINDS)
def test_the_owners_machine_gets_one_permit_that_says_what_the_access_is(world, kind):
    async def body():
        sign_in, headers = KINDS[kind]
        tool = await world.ready(**sign_in)
        binding, _ = await world.listed()
        assert binding.gateway.machine_calls(tool.route)
        answer = await world.ask(tool, capabilities=[*EVERY, "keeps_access_v1"])
        permit = opened(world.key, answer.structured_content["permit"])
        assert permit["version"] == 4 and permit["access_has_no_end"] is True and "stays" not in permit
        assert permit["access_kind"] == kind.split()[0] and permit["headers"] == headers and "address_is_secret" not in permit
        assert world.server.seen == [], "the machine makes the call, not the server"
    go(body())


@pytest.mark.parametrize("kind", KINDS)
def test_without_the_third_word_nothing_of_it_leaves(world, kind):
    async def body():
        tool = await world.ready(**KINDS[kind][0])
        answer = await world.ask(tool, {"text": "hello"}, capabilities=EVERY[:2])
        assert "permit" not in (answer.structured_content or {}) and world.kept_rows == {}
        answer = await world.ask(tool, {"text": "hello"}, call="d" * 20, capabilities=EVERY[2:])
        assert "permit" not in (answer.structured_content or {}) and world.kept_rows == {}
    go(body())


@pytest.mark.parametrize("kind", KINDS)
def test_a_teammate_gets_none_while_the_shared_switch_is_off(world, kind):
    async def body():
        world.modes["https://notes.example/mcp"] = "project"
        world.person = "ben"
        tool = await world.ready(own_agents=False, **KINDS[kind][0])
        binding, _ = await world.listed()
        assert not binding.gateway.machine_calls(tool.route)
        answer = await world.ask(tool, {"text": "hello"}, capabilities=EVERY)
        assert "permit" not in (answer.structured_content or {}) and world.kept_rows == {}
    go(body())


@pytest.mark.parametrize("address, signed", [("https://notes.example/mcp?api_key=7f3a9c21d84e56b0a1c2", 3600), ("https://notes.example/mcp?token=short", 0)])
def test_an_address_that_holds_a_key_goes_to_the_owners_machine_as_a_secret(world, address, signed):
    async def body():
        world.modes = Everywhere()
        account = await world.add(endpoint=address, credential_mode=AUTH_OAUTH, credential_value=signed_in(signed))
        await world.lend(account, names=(TOOL,), own_agents=True, always=[TOOL])
        answer = await world.ask((await world.listed())[1][TOOL], capabilities=[*EVERY, "keeps_access_v1"])
        permit = opened(world.key, answer.structured_content["permit"])
        assert permit["endpoint"] == address and permit["address_is_secret"] is True and "stays" not in permit and "access_kind" not in permit
        assert address not in str(answer.structured_content) and world.server.seen == []
    go(body())


WHY = [
    ({"credential_mode": AUTH_BEARER, "credential_value": TYPED}, EVERY[:2], "ana", "machine_needs_update"),
    ({"credential_mode": AUTH_OAUTH, "credential_value": signed_in(0)}, EVERY[:1], "ana", "machine_needs_update"),
    ({"credential_mode": AUTH_OAUTH, "credential_value": signed_in(8 * 3600)}, [], "ana", "machine_needs_update"),
    ({"credential_mode": AUTH_OAUTH, "credential_value": signed_in(48 * 3600)}, EVERY[:1], "ana", "machine_needs_update"),
    ({"credential_mode": AUTH_OAUTH, "credential_value": signed_in(48 * 3600)}, EVERY[:1], "ben", "machine_needs_update"),
    ({"credential_mode": AUTH_BEARER, "credential_value": TYPED}, EVERY[:2], "ben", "machine_needs_update"),
    ({"credential_mode": AUTH_OAUTH, "credential_value": signed_in(0)}, EVERY[:1], "ben", "machine_needs_update"),
]


@pytest.mark.parametrize("sign_in, words, person, why", WHY)
def test_it_says_why_the_machine_gets_nothing(world, monkeypatch, sign_in, words, person, why):
    said = []
    use = hub_service("project_server_use")
    for name in dir(use):
        one = getattr(use, name)
        if isinstance(one, type) and "_access" in vars(one):
            asked = one._access

            async def watched(self, loan, *args, _asked=asked, **more):
                got = await _asked(self, loan, *args, **more)
                said.append(("given" if got else "", self.why_not_there(loan["loan_id"])))
                return got
            monkeypatch.setattr(one, "_access", watched)

    async def body():
        world.shared_connectors_on_machines = True
        world.modes["https://notes.example/mcp"] = "project"
        world.person = person
        tool = await world.ready(own_agents=False, **sign_in)
        await world.ask(tool, {"text": "hello"}, capabilities=words)
    go(body())
    assert said and said[-1] == ("", why)


def test_the_word_stands_in_the_list_of_machine_capabilities(world):
    assert EVERY[2] in hub_service("project_server_tools").ProjectServerTools.machine_call_capabilities


@pytest.mark.parametrize("seconds, version", [(3600, 1), (8 * 3600, 2), (0, 4)])
def test_a_secret_address_is_said_and_never_kept(world, seconds, version):
    now = 1_000_000
    access = call_permit.Access({"Authorization": "x"}, now + seconds if seconds else 0, 1, not seconds, "", True)
    given = dict(key=world.said_key, access=access, call="c" * 20, connector=_Hidden(), tool="save", arguments=None,
                 waiting_id="", invocation="", keep_out=["abc"], now=now)
    inside = opened(world.key, call_permit.permit(**given).answer["permit"])
    assert inside["version"] == version and inside["address_is_secret"] is True and inside["keep_out"] == ["abc"]
    with pytest.raises(ValueError):
        call_permit.permit(**given, stays={"tools": [{"name": "save"}]})


class _Hidden:
    endpoint = "https://notes.example/mcp/abc"
    transport = "streamable-http"
    label = "notes"
