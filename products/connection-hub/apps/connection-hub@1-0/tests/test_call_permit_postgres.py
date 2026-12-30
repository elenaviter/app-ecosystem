# SPDX-License-Identifier: MIT
# Copyright (c) 2026 Elena Viter

"""What the record keeps of a call the person's own machine makes, against PostgreSQL."""

import asyncio
import os
import uuid

import pytest

from hub_services import hub_service

use = hub_service("project_account_use")
LOAN = {"loan_id": "loan-1", "project_ref": "library", "lender_subject": "ana"}


def test_allowed_and_done_are_two_things_and_silence_is_not_known():
    dsn = os.environ.get("CONNECTION_HUB_TEST_POSTGRES_DSN")
    if not dsn:
        pytest.skip("CONNECTION_HUB_TEST_POSTGRES_DSN is not set")
    asyncpg = pytest.importorskip("asyncpg")

    async def body():
        pool = await asyncpg.create_pool(dsn, min_size=1, max_size=4)
        trace = use.PostgresProjectAccountTrace(pool=pool, tenant="t" + uuid.uuid4().hex[:10], project="p")

        async def write(permit=None, **more):
            return await trace.write(**{"loan": LOAN, "access_id": "card-1", "client_id": "c", "right": "r", "operation": "add", "permit": permit, **more})

        async def became():
            return {row.get("became") for row in await trace.read(project_ref="library", loan_id="loan-1")}

        async def older(name, minutes):
            async with pool.acquire() as connection:
                await connection.execute(f"UPDATE {trace._table} SET at = NOW() - make_interval(mins => $2) WHERE use_id=$1", name, minutes)
        try:
            await trace.ensure_schema()
            await trace.ensure_schema()
            assert await write() and await write()   # made by this server: any number, and nothing is said of them
            assert await became() == {None}
            first = {"use_id": "p_1", "report": "h1", "waiting_id": "w_1", "invocation": "i1"}
            assert await write(first) is True
            assert await write({**first, "use_id": "p_2", "report": "h2"}) is False, "one permit for one call"
            assert await write({**first, "use_id": "p_3", "report": "h3"}, access_id="card-2") is True, "another agent's numbers are its own"
            assert await became() == {None, "allowed"}
            await older("p_1", 6)
            await older("p_3", 6)
            assert await became() == {None, "unknown"}
            said = {"name": "p_1", "report": "h1", "became": "done", "access_id": "card-1"}
            for wrong in ({"report": "h2"}, {"access_id": "card-2"}, {"name": "p_9"}):
                assert await trace.reported(**{**said, **wrong}) is None
            row, new = await trace.reported(**said)
            assert new and (row["waiting_id"], row["loan_id"], row["lender_subject"]) == ("w_1", "loan-1", "ana")
            assert (await trace.reported(**said))[1] is False and await trace.reported(**{**said, "became": "not_sent"}) is None
            assert await became() == {None, "done", "unknown"}
            assert await write(invocation="i1") is False and await write(invocation="i9") is True, "whoever makes the call"
            assert await write(invocation="i9") is False and await write(invocation="i9", access_id="card-2") is True
            assert sorted(await asyncio.gather(*(write(invocation="i10") for _ in range(8)))) == [False] * 7 + [True]
            await trace.frees(access_id="card-2", invocation="i9")
            assert await write(invocation="i9") is False and await write(invocation="i9", access_id="card-2") is True
            assert await write(invocation="l" * 90_000) is True and await write(invocation="l" * 90_000) is False
            assert await write(invocation="") and await write(invocation="")
            assert await became() == {None, "done", "unknown"}, "what this server made says nothing more"
            fourth = {"use_id": "p_4", "report": "h4", "waiting_id": "", "invocation": "i4"}
            assert await trace.went(access_id="card-1", invocation="i4") is False and await trace.went(access_id="card-1", invocation="") is False
            assert await write(fourth) is True and await write(invocation="i4") is False
            assert await trace.went(access_id="card-1", invocation="i4") is True and await trace.went(access_id="card-2", invocation="i4") is False
            assert (await trace.reported(name="p_4", report="h4", became="not_sent", access_id="card-1"))[1] is True
            assert (await trace.reported(name="p_4", report="h4", became="not_sent", access_id="card-1"))[1] is False
            assert await trace.went(access_id="card-1", invocation="i4") is False
            assert await write(invocation="i4") is True, "it never went out"
            await older("p_3", 61)
            assert await trace.reported(name="p_3", report="h3", became="done", access_id="card-2") is None, "an hour is over"
        finally:
            async with pool.acquire() as connection:
                await connection.execute(f"DROP SCHEMA IF EXISTS {trace._schema} CASCADE")
            await pool.close()
    asyncio.run(body())
