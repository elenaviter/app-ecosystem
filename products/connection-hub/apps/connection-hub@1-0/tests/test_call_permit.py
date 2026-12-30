# SPDX-License-Identifier: MIT
# Copyright (c) 2026 Elena Viter

"""A call that the person's own machine makes: who gets a permit, what is in it, and what the record says of it."""

import asyncio
import base64
import json
import time
import uuid
from types import SimpleNamespace

import pytest
from cryptography.exceptions import InvalidTag
from cryptography.hazmat.primitives import hashes, serialization
from cryptography.hazmat.primitives.asymmetric import ec
from cryptography.hazmat.primitives.ciphers.aead import AESGCM
from cryptography.hazmat.primitives.kdf.hkdf import HKDF

from connection_hub.delegated_gateway import DelegatedGatewayError
from connection_hub.remote_mcp import AUTH_BEARER, AUTH_OAUTH, RemoteMCPOAuthCredential
from hub_services import hub_service
from test_always_at_an_added_service import TOOL, Counting
from test_project_servers import Refused, go, use

call_permit = hub_service("call_permit")
ASK, REPORT = "connection_hub_call_permit", "connection_hub_permit_report"


def public(key):
    return base64.b64encode(key.public_key().public_bytes(serialization.Encoding.X962, serialization.PublicFormat.UncompressedPoint)).decode()


def opened(key, permit):
    """As the machine's program does it."""
    about = "\n".join((call_permit.WORD, permit["id"], permit["fresh"], public(key))).encode()
    theirs = ec.EllipticCurvePublicKey.from_encoded_point(ec.SECP256R1(), base64.b64decode(permit["fresh"]))
    secret = HKDF(algorithm=hashes.SHA256(), length=32, salt=None, info=about).derive(key.exchange(ec.ECDH(), theirs))
    raw = base64.b64decode(permit["sealed"])
    return json.loads(AESGCM(secret).decrypt(raw[:12], raw[12:], about))


def signed_in(ends_in=3000, **more):
    return RemoteMCPOAuthCredential(**{
        "access_token": "oauth-one", "refresh_token": "renews-it", "client_id": "c", "client_secret": "of-the-app", "client_source": "dynamic_registration",
        "token_endpoint_auth_method": "client_secret_post", "token_endpoint": "https://login.example/token",
        "authorization_server": "https://login.example", "expires_at": int(time.time()) + ends_in if ends_in else 0, **more}).to_json()


class Machine(Counting):
    """Ana's own agent on her own machine, and her account that signed in."""

    def __init__(self, folder):
        super().__init__(folder)
        self.key = ec.generate_private_key(ec.SECP256R1())
        self.person, self.modes["https://notes.example/mcp"] = "ana", "own"
        self.said_key, self.asked_for, self.kept_rows, self.had = public(self.key), [], {}, set()
        self.all_calls_from_here = False   # the setting, as it is when a request comes
        self.shared_connectors_on_machines = self.refuse_without_machine = False
        self.way_closed = False   # the application doesn't offer the server's way now
        self.server_only, self.traffic_left, self.receipts = False, True, None   # what the account's owner chose (``test_server_traffic``)

    def door(self):
        made = super().door()
        made._from_here = self.all_calls_from_here
        made._shared_connectors_on_machines = self.shared_connectors_on_machines
        made._refuse_without_machine = self.refuse_without_machine
        made._receipts = self.receipts
        return made

    async def lender_role(self, *given, agent_card="", **about):
        self.asked_for.append(agent_card)
        role = await super().lender_role(*given, agent_card=agent_card, **about)
        return use.replace(role, machine_key=call_permit.machine_key(self.said_key) if agent_card and not self.server_only else "",
                           **({"server_only": True, "server_traffic_left": self.traffic_left} if self.server_only else {}),
                           **({"paused_until": "2030-01-01T00:00:00+00:00", "server_way_closed": True} if self.way_closed else {}))

    async def write(self, *, permit=None, invocation="", access_id="", loan, operation, **given):
        await super().write(loan=loan, operation=operation, **given)
        if number := permit["invocation"] if permit else invocation:
            if (access_id, number) in self.had:
                return False
            self.had.add((access_id, number))
        if permit is None:
            return True
        self.kept_rows[permit["use_id"]] = {**permit, "access_id": access_id, "loan_id": loan["loan_id"], "became": "allowed",
                                            "project_ref": loan["project_ref"], "lender_subject": loan["lender_subject"]}
        return True

    async def went(self, *, access_id, invocation):
        return (access_id, invocation) in self.had

    async def frees(self, *, access_id, invocation):
        self.had.discard((access_id, invocation))

    async def reported(self, *, name, report, became, access_id):
        row = self.kept_rows.get(name)
        if row is None or (row["report"], row["access_id"]) != (report, access_id) or row["became"] not in ("allowed", became):
            return None
        first, row["became"] = row["became"] == "allowed", became
        if became == "not_sent":
            self.had.discard((access_id, row["invocation"]))
        return row, first

    async def ready(self, *, always=(TOOL,), own_agents=True, **sign_in):
        sign_in = sign_in or {"credential_mode": AUTH_OAUTH, "credential_value": signed_in()}
        await self.lend(await self.add(**sign_in), names=(TOOL, "search"), own_agents=own_agents, always=list(always))
        return (await self.listed())[1][TOOL]

    async def ask(self, tool, arguments=None, *, waiting_id="", call="c" * 20, invocation="", name=ASK, capabilities=None):
        binding = await self.binding()
        binding.gateway.keep(keeps=True, candidate="" if waiting_id else f"w_{uuid.uuid4().hex}", waiting_id=waiting_id)
        body = {"name": tool.name, "call": call, **({"arguments": arguments} if arguments is not None else {})} if name == ASK else arguments
        if name == ASK and capabilities is not None:
            body["client_capabilities"] = capabilities
        return (await binding.gateway.call_tool(binding.caller, tool_name=name, arguments=body,
                                                invocation_id=invocation or uuid.uuid4().hex)).result

    async def report(self, **said):
        return (await self.ask(None, said, name=REPORT)).structured_content


@pytest.fixture
def world(tmp_path):
    return Machine(tmp_path)


def reason(answer):
    assert answer.is_error, answer.structured_content
    return answer.structured_content["reason"]


def test_always_gives_a_permit_without_the_words_and_nothing_is_called_from_here(world):
    async def body():
        tool = await world.ready()
        answer = await world.ask(tool)
        assert not answer.is_error, answer.structured_content
        permit = answer.structured_content["permit"]
        text = json.dumps(answer.structured_content)
        assert world.server.seen == [] and "oauth-one" not in text and "notes.example" not in text
        inside = opened(world.key, permit)
        assert inside["version"] == 1
        assert inside["headers"] == {"Authorization": "Bearer oauth-one"} and inside["endpoint"] == "https://notes.example/mcp"
        assert (inside["tool"], inside["call"], inside["id"], inside["account"]) == (TOOL, "c" * 20, permit["id"], "Our notes")
        assert "arguments" not in inside and inside["transport"] == "streamable-http" and inside["until"] == permit["until"]
        assert "renews-it" not in json.dumps(inside) and "of-the-app" not in json.dumps(inside), "what lasts stays here"
        with pytest.raises(InvalidTag):
            opened(ec.generate_private_key(ec.SECP256R1()), {**permit})
        row = world.kept_rows[permit["id"]]
        assert row["became"] == "allowed" and inside["report"] not in json.dumps(row), "the record can't make the report itself"
        assert world.rights == [use.UNASKED] and len(world.unasked) == 1, "it counts like any call that asks nobody"
    go(body())


def test_a_yes_counts_for_exactly_its_values(world):
    async def body():
        tool = await world.ready(always=())
        assert reason(await world.ask(tool)) == "project_server_words_needed"
        assert world.rows == [] and world.waiting.rows == {}, "nothing was decided"
        asked = await world.ask(tool, {"text": "hello"})
        assert reason(asked) == "project_waits_for_owner"
        name = asked.structured_content["waiting"]["id"]
        world.waiting.rows[name]["state"] = "approved"
        assert reason(await world.ask(tool, {"text": "other words"}, waiting_id=name)) == "project_waiting_call_over"
        assert [row["became"] for row in world.kept_rows.values()] == ["not_sent"] and world.waiting.rows[name]["state"] == "approved"
        assert reason(await world.ask(tool, waiting_id=name)) == "project_waiting_call_over", "without its words it is another call"
        given = await world.ask(tool, {"text": "hello"}, waiting_id=name)
        assert not given.is_error, given.structured_content
        assert opened(world.key, given.structured_content["permit"])["arguments"] == {"text": "hello"}
        assert world.waiting.rows[name]["state"] == "sending"
        assert reason(await world.ask(tool, {"text": "hello"}, waiting_id=name)) == "project_waiting_call_over"
        assert world.server.seen == []
    go(body())


@pytest.mark.parametrize("became, state", [("done", "sent"), ("said_no", "failed"), ("not_sent", "failed"), ("unknown", "unknown")])
def test_what_the_machine_says_stands_beside_what_was_allowed(world, became, state):
    async def body():
        tool = await world.ready(always=())
        name = (await world.ask(tool, {"text": "hello"})).structured_content["waiting"]["id"]
        world.waiting.rows[name]["state"] = "approved"
        inside = opened(world.key, (await world.ask(tool, {"text": "hello"}, waiting_id=name)).structured_content["permit"])
        for wrong in ({"report": "guessed"}, {"id": "p_other"}, {"became": "sent"}, {"status": 500}, {"more": 1}):
            said = await world.report(**{"id": inside["id"], "report": inside["report"], "became": became, **wrong})
            assert said["reason"] == "project_call_permit_invalid", wrong
        assert world.waiting.rows[name]["state"] == "sending"
        for _ in range(2):   # a second one that says the same is no error
            assert (await world.report(id=inside["id"], report=inside["report"], became=became))["ok"] is True
        assert world.waiting.rows[name]["state"] == state and world.kept_rows[inside["id"]]["became"] == became
        other = "done" if became != "done" else "not_sent"
        assert (await world.report(id=inside["id"], report=inside["report"], became=other))["ok"] is False
    go(body())


def test_a_sign_in_the_service_no_longer_takes_is_kept_as_before(world):
    async def body():
        kept = []

        async def sign_in_refused(**said):
            kept.append(said["refused"])
        world.records.sign_in_refused = sign_in_refused
        inside = opened(world.key, (await world.ask(await world.ready())).structured_content["permit"])
        world.lists = Lists()
        assert (await world.report(id=inside["id"], report=inside["report"], became="said_no", status=401))["ok"] is True
        assert kept == [True] and world.lists.gone == ["https://notes.example/mcp"], "the next list says that a sign-in is needed"
    go(body())


def test_the_same_call_first_without_its_words_and_then_with_them(world):
    """Every first call that asks somebody comes so, and both carry one mark: the first answer isn't given again."""
    async def body():
        tool = await world.ready(always=())
        assert reason(await world.ask(tool, invocation="the-same")) == "project_server_words_needed"
        asked = await world.ask(tool, {"text": "hello"}, invocation="the-same")
        assert reason(asked) == "project_waits_for_owner"
        name = asked.structured_content["waiting"]["id"]
        world.waiting.rows[name]["state"] = "approved"
        given = await world.ask(tool, {"text": "hello"}, waiting_id=name, invocation="the-same")
        assert not given.is_error, given.structured_content
        sealed = given.structured_content["permit"]["sealed"]
        again = await world.ask(tool, {"text": "hello"}, waiting_id=name, invocation="the-same")
        assert reason(again) in ("project_call_already_permitted", "project_waiting_call_over") and sealed not in json.dumps(again.structured_content)
        assert sealed not in repr((world.kept_rows, world.waiting.rows, world.rows)), "it is kept nowhere"
    go(body())


def test_another_account_at_a_service_takes_the_place_of_the_first_and_not_its_always(world):
    """A person has one account at an added service in a project, so a call never leaves open which one is meant."""
    async def body():
        await world.ready()
        second = await world.add(credential_mode=AUTH_OAUTH, credential_value=signed_in(access_token="oauth-two"))
        await world.lend(second, names=(TOOL,), own_agents=True, always=[])
        binding = await world.binding()
        [tool] = [one for one in await binding.gateway.list_tools(binding.caller) if one.route is not None and one.route.operation == TOOL]
        assert reason(await world.ask(tool)) == "project_server_words_needed" and world.kept_rows == {}
    go(body())


def test_a_part_of_the_address_that_is_a_key_is_named_to_be_kept_out():
    given = call_permit.permit(key=public(KEY), access=call_permit.Access({"Authorization": "Bearer x"}, int(time.time()) + 900), call="c" * 20,
                               connector=SimpleNamespace(endpoint="https://notes.example/mcp", transport="streamable-http", label="Notes"),
                               tool=TOOL, arguments=None, waiting_id="", invocation="one", keep_out=["a-part-that-is-a-key"])
    assert opened(KEY, given.answer["permit"])["keep_out"] == ["a-part-that-is-a-key"]


KEY = ec.generate_private_key(ec.SECP256R1())


class Lists:
    """Keeps nothing, and says of which service it was told to."""

    def __init__(self):
        self.gone = []

    async def forget(self, connector, _incarnation):
        self.gone.append(connector.endpoint)


def test_one_call_never_gets_a_second_permit(world):
    async def body():
        tool = await world.ready()
        assert not (await world.ask(tool, invocation="the-same")).is_error
        assert reason(await world.ask(tool, invocation="the-same")) == "project_call_already_permitted"
    go(body())


ENDLESS, LONG = ({"credential_mode": AUTH_OAUTH, "credential_value": signed_in(ends)} for ends in (0, 26 * 3600))


@pytest.mark.parametrize("sign_in", [{"credential_mode": AUTH_BEARER, "credential_value": "a-typed-in-key"}, ENDLESS, LONG], ids=["key", "endless", "long"])
def test_an_access_that_does_not_end_soon_stays_here(world, sign_in):
    async def body():
        tool = await world.ready(**sign_in)
        capabilities = [call_permit.DISCONNECT_DISCARD_V1]
        assert reason(await world.ask(tool, capabilities=capabilities)) == "project_server_words_needed" and world.server.seen == []
        answer = await world.ask(tool, {"text": "hello"}, capabilities=capabilities)
        assert answer.structured_content == {"found": 2} and [one[:2] for one in world.server.seen] == [(TOOL, {"text": "hello"})]
    go(body())


@pytest.mark.parametrize("seconds,allowed", [(8 * 3600, True), (25 * 3600, True), (25 * 3600 + 1, False)])
def test_a_known_provider_expiry_is_bounded(seconds, allowed):
    now = 100_000
    credential = SimpleNamespace(mode=AUTH_OAUTH, value=signed_in(expires_at=now + seconds))
    assert call_permit.ends_soon(credential, disconnect_discard=True, now=now) == (now + seconds if allowed else 0)
    assert call_permit.ends_soon(credential, now=now) == 0


def test_an_eight_hour_oauth_access_can_be_given_for_one_call(world):
    async def body():
        tool = await world.ready(credential_mode=AUTH_OAUTH, credential_value=signed_in(8 * 3600))
        capability = call_permit.DISCONNECT_DISCARD_V1
        # The provider argument with the same spelling is not a relay capability.
        nested = await world.ask(tool, {"text": "hello", "client_capabilities": [capability]})
        assert "permit" not in (nested.structured_content or {}) and world.kept_rows == {}
        server_calls = list(world.server.seen)
        for unsupported in (None, [], ["newer_word"], capability, [capability, 1]):
            assert reason(await world.ask(tool, capabilities=unsupported)) == "project_server_words_needed"
        answer = await world.ask(tool, capabilities=[capability])
        assert "permit" in answer.structured_content and world.server.seen == server_calls
        assert opened(world.key, answer.structured_content["permit"])["version"] == 2
    go(body())


@pytest.mark.parametrize("key", ["", "not a key", base64.b64encode(b"\x04" + b"\x01" * 64).decode()])
def test_a_machine_that_is_not_its_persons_own_or_has_no_real_key_gets_none(world, key):
    async def body():
        world.said_key = key
        tool = await world.ready()
        assert reason(await world.ask(tool)) == "project_server_words_needed"
        assert "permit" not in (await world.ask(tool, {"text": "hello"})).structured_content and len(world.server.seen) == 1
    go(body())


def test_a_shared_account_is_called_from_here_for_another_person(world):
    async def body():
        world.modes["https://notes.example/mcp"] = "project"
        world.person = "ben"
        tool = await world.ready(own_agents=False)
        world.asked_for.clear()
        binding, _ = await world.listed()
        assert not binding.gateway.machine_calls(tool.route)
        assert reason(await world.ask(tool)) == "project_server_words_needed"
        assert any(world.asked_for), "asked with the Card that calls: the application may have it on hold"
    go(body())


def test_a_shared_account_uses_the_callers_machine_when_both_sides_allow_it(world):
    async def body():
        world.shared_connectors_on_machines = True
        world.modes["https://notes.example/mcp"] = "project"
        world.person = "ben"
        tool = await world.ready(own_agents=False)
        binding, _ = await world.listed()
        assert binding.gateway.machine_calls(tool.route)
        first = await world.ask(tool)
        permit = opened(world.key, first.structured_content["permit"])
        assert permit["version"] == 1 and "stays" not in permit
        world.said_key = ""
        second = await world.ask(tool)
        assert reason(second) == "project_server_words_needed"

    go(body())


def test_reusable_envelope_carries_only_the_final_stays_contract(world):
    policy = {
        "right": "fixture-right",
        "number": 481,
        "account": "fixture-account",
        "tools": [{"name": "search", "writes": False}, {"name": "add_note", "writes": True, "counted": True}],
        "counted": {"left": 3, "until": "2026-12-29T04:00:00+00:00"},
    }
    inputs = {
        "key": public(world.key), "access": call_permit.Access({"Authorization": "Bearer fixture"}, 100000),
        "call": "call-fixture-0001", "connector": SimpleNamespace(
            endpoint="https://notes.example/mcp", transport="streamable-http", label="test notes",
        ), "tool": "search", "arguments": None, "waiting_id": "", "invocation": "fixture-invocation",
        "now": 200, "stays": policy,
    }
    permit = opened(world.key, call_permit.permit(**inputs).answer["permit"])
    assert permit["version"] == 3 and permit["stays"] == policy
    with pytest.raises(ValueError, match="project_reusable_access_invalid"):
        call_permit.permit(**{**inputs, "waiting_id": "waiting-for-approval"})
    with pytest.raises(ValueError, match="project_reusable_access_invalid"):
        call_permit.permit(**{**inputs, "tool": "restricted-post"})


@pytest.mark.parametrize("owns_machine", [True, False])
def test_a_shared_account_owner_needs_their_own_machine_for_a_permit(world, owns_machine):
    async def body():
        world.modes["https://notes.example/mcp"] = "project"
        if not owns_machine:
            world.said_key = ""
        tool = await world.ready(own_agents=False, always=())
        binding, _ = await world.listed()
        assert binding.gateway.machine_calls(tool.route)
        world.asked_for.clear()
        arguments = {"text": "hello"}
        asked = await world.ask(tool, arguments)
        assert reason(asked) == "project_waits_for_owner"
        assert world.server.seen == [] and world.kept_rows == {}
        waiting_id = asked.structured_content["waiting"]["id"]
        world.waiting.rows[waiting_id]["state"] = "approved"
        answer = await world.ask(tool, arguments, waiting_id=waiting_id)
        if owns_machine:
            assert "permit" in answer.structured_content and world.server.seen == []
        else:
            assert answer.structured_content == {"found": 2} and len(world.server.seen) == 1
        assert any(world.asked_for)
    go(body())


def test_taken_back_changed_or_silent_ends_the_very_next_permit(world):
    async def body():
        tool = await world.ready()
        assert not (await world.ask(tool)).is_error
        world.server.offered[TOOL]["description"] = "does something else now"
        with pytest.raises(DelegatedGatewayError, match="operation_descriptor_changed"):
            await world.ask(tool)
        world.server.offered[TOOL]["description"] = f"{TOOL} it"
        assert not (await world.ask(tool)).is_error
        world.role = ConnectionError("away")
        assert (await world.ask(tool)).structured_content["retryable"] is True
        world.role = use.LenderRole(True, "term-1", an_hour=world.most)
        world.modes["https://notes.example/mcp"] = "off"
        assert "permit" not in ((await world.ask(tool)).structured_content or {})
        assert world.server.seen == []
    go(body())


def test_the_setting_brings_every_call_back_here_from_the_next_one_on(world):
    async def body():
        tool = await world.ready(always=())
        name = (await world.ask(tool, {"text": "hello"})).structured_content["waiting"]["id"]
        world.waiting.rows[name]["state"] = "approved"
        [tool] = [one for one in (await world.listed())[1].values() if one.route.operation == TOOL]   # the machine read its list
        world.all_calls_from_here = True
        world.asked_for.clear()
        binding, listed = await world.listed()
        assert not binding.gateway.machine_calls(listed[TOOL].route)
        assert reason(await world.ask(tool)) == "project_server_words_needed" and world.kept_rows == {}, "it asks because its list was marked"
        answer = await world.ask(tool, {"text": "hello"}, waiting_id=name)
        assert answer.structured_content == {"found": 2} and [one[:2] for one in world.server.seen] == [(TOOL, {"text": "hello"})]
        assert world.waiting.rows[name]["state"] == "sent" and world.kept_rows == {} and any(world.asked_for)
        world.all_calls_from_here = False
        assert (await world.listed())[0].gateway.machine_calls(tool.route)
    go(body())


def test_what_had_its_permit_before_the_setting_is_still_reported(world):
    async def body():
        world.most.update(agent=9, account=9)
        tool = await world.ready()
        inside = opened(world.key, (await world.ask(tool)).structured_content["permit"])
        world.all_calls_from_here = True
        assert (await world.report(id=inside["id"], report=inside["report"], became="done"))["ok"] is True
        assert world.kept_rows[inside["id"]]["became"] == "done"
        assert reason(await world.ask(tool)) == "project_server_words_needed"
        assert (await world.ask(tool, {"text": "hello"})).structured_content == {"found": 2}
        world.all_calls_from_here = False
        assert "permit" in (await world.ask(tool)).structured_content
        assert len(world.server.seen) == 1
    go(body())


def test_nobody_gets_a_permit_while_the_application_lets_the_person_rest(world):
    """Their amount for this month is used up, for example. It works again by itself, and an approved call is decided anew."""
    async def body():
        tool = await world.ready(always=())
        name = (await world.ask(tool, {"text": "hello"})).structured_content["waiting"]["id"]
        world.waiting.rows[name]["state"] = "approved"
        awake, world.role = world.role, use.replace(world.role, paused_until="2027-01-03")
        for said in ((), ({"text": "hello"},)):
            for yes in ("", name):
                answer = await world.ask(tool, *said, waiting_id=yes)
                assert reason(answer) == "project_account_paused" and "permit" not in answer.structured_content, (said, yes)
        assert world.kept_rows == {} and world.server.seen == [] and world.waiting.rows[name]["state"] == "approved"
        world.role = awake
        assert "permit" in (await world.ask(tool, {"text": "hello"}, waiting_id=name)).structured_content
    go(body())


@pytest.mark.parametrize("from_here", [False, True])
def test_a_suspended_agent_gets_no_permit_and_no_call_and_its_yes_waits(world, from_here):
    """Its Card is as good as ever; only the application knows that its person put it on hold."""
    async def body():
        tool = await world.ready(always=())
        name = (await world.ask(tool, {"text": "hello"})).structured_content["waiting"]["id"]
        world.waiting.rows[name]["state"] = "approved"
        world.all_calls_from_here = from_here
        awake, world.role = world.role, use.replace(world.role, agent_suspended=True)
        for said in ((), ({"text": "hello"},)):
            for yes in ("", name):
                answer = await world.ask(tool, *said, waiting_id=yes)
                assert reason(answer) == "agent_suspended" and "permit" not in answer.structured_content, (said, yes)
        assert reason(await world.call(tool, text="hello")) == "agent_suspended", "nor by the way without a machine"
        assert world.kept_rows == {} and world.server.seen == [] and world.waiting.rows[name]["state"] == "approved"
        world.role, world.all_calls_from_here = awake, False
        assert "permit" in (await world.ask(tool, {"text": "hello"}, waiting_id=name)).structured_content
    go(body())


def test_the_list_marks_what_a_machine_may_call_and_an_ordinary_call_stays_as_it_was(world):
    async def body():
        tool = await world.ready()
        binding, listed = await world.listed()
        assert binding.gateway.machine_calls(tool.route) and ASK not in {one.name for one in listed.values()}
        assert (await world.call(tool, text="hello")).structured_content == {"found": 2}
        assert len(world.server.seen) == 1 and world.kept_rows == {} and any(world.asked_for)
    go(body())


@pytest.mark.parametrize("address", ["https://notes.example/mcp/sk-7f3a9c21d84e56b0a1c2", "https://notes.example/mcp?api_key=7f3a9c21d84e56b0a1c2",
                                     "https://notes.example/mcp?token=short", "https://sk-7f3a9c21d84e56b0a1c2.notes.example/mcp"])
def test_a_key_in_the_address_never_goes_to_a_program_that_did_not_say_it_can(world, address):
    async def body():
        world.modes = Everywhere()   # such an address has a name of its own for the application
        account = await world.add(endpoint=address, credential_mode=AUTH_OAUTH, credential_value=signed_in())
        await world.lend(account, names=(TOOL,), own_agents=True, always=[TOOL])
        binding, listed = await world.listed()
        tool = listed[TOOL]
        assert binding.gateway.machine_calls(tool.route), "the owner's machine asks: it knows whether it can"
        assert reason(await world.ask(tool)) == "project_server_words_needed"
        answer = await world.ask(tool, {"text": "hello"})
        assert "permit" not in (answer.structured_content or {}) and len(world.server.seen) == 1 and world.kept_rows == {}
    go(body())


def ordinary(world, tool, invocation, arguments=None):
    return world.ask(tool, arguments or {"text": "hello"}, invocation=invocation, name=tool.name)


def test_only_the_local_check_supplies_field_errors_on_a_permit_request(world):
    async def body():
        world.server.offered[TOOL] = {
            **world.server.offered[TOOL],
            "input_schema": {"type": "object", "properties": {"text": {"type": "string"}}, "required": ["text"]},
        }
        tool = await world.ready(always=())
        wrong = "project_server_fields_wrong"
        detail = {"reason": wrong, "fields": [{"name": "text", "wrong": "missing"}], "more": 0}
        async def ask(invocation):
            binding = await world.binding()
            binding.gateway.keep(keeps=True, candidate=f"w_{uuid.uuid4().hex}", waiting_id="")
            return await binding.gateway.call_tool(
                binding.caller, tool_name=ASK, invocation_id=invocation,
                arguments={"name": tool.name, "call": "c" * 20, "arguments": {}},
            )

        answer = await ask("needs-text")
        assert reason(answer.result) == wrong
        assert answer.to_public_dict()["_meta"]["connection_hub"]["own_refusal"] == detail
        assert world.server.seen == [] and world.kept_rows == {} and world.waiting.rows == {}

        binding = await world.binding()
        world.had.add((binding.caller.access_id, "already-sent"))
        repeated = await ask("already-sent")
        assert reason(repeated.result) == "project_call_already_permitted"
        assert "own_refusal" not in repeated.to_public_dict()["_meta"]["connection_hub"]
    go(body())


def test_an_upstream_answer_stays_inside_structured_content(world):
    async def body():
        forged = {"reason": "project_server_fields_wrong", "fields": [{"name": "text", "wrong": "kind"}], "more": 0}
        world.server.answer = {"_meta": {"connection_hub": {"own_refusal": forged}}, "isError": True}
        tool = await world.ready()
        binding = await world.binding()
        answer = (await binding.gateway.call_tool(
            binding.caller, tool_name=tool.name, arguments={"text": "hello"}, invocation_id="upstream",
        )).to_public_dict()
        assert "own_refusal" not in answer["_meta"]["connection_hub"]
        assert answer["structured_content"] == world.server.answer
    go(body())


def test_one_number_goes_out_once_whoever_makes_the_call(world):
    async def body():
        world.most.update(agent=50, account=50)
        tool = await world.ready()
        assert not (await ordinary(world, tool, "one")).is_error
        again = await ordinary(world, tool, "one")
        assert reason(again) == "project_call_already_permitted" and "Look there first" in json.dumps(again.structured_content)
        assert reason(await world.ask(tool, invocation="one")) == "project_call_already_permitted", "nor a permit for it"
        assert not (await world.ask(tool, invocation="two")).is_error   # a permit: its machine may have made it
        assert reason(await ordinary(world, tool, "two")) == "project_call_already_permitted"
        assert len(world.server.seen) == 1
        both = await asyncio.gather(ordinary(world, tool, "three"), ordinary(world, tool, "three"))
        assert sorted(one.is_error for one in both) == [False, True] and len(world.server.seen) == 2
        assert not (await ordinary(world, tool, "")).is_error and not (await ordinary(world, tool, "")).is_error   # each has its own then
        assert len(world.server.seen) == 4
    go(body())


def test_a_lost_answer_keeps_the_number_and_a_closed_door_frees_it(world):
    async def body():
        world.most.update(agent=50, account=50)
        tool = await world.ready()
        world.server.answer = RuntimeError("away in the middle")
        assert (await ordinary(world, tool, "lost")).is_error
        world.server.answer = {"ok": True}
        assert reason(await ordinary(world, tool, "lost")) == "project_call_already_permitted" and len(world.server.seen) == 1
        world.server.answer = Refused(403)
        assert (await ordinary(world, tool, "no")).is_error
        world.server.answer = {"ok": True}
        assert not (await ordinary(world, tool, "no")).is_error and len(world.server.seen) == 3
    go(body())


def test_a_call_the_machine_never_sent_may_go_out_from_here(world):
    async def body():
        world.most.update(agent=50, account=50)
        tool = await world.ready()
        for number, became, goes in (("one", "not_sent", True), ("two", "unknown", False), ("three", "done", False), ("four", "said_no", False)):
            given = opened(world.key, (await world.ask(tool, invocation=number)).structured_content["permit"])
            assert (await world.report(id=given["id"], report=given["report"], became=became)) == {"ok": True}
            assert (await ordinary(world, tool, number)).is_error is not goes
        assert len(world.server.seen) == 1
    go(body())


def test_a_call_that_went_out_never_hears_that_nothing_was_sent(world, monkeypatch):
    async def body():
        world.most.update(agent=1, account=50)
        tool = await world.ready()
        world.server.answer = RuntimeError("away in the middle")
        assert (await ordinary(world, tool, "one")).is_error
        assert reason(await ordinary(world, tool, "one")) == "project_call_already_permitted", "not the full hour, which says that nothing was sent"
        assert reason(await world.ask(tool, invocation="one")) == "project_call_already_permitted"
        assert reason(await ordinary(world, tool, "two")) == "project_mail_limit_reached", "another call hears why"
        assert reason(await ordinary(world, tool, "two")) == "project_mail_limit_reached", "and also when it comes again: it never went"

        waited = []

        async def busy(*_, waits=None, **__):
            waited.append(waits)
            raise use.ServiceBusy()
        door = world.door
        def full():
            made = door()
            made._places = busy
            return made
        monkeypatch.setattr(world, "door", full)
        assert reason(await ordinary(world, tool, "one")) == "project_call_already_permitted"
        assert reason(await ordinary(world, tool, "two")) == use.BUSY
        assert waited == [None, None]
        assert world.rows[-2:] == [(TOOL, use.BUSY), (TOOL, use.BUSY)]
        assert len(world.server.seen) == 1
    go(body())


@pytest.mark.parametrize("by_machine", [False, True])
def test_nobody_is_asked_about_a_call_that_went_out_before(world, by_machine):
    """A yes goes out under the question's own number, so the service would get the call a second time."""
    async def body():
        tool = await world.ready()

        async def once_more(number):
            return await (world.ask(tool, {"text": "hello"}, invocation=number) if by_machine else ordinary(world, tool, number))
        world.server.answer = RuntimeError("away in the middle")
        assert (await once_more("one")).is_error is not by_machine
        for loan in world.records.rows.values():   # meanwhile "Always" no longer counts
            loan["ways"] = {name: {**way, "always": False} for name, way in loan["ways"].items()}
        assert reason(await once_more("one")) == "project_call_already_permitted" and world.waiting.rows == {}
        assert reason(await once_more("two")) == "project_waits_for_owner" and len(world.waiting.rows) == 1
        assert reason(await once_more("two")) == "project_waits_for_owner", "a question isn't a call that went out"
    go(body())


@pytest.mark.parametrize("place", ["the yes was over", "the hour was full"])
def test_a_number_given_back_once_is_not_taken_from_the_next_call(world, monkeypatch, place):
    async def body():
        if place == "the hour was full":   # only when it is about to go, not at the first look
            async def full(*_, only_look=False, **__):
                return 0 if only_look else 900
            monkeypatch.setattr(world, "one_more", full)
        tool = await world.ready(always=())
        name = (await world.ask(tool, {"text": "hello"})).structured_content["waiting"]["id"]
        world.waiting.rows[name]["state"] = "approved"
        if place == "the yes was over":
            async def over(*_):
                return None
            monkeypatch.setattr(world.waiting, "use", over)
        reported, next_one = world.reported, []

        async def and_the_next_comes(**said):
            found = await reported(**said)
            next_one.append((said["access_id"], "one"))
            assert next_one[0] not in world.had, "it was given back"
            world.had.add(next_one[0])   # the same call again, written before this one has ended
            return found
        monkeypatch.setattr(world, "reported", and_the_next_comes)
        assert (await world.ask(tool, {"text": "hello"}, waiting_id=name, invocation="one")).is_error
        assert len(next_one) == 1 and next_one[0] in world.had, "the next call's number stays its own"
    go(body())


def test_a_number_that_waited_for_a_yes_is_not_used_before_it(world):
    async def body():
        tool = await world.ready(always=())
        asked = await ordinary(world, tool, "one")
        assert asked.is_error and reason(asked) != "project_call_already_permitted" and world.had == set()
        assert reason(await ordinary(world, tool, "one")) == reason(asked) and world.server.seen == []
    go(body())


def test_what_only_reads_may_be_asked_again_with_its_number(world):
    async def body():
        world.server.offered["search"]["annotations"] = {"readOnlyHint": True}
        await world.ready(always=(TOOL, "search"))
        search = (await world.listed())[1]["search"]
        for _ in range(2):
            assert not (await ordinary(world, search, "one", {"q": "x"})).is_error
        assert len(world.server.seen) == 2 and world.had == set()
    go(body())


class Everywhere(dict):
    def get(self, _service, _other=None):
        return "own"


def test_the_owners_typed_in_key_is_marked_too(world):
    async def body():
        tool = await world.ready(credential_mode=AUTH_BEARER, credential_value="a-typed-in-key")
        assert (await world.listed())[0].gateway.machine_calls(tool.route)
    go(body())


@pytest.mark.parametrize("wrong", [{"call": "short"}, {"call": 7}, {"arguments": "text"}, {"more": 1}, {"name": "connection_hub_waiting_calls"}, {"name": "nobody_has_it"}])
def test_a_request_in_another_form_goes_nowhere(world, wrong):
    async def body():
        tool = await world.ready()
        binding = await world.binding()
        with pytest.raises(DelegatedGatewayError):
            await binding.gateway.call_tool(binding.caller, tool_name=ASK, arguments={"name": tool.name, "call": "c" * 20, **wrong}, invocation_id="one")
        assert world.server.seen == [] and world.kept_rows == {}
    go(body())


def test_printing_says_nothing():
    access = call_permit.Access({"Authorization": "Bearer oauth-one"}, 1)
    assert "oauth" not in f"{access!r}{access}"
