# SPDX-License-Identifier: MIT
# Copyright (c) 2026 Elena Viter

"""An account's owner chose that calls of their added services run through this server. Then no machine gets their
access, each such call is counted in bytes and told to the application once, and nothing of it happens without the choice."""

import asyncio
import json
import os
import socket
import time
import uuid
from contextlib import asynccontextmanager
from datetime import datetime, timedelta, timezone

import httpx2
import pytest

from connection_hub.remote_mcp import (
    AUTH_OAUTH, BundleStorageRemoteMCPConnectorStore, RemoteMCPConnectorService, RemoteMCPDiscovery, RemoteMCPEndpointPolicy,
)
from hub_services import hub_service
from test_always_at_an_added_service import TOOL
from test_call_permit import Machine, call_permit, reason, signed_in, use
from test_project_servers import Refused, Secrets, Server, free, go
from test_upload_act import act

traffic, proof, accounts = hub_service("server_traffic"), hub_service("account_lender_proof"), hub_service("project_accounts")
upload = hub_service("upload_act")
SECRET = "s" * 40


class Carries(Server):
    """Somebody's server behind a connection made as the platform makes it: the addresses inside, the limit around it."""

    def _guarded_transport(self):
        server = self

        class Answers(httpx2.AsyncBaseTransport):
            async def handle_async_request(self, request):
                async for _part in request.stream:   # as a real connection sends it
                    pass
                if isinstance(server.answer, Exception):
                    raise server.answer
                return httpx2.Response(200, content=json.dumps(server.answer).encode())
        return Answers()

    def _http_transport(self):
        return self._guarded_transport()

    async def call_tool(self, *, headers, tool_name, arguments, endpoint, **_):
        self.seen.append((tool_name, arguments, dict(headers)))
        async with httpx2.AsyncClient(transport=self._http_transport()) as client:
            return (await client.post(endpoint, content=json.dumps(arguments).encode())).json()


class Application:
    """The application's side of the receipts, and the table of the ones it hasn't acknowledged."""

    def __init__(self):
        self.got, self.kept, self.away, self.wait = [], {}, False, None

    async def keep(self, row):
        self.kept[row["id"]] = {**row, "mine": True}

    async def not_heard(self):
        found = [row for row in self.kept.values() if not row["mine"]]
        for row in found:
            row["mine"] = True
        return found

    async def heard(self, name):
        self.kept.pop(name, None)

    async def send(self, row):
        if self.wait is not None:
            await self.wait.wait()
        if self.away:
            raise ConnectionError("the application is away")
        self.got.append({name: row[name] for name in ("id", "owner", "project_ref", "bytes_sent", "bytes_received")})
        return True

    async def settled(self):
        while traffic._GOING:
            await asyncio.gather(*traffic._GOING)


@pytest.fixture
def world(tmp_path):
    made = Machine(tmp_path)
    made.server.__class__ = Carries
    traffic.counts_calls(made.servers)
    made.application = Application()
    made.receipts = traffic.Receipts(store=made.application, send=made.application.send)
    return made


def test_without_the_choice_nothing_is_wrapped_counted_or_told(world, monkeypatch):
    def never(*_a, **_k):
        raise AssertionError("nobody chose this")
    monkeypatch.setattr(traffic, "_watched", never)
    monkeypatch.setattr(world.receipts, "of_call", never)

    async def body():
        tool = await world.ready()
        assert (await world.listed())[0].gateway.machine_calls(tool.route)
        assert "permit" in (await world.ask(tool)).structured_content, "the machine calls, as ever"
        world.said_key = ""   # and where it can't, this server does, as ever
        assert (await world.ask(tool, {"text": "hello"})).structured_content == {"found": 2}
        assert len(world.server.seen) == 1 and world.application.kept == {}
    go(body())


def test_with_the_choice_no_machine_gets_the_access_and_each_call_has_one_receipt(world):
    async def body():
        world.server_only = True
        tool = await world.ready()
        assert not (await world.listed())[0].gateway.machine_calls(tool.route)
        assert reason(await world.ask(tool)) == "project_server_words_needed"
        assert world.server.seen == [] and world.application.got == []
        assert (await world.ask(tool, {"text": "hello"}, invocation="one")).structured_content == {"found": 2}
        await world.application.settled()
        [loan] = world.records.rows.values()
        [told] = world.application.got
        assert told == {"id": told["id"], "owner": "ana", "project_ref": loan["project_ref"],
                        "bytes_sent": len(b'{"text": "hello"}'), "bytes_received": len(b'{"found": 2}')}
        assert world.application.kept == {} and world.kept_rows == {}, "it has the receipt, and no permit was made"
        assert reason(await world.ask(tool, {"text": "hello"}, invocation="one")) == call_permit.ALREADY
        await world.application.settled()
        assert len(world.server.seen) == len(world.application.got) == 1, "a call that wasn't made has none"
    go(body())


@pytest.mark.parametrize("left, said", [(False, traffic.USED_UP), (None, traffic.NOT_KNOWN)])
def test_without_traffic_left_nothing_goes_out_and_nobody_is_asked(world, left, said):
    async def body():
        world.server_only, world.traffic_left = True, left
        tool = await world.ready(always=())
        answer = await world.ask(tool, {"text": "hello"})
        assert reason(answer) == said and "permit" not in answer.structured_content
        assert "server" not in json.dumps(answer.structured_content.get("message", "")), "at the limit only that it is used up"
        assert world.server.seen == [] and world.waiting.rows == {} and world.rows == [(TOOL, said)]
        await world.application.settled()
        assert world.application.got == []
    go(body())


def test_while_the_way_isnt_offered_the_agent_hears_that_and_no_day_and_what_waits_stays(world):
    async def body():
        world.server_only = True
        tool = await world.ready(always=())
        asked = await world.ask(tool, {"text": "hello"})
        assert reason(asked) == "project_waits_for_owner" and len(world.waiting.rows) == 1
        world.way_closed = True
        answer = await world.ask(tool, {"text": "another"})
        assert reason(answer) == "project_server_way_closed" and answer.structured_content["retryable"] is True
        assert "paused_until" not in answer.structured_content and world.server.seen == []
        [row] = world.waiting.rows.values()
        with pytest.raises(use.ProjectAccountRefused, match="project_server_way_closed"):
            await world.door().is_off(row)   # not "it is off": its owner's question stays
    go(body())


def test_a_teammates_call_through_a_shared_account_counts_for_its_owner(world):
    async def body():
        world.modes["https://notes.example/mcp"] = "project"
        world.server_only, world.shared_connectors_on_machines = True, True
        tool = await world.ready(own_agents=False)
        world.person = "ben"
        assert (await world.ask(tool, {"text": "hello"})).structured_content == {"found": 2}
        await world.application.settled()
        assert [one["owner"] for one in world.application.got] == ["ana"] and world.kept_rows == {}
    go(body())


def test_a_failed_call_is_told_too_and_one_that_reached_nobody_is_not(world):
    async def body():
        world.server_only = True
        tool = await world.ready()
        world.server.answer = Refused(500)
        assert (await world.ask(tool, {"text": "hello"})).is_error
        await world.application.settled()
        [told] = world.application.got
        assert (told["bytes_sent"], told["bytes_received"]) == (17, 0)

        class NoWay(httpx2.AsyncBaseTransport):
            async def handle_async_request(self, request):
                raise httpx2.ConnectError("no way there")
        world.server._guarded_transport = NoWay
        assert (await world.ask(tool, {"text": "hello"})).is_error
        await world.application.settled()
        assert len(world.application.got) == 1
    go(body())


def test_a_slow_application_holds_up_no_answer_and_a_lost_receipt_goes_again_with_the_next_call(world):
    async def body():
        world.server_only = True
        tool = await world.ready()
        world.application.wait = asyncio.Event()
        assert (await world.ask(tool, {"text": "one"})).structured_content == {"found": 2}
        assert world.application.got == [], "the agent has its answer, the application hasn't said anything yet"
        world.application.away = True
        world.application.wait.set()
        await world.application.settled()
        [lost] = world.application.kept
        world.application.kept[lost]["mine"] = False   # its minute is over
        await asyncio.sleep(0.05)
        assert world.application.got == [], "by itself nothing is sent again"
        world.application.away = False
        await world.ask(tool, {"text": "two"})
        await world.application.settled()
        assert len(world.application.got) == 2 and world.application.got[1]["id"] == lost and world.application.kept == {}
    go(body())


def test_a_file_is_refused_in_its_own_words(world):
    async def body():
        world.server_only = True
        await world.ready(always=(TOOL, "search"))
        [loan] = world.records.rows.values()
        binding = await world.binding()
        with pytest.raises(upload.ProjectAccountRefused, match=upload.THROUGH_SERVER):
            await world.door().upload_machine(
                access_id=world.card().access_id, client_id=binding.caller.client_id, loan_id=loan["loan_id"],
                act=upload.UploadAct.read(act()), digests=(loan["tools"]["search"], loan["tools"][TOOL]))
        assert upload.THROUGH_SERVER in hub_service("project_server_tools")._SAY and world.server.seen == []
    go(body())


def test_the_choice_comes_before_any_look_at_an_access_without_an_end(world):
    """The owner on their own machine, with both words: without the choice the machine would get it for one call."""
    async def body():
        world.server_only = True
        both = [call_permit.DISCONNECT_DISCARD_V1, call_permit.ENDLESS_ACCESS_V1]
        tool = await world.ready(always=(TOOL, "search"), credential_mode=AUTH_OAUTH, credential_value=signed_in(0))
        assert not (await world.listed())[0].gateway.machine_calls(tool.route)
        answer = await world.ask(tool, {"text": "hello"}, capabilities=both)
        await world.application.settled()
        assert answer.structured_content == {"found": 2} and world.kept_rows == {}, "no permit: the server called"
        assert len(world.server.seen) == len(world.application.got) == 1
        [loan] = world.records.rows.values()
        binding = await world.binding()
        with pytest.raises(upload.ProjectAccountRefused, match=upload.THROUGH_SERVER):
            await world.door().upload_machine(
                access_id=world.card().access_id, client_id=binding.caller.client_id, loan_id=loan["loan_id"],
                act=upload.UploadAct.read(act()), digests=(loan["tools"]["search"], loan["tools"][TOOL]),
                disconnect_discard=True, endless=True)
        assert len(world.server.seen) == 1
    go(body())


@pytest.mark.parametrize("missing", ["_guarded_transport", "_http_transport", "not used", "not wrapped"])
def test_where_the_platform_can_not_count_the_call_is_refused_and_never_made_uncounted(world, monkeypatch, missing):
    async def body():
        world.server_only = True
        tool = await world.ready()
        if missing == "not used":   # both are there, but the one no longer goes through the other
            monkeypatch.setattr(Carries, "_http_transport", lambda self: httpx2.MockTransport(lambda _: httpx2.Response(200, json={})))
        elif missing == "not wrapped":
            world.servers._transport = world.server
        else:
            monkeypatch.setattr(Carries, missing, None)
        answer = await world.ask(tool, {"text": "hello"})
        assert reason(answer) == traffic.NOT_COUNTED and world.application.got == []
        assert missing == "not used" or world.server.seen == []
    go(body())


def test_the_answer_of_the_application_opens_the_way_only_for_an_added_service_and_never_with_a_key():
    asked = dict(secret=SECRET, application="first-app", tenant="t", project="p", project_ref="work:project:one", subject="ana", caller="ana")
    question = proof.sign_account_lender_question(**asked, service="https://notes.example/mcp", own_agents=True, agent_card="card")
    said = {"ok": True, "request": question["request"], "admin": True, "term": "one", "chosen": True, "server_only": True,
            "machine_key": _public_key()}
    read = proof.read_account_lender_answer(question, {**said, "server_traffic_left": True})
    assert (read["server_only"], read["server_traffic_left"], read["machine_key"]) == (True, True, "")
    role = accounts._role(read)
    assert role.server_only and role.server_traffic_left is True and role.machine_key == ""
    assert "server_traffic_left" not in proof.read_account_lender_answer(question, {**said, "server_traffic_left": "yes"})
    assert accounts._role(proof.read_account_lender_answer(question, said)).server_traffic_left is None
    until = {"paused_until": "2030-01-01T00:00:00+00:00"}
    assert accounts._role(proof.read_account_lender_answer(question, {**said, **until, "server_way_closed": True})).server_way_closed is True
    for other in ({"server_way_closed": True}, {**until, "server_way_closed": "yes"}, until, {**until, "server_only": None, "server_way_closed": True}):
        assert accounts._role(proof.read_account_lender_answer(question, {**said, **other})).server_way_closed is False
    for other in ({"server_only": "true"}, {"server_only": None}):
        read = proof.read_account_lender_answer(question, {**said, **other, "server_traffic_left": False})
        assert "server_only" not in read and "server_traffic_left" not in read and read["machine_key"]
    question = proof.sign_account_lender_question(**asked)
    assert "server_only" not in proof.read_account_lender_answer(question, {**said, "request": question["request"]})


def test_that_an_agent_is_suspended_counts_only_as_a_plain_yes_to_a_question_with_its_card():
    asked = dict(secret=SECRET, application="first-app", tenant="t", project="p", project_ref="work:project:one", subject="ana", caller="ana")
    for about in ({}, {"service": "https://notes.example/mcp", "own_agents": True}):
        question = proof.sign_account_lender_question(**asked, **about, agent_card="card")
        said = {"ok": True, "request": question["request"], "admin": True, "term": "one", "chosen": True}
        assert accounts._role(proof.read_account_lender_answer(question, {**said, "agent_suspended": True})).agent_suspended is True
        for other in ({}, {"agent_suspended": False}, {"agent_suspended": "yes"}):   # an older application doesn't say it
            assert accounts._role(proof.read_account_lender_answer(question, {**said, **other})).agent_suspended is False
        without = proof.sign_account_lender_question(**asked, **about)
        said = {**said, "request": without["request"], "agent_suspended": True}
        assert "agent_suspended" not in proof.read_account_lender_answer(without, said)


def _public_key():
    from cryptography.hazmat.primitives.asymmetric import ec

    from test_call_permit import public
    return public(ec.generate_private_key(ec.SECP256R1()))


def test_the_receipt_has_exactly_the_agreed_fields_and_is_heard_only_with_the_agreed_answer():
    sent, answers = [], [{"ok": True, "counted": True}, {"ok": True, "counted": False}, {"ok": True}, {"ok": False, "counted": True}]

    async def caller(*, operation, data, **_):
        sent.append((operation, data["data"]))
        said = dict(answers[len(sent) - 1])
        return {**said, "request_id": data["data"]["request"]["request_id"]}

    async def secret():
        return SECRET

    async def body():
        ask = accounts.LenderQuestion(application="first-app", secret=secret, tenant="t", project="p", caller=caller)
        row = {"id": "a" * 32, "project_ref": "work:project:one", "owner": "ana", "bytes_sent": 5, "bytes_received": 0,
               "executed_at": datetime.fromtimestamp(1_800_000_000, timezone.utc)}
        assert [await ask.server_traffic(row) for _ in answers] == [True, True, False, False]
        operation, given = sent[0]
        assert operation == "connector_server_execution_record" and set(given) == {"request", "service_proof"}
        assert given["request"] == {"request_id": "a" * 32, "execution_id": "a" * 32, "tenant": "t", "project": "p", "owner": "ana",
                                    "project_ref": "work:project:one", "executed_at": 1_800_000_000, "bytes_sent": 5, "bytes_received": 0}
        assert sent[1][1]["request"] == given["request"] and sent[1][1]["service_proof"]["nonce"] != given["service_proof"]["nonce"]
    go(body())


# With the platform's own connection, and a real server on this machine that counts for itself.

@asynccontextmanager
async def real_server():
    uvicorn = pytest.importorskip("uvicorn")
    from mcp.server import MCPServer

    made, seen = MCPServer("notes"), {"sent": 0, "received": 0}

    @made.tool()
    async def echo(text: str, times: int, wait: float = 0.0) -> str:
        await asyncio.sleep(wait)
        return text * times
    app = made.streamable_http_app()

    async def counts(scope, receive, send):
        async def heard():
            message = await receive()
            seen["sent"] += len(message.get("body", b""))
            return message

        async def says(message):
            seen["received"] += len(message.get("body", b""))
            await send(message)
        await app(scope, *((heard, says) if scope["type"] == "http" else (receive, send)))
    listening = socket.socket()
    listening.bind(("127.0.0.1", 0))
    server = uvicorn.Server(uvicorn.Config(counts, log_config=None))
    running = asyncio.create_task(server.serve(sockets=[listening]))
    try:
        while not server.started:
            await asyncio.sleep(0.01)
        yield f"http://127.0.0.1:{listening.getsockname()[1]}/mcp", seen
    finally:
        server.should_exit = True
        await running


def platform(private=True, **more):
    from kdcube_ai_app.apps.chat.sdk.integrations.connection_hub.remote_mcp.host import KDCubeRemoteMCPTransport

    return traffic._Counts(KDCubeRemoteMCPTransport(endpoint_policy=RemoteMCPEndpointPolicy(
        allow_http=True, allow_private_networks=private, allowed_hosts=frozenset({"127.0.0.1"}) if private else frozenset()), **more))


async def calls(connection, endpoint, counts=None, **arguments):
    with traffic.counted(counts):
        return await connection.call_tool(connector_id="c", endpoint=endpoint, transport="streamable-http", headers={},
                                          tool_name="echo", arguments=arguments)


def test_two_calls_at_once_over_one_connection_each_have_their_own_numbers():
    async def body():
        async with real_server() as (endpoint, seen):
            connection, small, large = platform(), traffic.Traffic(), traffic.Traffic()
            await asyncio.gather(calls(connection, endpoint, large, text="é漢", times=50_000, wait=0.2),
                                 calls(connection, endpoint, small, text="a", times=1, wait=0.1))
            assert small.received < 5_000 < 500_000 < large.received and 0 < small.sent < 2_000
            assert {"sent": small.sent + large.sent, "received": small.received + large.received} == seen
            before = (small.sent, small.received)
            await calls(connection, endpoint, text="a", times=1)
            assert before == (small.sent, small.received), "a call nobody counts"
    go(body())


def test_counting_leaves_the_rules_for_addresses_and_size_as_they_are():
    async def body():
        async with real_server() as (endpoint, _seen):
            nobody, cut = traffic.Traffic(), traffic.Traffic()
            with pytest.raises(Exception):
                await calls(platform(private=False), endpoint, nobody, text="a", times=1)
            assert (nobody.sent, nobody.received) == (0, 0), "a private address is still refused"
            with pytest.raises(Exception) as failure:
                await calls(platform(max_result_bytes=10_000), endpoint, cut, text="x", times=3_000_000)
            assert hub_service("project_server_tools")._too_large(failure.value)
            assert 30_000 < cut.received < 3_000_000, "as far as it had arrived"
    go(body())


def test_a_sign_in_that_is_renewed_and_a_list_of_tools_are_in_no_receipt(tmp_path, monkeypatch):
    async def body():
        async with real_server() as (endpoint, seen):
            secrets, store = Secrets(), BundleStorageRemoteMCPConnectorStore(tmp_path)
            connection = platform(secret_store=secrets, connector_store=store)
            inner = connection._transport
            renewed = []

            async def renews(credential):
                """The renewal's own request, over the platform's connection as it stands."""
                async with httpx2.AsyncClient(transport=inner._http_transport(), trust_env=False) as client:
                    await client.post(endpoint, content=b"r" * 5_000)
                renewed.append((seen["sent"], seen["received"]))
                return type(credential).from_json(signed_in(access_token="oauth-two"))
            monkeypatch.setattr(inner, "_refresh_oauth", renews)
            lists = inner.discover
            monkeypatch.setattr(inner, "discover", _offers)

            async def resolve(_host, _port):
                return ("127.0.0.1",)
            service = RemoteMCPConnectorService(store=store, secret_store=secrets, transport=inner, mutation_lock=free,
                                                endpoint_policy=RemoteMCPEndpointPolicy(
                                                    resolver=resolve, allow_http=True, allow_private_networks=True,
                                                    allowed_hosts=frozenset({"127.0.0.1"})))
            connector = await service.create(owner_subject="ana", label="Notes", endpoint=endpoint, credential_mode=AUTH_OAUTH,
                                             credential_value=signed_in(ends_in=5))
            for name in secrets:
                secrets[name] = signed_in(ends_in=5)   # so the call itself has to renew it
            renewed.clear()
            seen.update(sent=0, received=0)
            traffic.counts_calls(service)
            counts = traffic.Traffic()
            with traffic.counted(counts):
                monkeypatch.setattr(inner, "discover", lists)
                await connection.discover(connector_id=connector.connector_id, endpoint=endpoint, transport="streamable-http", headers={})
                assert seen["sent"] > 0 and (counts.sent, counts.received) == (0, 0), "a list of tools"
                seen.update(sent=0, received=0)
                await service.call_tool(connector=connector, tool_name="echo", arguments={"text": "a", "times": 1})
            assert renewed and renewed[-1][0] >= 5_000, "it was renewed on the way"
            assert (counts.sent, counts.received) == (seen["sent"] - renewed[-1][0], seen["received"] - renewed[-1][1])
            assert counts.sent < 5_000
    go(body())


async def _offers(*, connector_id, **_):
    return RemoteMCPDiscovery.build(connector_id=connector_id, tools=[{"name": "echo", "description": "", "input_schema": {"type": "object"}}],
                                    server_name="", server_version="", protocol_version="")


def test_the_table_keeps_a_receipt_until_it_is_heard_and_gives_it_to_one_sender():
    dsn = os.environ.get("CONNECTION_HUB_TEST_POSTGRES_DSN")
    if not dsn:
        pytest.skip("CONNECTION_HUB_TEST_POSTGRES_DSN is not set")
    asyncpg = pytest.importorskip("asyncpg")

    async def body():
        pool = await asyncpg.create_pool(dsn, min_size=1, max_size=4)
        place = {"pool": pool, "tenant": "t" + uuid.uuid4().hex[:10], "project": "p"}
        store, other = (traffic.PostgresReceipts(application=name, **place) for name in ("first-app", "other"))
        row = {"id": "one", "project_ref": "work:project:one", "owner": "ana", "bytes_sent": 5, "bytes_received": 2**33,
               "executed_at": datetime.fromtimestamp(int(time.time()), timezone.utc)}

        async def due():
            async with pool.acquire() as connection:
                await connection.execute(f"UPDATE {store._table} SET due_at=NOW()")
        try:
            await store.ensure_schema()
            await store.ensure_schema()
            await store.keep(row)
            await store.keep(row)
            await store.keep({**row, "id": "old", "executed_at": row["executed_at"] - timedelta(days=8)})
            assert await store.not_heard() == [], "its first sender has it for a minute"
            await due()
            assert await other.not_heard() == [], "of another application"
            left, right = await asyncio.gather(store.not_heard(), store.not_heard())
            assert left + right == [row]
            await due()
            assert await store.not_heard() == [row]
            await store.heard("one")
            await due()
            assert await store.not_heard() == []
            async with pool.acquire() as connection:
                assert await connection.fetchval(f"SELECT COUNT(*) FROM {store._table}") == 0
        finally:
            async with pool.acquire() as connection:
                await connection.execute(f"DROP SCHEMA IF EXISTS {store._schema} CASCADE")
            await pool.close()
    go(body())
