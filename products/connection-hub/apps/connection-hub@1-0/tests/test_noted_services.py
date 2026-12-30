# SPDX-License-Identifier: MIT
# Copyright (c) 2026 Elena Viter

"""What an agent's person connected straight to it brings texts of others too: that is kept before the call."""

import asyncio
import os
import uuid
from types import SimpleNamespace

import pytest

from hub_services import hub_service

noted, use, door = hub_service("noted_services"), hub_service("project_account_use"), hub_service("project_server_use")
GIVEN_TO = {"kdcube_machine_id": "m1", "kdcube_agent_session_id": "s1"}


class Service:
    """A connector service: what it is asked, in order."""

    def __init__(self, steps):
        self.steps, self.connectors = steps, ["one"]

    async def call_tool(self, **asked):
        self.steps.append(("called", asked["tool_name"]))
        return {"text": "from others"}

    async def send(self, **_asked):
        self.steps.append(("called", "send"))

    get_task = cancel_task = reply = something_new = send

    async def observe(self, _connector):
        self.steps.append(("observed", ""))

    get = list = task_owned_by = context_owned_by = observe


def test_it_is_kept_before_each_answer_and_a_list_counts_nothing():
    async def body():
        steps = []

        async def note():
            steps.append(("noted", ""))
        service = noted.NotedService(Service(steps), note)
        for name in ("get", "list", "observe", "task_owned_by", "context_owned_by"):
            steps.clear()
            await getattr(service, name)("one")
            assert service.connectors == ["one"] and steps == [("observed", "")], name
        assert await service.call_tool(connector="one", tool_name="search", arguments={}) == {"text": "from others"}
        assert steps[1:] == [("noted", ""), ("called", "search")]
        for name in ("send", "get_task", "cancel_task", "reply", "something_new"):
            steps.clear()
            await getattr(service, name)(connector="one")
            assert steps == [("noted", ""), ("called", "send")], name
    asyncio.run(body())


def test_the_silent_ones_are_what_the_real_services_have():
    """A name that no service has any more would only hide what comes under it later."""
    from connection_hub.remote_a2a.service import RemoteA2AConnectorService
    from connection_hub.remote_mcp.service import RemoteMCPConnectorService
    assert all(hasattr(RemoteA2AConnectorService, name) for name in noted.SILENT)
    assert {name for name in noted.SILENT if hasattr(RemoteMCPConnectorService, name)} >= {"get", "list", "observe"}
    assert all(hasattr(RemoteA2AConnectorService, name) for name in ("send", "get_task", "cancel_task", "reply"))


def test_what_can_not_be_kept_is_not_called():
    async def body():
        steps = []

        async def note():
            raise ConnectionError("db.example")
        with pytest.raises(ConnectionError):
            await noted.NotedService(Service(steps), note).call_tool(connector="one", tool_name="search", arguments={})
        assert steps == []
    asyncio.run(body())


@pytest.mark.parametrize("card, names", [
    (SimpleNamespace(client_metadata=GIVEN_TO), {"client:c1", "session:m1:s1"}), (SimpleNamespace(client_metadata={}), {"client:c1"}), (None, {"client:c1"})])
def test_the_door_keeps_it_under_the_names_it_asks_for_later(card, names):
    async def body():
        kept = []

        async def note(who, what):
            kept.append((set(who), what))

        async def composition(access_id, client_id):
            assert (access_id, client_id) == ("a1", "c1")
            return card and SimpleNamespace(caller_card=card, control_card=None)
        one = object.__new__(door.ProjectServerDoor)
        one._composition, one._trace = composition, SimpleNamespace(note=note)
        await one.gave_others_text(access_id="a1", client_id="c1")
        assert kept == [(names, use.TEXT)]

        async def away(*_):
            raise ConnectionError("redis.example")
        one._composition = away
        with pytest.raises(use.ProjectAccountRefused, match="agent_card_unavailable"):
            await one.gave_others_text(access_id="a1", client_id="c1")
    asyncio.run(body())


def test_a_call_of_an_outside_service_from_before_counts_and_one_of_our_own_only_when_it_reads():
    dsn = os.environ.get("CONNECTION_HUB_TEST_POSTGRES_DSN")
    if not dsn:
        pytest.skip("CONNECTION_HUB_TEST_POSTGRES_DSN is not set")

    async def body():
        import asyncpg

        pool = await asyncpg.create_pool(dsn, min_size=1, max_size=3)
        place = {"pool": pool, "tenant": "t", "project": f"p{uuid.uuid4().hex[:12]}"}
        trace = use.PostgresProjectAccountTrace(**place)
        loans = hub_service("project_server_loan").PostgresProjectServerLoans(application="board", **place)

        async def lent(connector_id):
            async with pool.acquire() as connection:
                columns = await connection.fetch(
                    """SELECT column_name, data_type FROM information_schema.columns WHERE table_schema=$1 AND table_name=$2
                       AND is_nullable='NO' AND column_default IS NULL""", *loans._table.split("."))
                filled = {"loan_id": uuid.uuid4().hex, "connector_id": connector_id}
                empty = {"jsonb": "'{}'::jsonb", "boolean": "FALSE", "ARRAY": "'{}'", "timestamp with time zone": "NOW()", "bigint": "0", "integer": "0"}
                names = [row["column_name"] for row in columns]
                values = [f"'{filled[row['column_name']]}'" if row["column_name"] in filled else empty.get(row["data_type"], "'x'") for row in columns]
                await connection.execute(f"INSERT INTO {loans._table} ({', '.join(names)}) VALUES ({', '.join(values)})")
            return {"loan_id": filled["loan_id"], "project_ref": "p", "lender_subject": "ana"}

        async def had(client):
            return await trace.had_letters(names=[f"client:{client}"], client_id=client, tools=["find"], mail_tools=["find"], outside=(door.RIGHT, door.UNASKED))
        try:
            await trace.ensure_schema()
            await loans.ensure_schema()
            notion, mail = await lent("mcp_notion"), await lent("platform:mail:ana")
            call = lambda client, loan, **more: trace.write(**{"loan": loan, "access_id": "a", "client_id": client, "right": door.RIGHT, "operation": "fetch", **more})
            await call("outside", notion)
            await call("refused", notion, refused="project_waits_for_owner")
            await call("sender", mail, operation="send", right=door.UNASKED)
            await call("reader", mail, operation="find")
            await call("gone", {**notion, "loan_id": "gone"})
            assert await had("outside") == {use.TEXT} == await had("gone") and await had("reader") == {use.LETTER}
            assert await had("refused") == frozenset() == await had("sender")
            assert await trace.had_letters(names=[], client_id="outside") == frozenset(), "who doesn't ask for them hears as before"
            await asyncio.gather(*(trace.note(["client:straight", "session:m1:s1"], use.TEXT) for _ in range(4)))
            assert await had("straight") == {use.TEXT}
            assert await trace.had_letters(names=["session:m1:s1"], client_id="another") == {use.TEXT}
        finally:
            async with pool.acquire() as connection:
                await connection.execute(f"DROP SCHEMA IF EXISTS {trace._schema} CASCADE")
            await pool.close()
    asyncio.run(body())
