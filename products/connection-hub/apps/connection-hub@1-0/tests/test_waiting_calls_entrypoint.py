"""Who may look at a waiting call and answer it, what the agent's program says beside a call, and what the board hears of it."""

import asyncio
import json
import sys
from types import SimpleNamespace

import pytest

from hub_services import hub_service
from test_project_mail_recipients import world  # noqa: F401
from test_project_servers import go
from test_project_servers_entrypoint import ON, app, module  # noqa: F401

proof = hub_service("account_lender_proof")
OPERATIONS = ("waiting_calls_list", "waiting_call_look", "waiting_call_file", "waiting_call_answer")
PERSON = {"authority": {}, "username": "ana", "user_type": "registered"}


def hub(caller, session="s"):
    made = module.ConnectionHubEntrypoint.__new__(module.ConnectionHubEntrypoint)
    made.pg_pool, made.redis, made.connections = object(), object(), ON
    made.comm_context = SimpleNamespace(routing=SimpleNamespace(session_id=session), user=SimpleNamespace(
        user_id="ana", username=caller.get("username", "ana"), user_type=caller.get("user_type", "registered"),
        identity_authority=caller.get("authority", {})))
    return made


@pytest.fixture
def reached(app, monkeypatch):  # noqa: F811
    seen = []

    def act(name):
        async def done(**asked):
            seen.append((name, asked))
            return {"ok": True}
        return done
    monkeypatch.setattr(module, "_waiting_calls_for_people", lambda _: SimpleNamespace(**{name: act(name) for name in ("list", "look", "file", "answer")}))
    return seen


@pytest.mark.parametrize("caller, session", [
    ({"authority": {"authority_id": "delegated_client", "grantor_user_id": "ana"}}, "s"),
    ({"authority": {"authority_id": "kdcube.platform", "delegated_card_binding": {"access_id": "agent"}}}, "s"),
    ({"authority": {"authority_id": "kdcube.platform", "delegate_identity": "agent"}}, "s"),
    ({"username": "integration:dcr-x:ana"}, "s"), ({"user_type": "anonymous"}, "s"), ({}, "")])
def test_no_card_and_nobody_without_a_browser_looks_or_says_yes(reached, caller, session):
    """The Card of ana's agent carries her id: with it an agent could approve its own call."""
    for name in OPERATIONS:
        said = asyncio.run(getattr(hub(caller, session), name)(data={"id": "w_" + "a" * 32, "answer": "approve", "mark": "m", "arguments": {}}))
        assert (said["ok"], said["error"]) == (False, "project_account_requires_person")
    assert reached == []


def test_the_person_reaches_each_and_only_as_themselves(reached):
    for name in OPERATIONS:
        assert asyncio.run(getattr(hub(PERSON), name)(data={"id": "w", "answer": "deny", "owner": "ben", "subject": "ben"}))["ok"] is True
    assert [name for name, _ in reached] == ["list", "look", "file", "answer"] and all(asked["owner"] == "ana" for _, asked in reached)


def test_an_answer_needs_the_browsers_single_use_token_and_reading_does_not():
    assert "waiting_call_answer" in module.CSRF_PROTECTED_OPERATION_ALIASES
    assert not {"waiting_calls_list", "waiting_call_look", "waiting_call_file"} & module.CSRF_PROTECTED_OPERATION_ALIASES


def test_the_board_hears_who_and_what_became_of_it_and_nothing_of_the_call():
    news = proof.sign_waiting_call_changed(secret="s" * 40, application="board", tenant="t", project="p", project_ref="library",
                                           subject="ana", id="w_1", machine_id="m1", session_id="s1", state="waiting")
    assert set(news["request"]) == {"request_id", "tenant", "project", "project_ref", "subject", "id", "machine_id", "session_id", "state"}
    assert all(isinstance(one, str) and one for one in news["request"].values())


@pytest.mark.parametrize("said, keeps", [(True, True), ("true", False), (1, False), (None, False)])
def test_only_a_plain_yes_says_that_the_program_keeps_calls(said, keeps):
    surface = surface_module()
    meta = {} if said is None else {"connection_hub/keeps_waiting": said}
    found = surface._kept_call({"params": {"_meta": {**meta, "connection_hub/waiting_candidate_id": ["w"], "connection_hub/waiting_id": 7}}})
    assert found == {"keeps": keeps, "candidate": "", "waiting_id": ""}
    assert surface._kept_call({}) == surface._kept_call({"params": {"_meta": "x"}}) == {"keeps": False, "candidate": "", "waiting_id": ""}


def surface_module():
    return sys.modules[module.build_delegated_mcp_gateway_app.__module__]


def test_the_call_that_brings_the_yes_goes_out_as_the_program_sends_it(world):  # noqa: F811
    """The message as bytes, with the yes alone and with the sign that the program keeps calls beside it."""
    async def body():
        await world.allow(await world.lend_kite(), everyone=True)
        tool = (await world.listed())[1]["fly"].name
        for number, beside in enumerate(("", '"connection_hub/keeps_waiting":true,'), 1):
            words = {"text": "ana@example.com", "note": f"Büro, {number}\n\"ok\""}
            name = f"w_{number}" + "d" * 40
            for meta in ('"connection_hub/keeps_waiting":true,"connection_hub/waiting_candidate_id":"%s"' % name,
                         beside + '"connection_hub/waiting_id":"%s"' % name):
                sent = ('{"jsonrpc":"2.0","id":1,"method":"tools/call","params":{"name":"%s","arguments":%s,"_meta":{%s}}}'
                        % (tool, json.dumps(words, ensure_ascii="_id\":\"" in meta), meta)).encode()
                message = surface_module()._request_message(sent)
                binding = await world.binding()
                binding.gateway.keep(**surface_module()._kept_call(message))
                done = (await binding.gateway.call_tool(binding.caller, tool_name=tool, arguments=message["params"]["arguments"],
                                                        invocation_id="one")).result
                if "candidate" in meta:
                    assert done.structured_content["reason"] == "project_waits_for_owner"
                    seen = await world.for_owner().look(owner="ana", name=name, arguments=words)
                    await world.for_owner().answer(owner="ana", name=name, answer="approve", mark=seen["mark"], arguments=words)
            assert not done.is_error and len(world.sent) == number and world.waiting.rows[name]["state"] == "sent"
    go(body())


def test_a_second_press_hears_the_same_and_changes_nothing(world):  # noqa: F811
    async def body():
        await world.allow(await world.lend_kite(), everyone=True)
        words = {"text": "ana@example.com"}

        async def press(name, answer):
            mark = world.waiting.rows[name]["checksum"]
            return (await world.for_owner().answer(owner="ana", name=name, answer=answer, mark=mark, arguments=words))["state"]
        first = (await world.try_it(**words)).structured_content["waiting"]["id"]
        assert [await press(first, one) for one in ("approve", "approve", "deny")] == ["approved", "approved", "over"]
        assert not (await world.try_it(waiting_id=first, **words)).is_error
        assert await press(first, "approve") == "approved" and world.waiting.rows[first]["state"] == "sent" and len(world.sent) == 1
        second = (await world.try_it(**words)).structured_content["waiting"]["id"]
        assert [await press(second, one) for one in ("deny", "deny", "approve")] == ["denied", "denied", "over"]
        world.waiting.rows[first]["state"] = "over"   # a yes nobody used in time
        assert await press(first, "approve") == "over" and len(world.sent) == 1
    go(body())


def test_a_message_brings_what_the_program_keeps_and_its_calls_are_its_own(world):  # noqa: F811
    async def body():
        surface = surface_module()
        await world.allow(await world.lend_kite(), everyone=True)
        listed = (await world.listed())[1]
        assert "connection_hub_waiting_calls" not in {tool.name for tool in listed.values()}, "it is for the program, not for the agent"
        rows = world.waiting.rows

        async def of_agent(*, project_ref, access_id, machine_id, session_id, ids):
            return [row for row in rows.values() if (row["access_id"], row["machine_id"], row["session_id"]) == (access_id, machine_id, session_id)
                    and (ids is None or row["id"] in ids)]
        world.waiting.of_agent = of_agent

        async def take_back(one, *, project_ref, access_id, machine_id, session_id):
            row = next(iter(await of_agent(project_ref=project_ref, access_id=access_id, machine_id=machine_id, session_id=session_id, ids=[one])), None)
            if row is None or row["state"] != "waiting":
                return None
            row["state"] = "over"
            return row
        world.waiting.take_back = take_back

        async def send(name, arguments, **meta):
            binding = await world.binding()
            message = {"method": "tools/call", "params": {"name": name, "arguments": arguments,
                                                          "_meta": {f"connection_hub/{one}": value for one, value in meta.items()}}}
            binding.gateway.keep(**surface._kept_call(json.loads(json.dumps(message))))
            return (await binding.gateway.call_tool(binding.caller, tool_name=name, arguments=arguments, invocation_id="one")).result
        name = "w_" + "b" * 40
        said = await send(listed["fly"].name, {"text": "ana@example.com"}, keeps_waiting=True, waiting_candidate_id=name)
        assert said.is_error and said.structured_content["waiting"]["id"] == name and list(rows) == [name]
        for bad in ("", "w_short", "x" * 42):
            assert (await send(listed["fly"].name, {"text": "bob@example.com"}, keeps_waiting=True,
                               waiting_candidate_id=bad)).structured_content["reason"] == "project_needs_newer_pb"
        found = (await send("connection_hub_waiting_calls", {"ids": [name]})).structured_content
        assert found["ok"] is True and [(one["id"], one["state"], one["owner"]) for one in found["calls"]] == [(name, "waiting", "ana")]
        assert set(found["calls"][0]) == {"id", "state", "until", "at", "owner"}
        assert (await send("connection_hub_waiting_calls", {"ids": ["w_" + "c" * 40]})).structured_content["calls"] == []
        assert (await send("connection_hub_waiting_calls", {"ids": "all"})).structured_content["reason"] == "project_waiting_ids_invalid"
        mine, world.given_to = world.given_to, {"kdcube_machine_id": "m1", "kdcube_agent_session_id": "another"}
        assert (await send("connection_hub_waiting_calls", {})).structured_content["calls"] == [], "another agent of the same person"
        assert (await send("connection_hub_waiting_calls", {"take_back": name})).structured_content["taken_back"] is False, "another agent's"
        world.given_to = mine
        assert (await send("connection_hub_waiting_calls", {"take_back": name})).structured_content["taken_back"] is True
        assert (await send("connection_hub_waiting_calls", {"take_back": name})).structured_content["taken_back"] is False, "it is over already"
        for wrong in ({"take_back": "all"}, {"take_back": name, "ids": [name]}):
            assert (await send("connection_hub_waiting_calls", wrong)).structured_content["reason"] == "project_waiting_ids_invalid"
    go(body())
