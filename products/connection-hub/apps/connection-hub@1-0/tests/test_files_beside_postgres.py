# SPDX-License-Identifier: MIT
# Copyright (c) 2026 Elena Viter

"""Where the copy of a file beside a call lies, against PostgreSQL: found again by the same agent in the same loan, and by nobody else."""

import asyncio
import json
import os
import uuid
from datetime import datetime, timedelta, timezone

import pytest

from hub_services import hub_service

uploads, staged, waiting = hub_service("upload_act_store"), hub_service("staged_files"), hub_service("waiting_calls")
LOAN = {"project_ref": "library", "loan_id": "loan-1", "connector_id": "notes", "incarnation": "first", "lender_subject": "ana", "revision": 1}
WHO = {"access_id": "card-1", "client_id": "client-1"}


@pytest.fixture
def places():
    dsn = os.environ.get("CONNECTION_HUB_TEST_POSTGRES_DSN")
    if not dsn:
        pytest.skip("CONNECTION_HUB_TEST_POSTGRES_DSN is not set")
    asyncpg = pytest.importorskip("asyncpg")

    def start(test):
        async def body():
            pool = await asyncpg.create_pool(dsn, min_size=1, max_size=4)
            where = dict(pool=pool, tenant="t" + uuid.uuid4().hex[:10], project="p", application="board")
            store = uploads.PostgresUploadActs(**where)
            loans = hub_service("project_server_loan").PostgresProjectServerLoans(**where)
            try:
                await loans.ensure_schema()
                await store.ensure_schema()
                async with pool.acquire() as connection:
                    needed = await connection.fetch("""SELECT column_name, data_type FROM information_schema.columns
                        WHERE table_schema=$1 AND table_name='connection_hub_project_server_loan'
                          AND is_nullable='NO' AND column_default IS NULL""", store._schema)
                    empty = {"jsonb": "{}", "integer": 1, "bigint": 1, "boolean": False}
                    row = {one["column_name"]: LOAN.get(one["column_name"], empty.get(one["data_type"], "x")) for one in needed}
                    row.update(LOAN)
                    if "application" in row:
                        row["application"] = "board"
                    names = list(row)
                    await connection.execute(f"""INSERT INTO {store._loans} ({', '.join(names)})
                        VALUES ({', '.join(f'${at}' for at in range(1, len(names) + 1))})""", *row.values())
                await test(store, where)
            finally:
                async with pool.acquire() as connection:
                    await connection.execute(f"DROP SCHEMA IF EXISTS {store._schema} CASCADE")
                await pool.close()
        asyncio.run(body())
    return start


def test_a_place_is_found_again_only_by_the_same_agent_in_the_same_loan(places):
    async def test(store, _where):
        assert await store.place(id="beside:1", loan=LOAN, **WHO) is None
        await store.slot(id="beside:1", staged_ref="staged:one", loan=LOAN, **WHO)
        assert await store.place(id="beside:1", loan=LOAN, **WHO) == {"staged_ref": "staged:one", "filled": False}
        keeps = dict(refs=["staged:one"], id="beside:1", loan=LOAN, keep=True)
        assert not await store.owns_places(**keeps, **WHO), "nothing came to it yet"
        assert await store.claim_slot(lender_subject="ana", staged_ref="staged:one")
        assert not await store.claim_slot(lender_subject="ana", staged_ref="staged:one"), "one copy, once"
        assert (await store.place(id="beside:1", loan=LOAN, **WHO))["filled"] and await store.owns_places(**keeps, **WHO)
        for changed in ({"access_id": "card-2"}, {"client_id": "client-2"}):
            assert await store.place(id="beside:1", loan=LOAN, **{**WHO, **changed}) is None
            assert not await store.owns_places(**keeps, **{**WHO, **changed})
        for changed in ({"lender_subject": "ben"}, {"loan_id": "loan-2"}, {"incarnation": "second"}, {"project_ref": "choir"},
                        {"connector_id": "other"}):
            assert await store.place(id="beside:1", loan={**LOAN, **changed}, **WHO) is None, changed
        assert await store.place(id="beside:2", loan=LOAN, **WHO) is None
        assert not await store.owns_places(refs=["staged:one"], loan=LOAN, keep=False, **WHO), "it is no place of a tool's own files"
    places(test)


def test_the_newest_place_counts_and_an_old_one_is_none(places):
    async def test(store, _where):
        await store.slot(id="beside:1", staged_ref="staged:old", loan=LOAN, **WHO)
        async with store._pool.acquire() as connection:
            await connection.execute(f"UPDATE {store._slots} SET until=until - INTERVAL '1 hour'")
        await store.slot(id="beside:1", staged_ref="staged:new", loan=LOAN, **WHO)
        assert (await store.place(id="beside:1", loan=LOAN, **WHO))["staged_ref"] == "staged:new"
        async with store._pool.acquire() as connection:
            await connection.execute(f"UPDATE {store._slots} SET until=NOW()")
        assert await store.place(id="beside:1", loan=LOAN, **WHO) is None
    places(test)


def test_a_question_keeps_its_files_and_gives_them_back_with_the_yes(places):
    async def test(_store, where):
        rows = waiting.PostgresWaitingCalls(**where)
        await rows.ensure_schema()
        files = [{"staged_ref": f"staged:{at}", "filename": "plan.png", "size": 4, "sha256": "a" * 64, "beside": at, "sent_to": "files.example.com"}
                 for at in range(10)]
        call = {**{name: LOAN[name] for name in ("project_ref", "loan_id", "incarnation", "lender_subject")}, **WHO, "machine_id": "m1",
                "session_id": "s1", "service": "Notes", "account": "Our notes", "tool": "add", "title": "", "digest": "1" * 64,
                "checksum": "a" * 64, "has_read": False, "was_always": False, "from_before": False, "staged": staged.kept(files)}
        name = "w_" + "a" * 32
        await rows.ask(call, candidate=name)
        again = [{**one, "staged_ref": one["staged_ref"] + "-new"} for one in files]
        row, new = await rows.ask({**call, "staged": staged.kept(again)}, candidate="w_" + "b" * 32)
        assert not new and staged.beside_of(row) == again and len(json.loads(row["staged"])) == 20, "both places are known, the newest is shown"
        await rows.answer(name, owner="ana", approve=True, checksum="a" * 64)
        assert staged.beside_of(await rows.use(name, {**call, "staged": "[]"})) == again
    places(test)


def test_the_copies_of_a_day_are_counted_for_each_agent(places):
    async def test(store, _where):
        for at in range(3):
            await store.slot(id=f"beside:{at}", staged_ref=f"staged:{at}", loan=LOAN, **WHO)
        await store.slot(id="another way", staged_ref="staged:act", loan=LOAN, **WHO)
        await store.slot(id=None, staged_ref="staged:tool", loan=LOAN, **WHO)
        await store.slot(id="beside:0", staged_ref="staged:other", loan=LOAN, access_id="card-2", client_id="client-2")
        assert (await store.copies(access_id="card-1"), await store.copies(access_id="card-2")) == (3, 1)
        async with store._pool.acquire() as connection:
            await connection.execute(f"UPDATE {store._slots} SET until=NOW() WHERE staged_ref='staged:1'")
        assert await store.copies(access_id="card-1") == 2
    places(test)


def test_the_record_keeps_the_files_and_a_table_from_before_goes_on(places):
    async def test(_store, where):
        trace = hub_service("project_account_use").PostgresProjectAccountTrace(**{name: where[name] for name in ("pool", "tenant", "project")})
        await trace.ensure_schema()
        async with where["pool"].acquire() as connection:   # as it stands before this version, with a line in it
            await connection.execute(f"ALTER TABLE {trace._table} DROP COLUMN files")
            old = f"""INSERT INTO {trace._table} (use_id, loan_id, project_ref, lender_subject, access_id, client_id, right_name, operation)
                VALUES ($1, 'loan-1', 'library', 'ana', 'card-1', 'client-1', 'server', 'add')"""
            await connection.execute(old, "before")
            await trace.ensure_schema()
            await trace.ensure_schema()
            await connection.execute(old, "an older Hub beside this one")
        files = [{"filename": "Pläne.png", "size": 4, "sha256": "a" * 64, "sent_to": "files.example.com"}]
        about = dict(loan=LOAN, **WHO, right="server", operation="add")
        await trace.write(**about, files=files)
        await trace.write(**about)
        rows = await trace.read(project_ref="library", loan_id="loan-1")
        assert sorted("files" in row for row in rows) == [False, False, False, True]
        assert next(row["files"] for row in rows if "files" in row) == files
    places(test)


NAMED = [{"filename": "Pläne.png", "size": 4, "sha256": "a" * 64, "sent_to": "files.example.com"}]


def test_a_report_carries_the_files_of_its_calls_also_late_and_from_before_this_version(places):
    async def test(_store, where):
        rights = hub_service("application_rights")
        store = rights.PostgresApplicationRights(**{name: where[name] for name in ("pool", "tenant", "project")})
        await store.ensure_schema()
        async with where["pool"].acquire() as connection:   # the table as it stands today
            await connection.execute(f"ALTER TABLE {store._usage} DROP COLUMN files, DROP COLUMN late")
        await store.ensure_schema()
        await store.set_issuance(application="board", settings=rights.IssuanceSettings(1, True, True))
        now = datetime.now(timezone.utc)
        held = await store.record_holder(application="board", scope_ref="library", account_ref="loan-1", connector_id="notes", agent_ref="a",
                                         subject="ana", owner_subject="ana", card="card-1", expires_at=now + timedelta(hours=8))

        async def allowed(_):
            return True
        assert await store.confirm(application="board", grant=held, has_live_line=True, still_allowed=allowed, permit_id="p_1", report_digest="d",
                                   policy={"tools": [{"name": "add"}], "client_id": "c", "first_call": "first", "first_files": NAMED})

        def said(call, *, files=None, at=now, became="done", **more):
            row = {"call": call, "tool": "add", "at": at.isoformat(), "became": became, "status": 0, **({"files": files} if files else {})}
            return rights.read_calls({"id": "p_1", "calls": [row], **more})[2]

        async def report(calls, digest="d", card="card-1"):
            return await store.report_calls(card=card, permit_id="p_1", report_digest=digest, calls=calls)

        async def lines():
            rows = await store.read_uses(application="board", owner="ana", project_ref="library", loan_id="loan-1")
            return sorted(str(row["files"][0].get("sent_to")) if "files" in row else "" for row in rows if row["operation"])
        assert await report(said("first", report="word")) == {"ok": True}, "its files came with the question for the access"
        assert await report(said("plain", report="word")) == {"ok": True}
        assert await lines() == ["", "files.example.com"]
        refused = hub_service("project_account_use").ProjectAccountRefused

        async def ended(**ago):
            async with where["pool"].acquire() as connection:
                await connection.execute(f"UPDATE {store._holders} SET issued_at=$1, expires_at=$2", now - timedelta(days=40), now - timedelta(**ago))
        for ago in (dict(hours=-8), dict(minutes=59)):   # an early "not sent" would push out the true report
            await ended(**ago)
            with pytest.raises(refused, match="project_permit_calls_report_too_early") as early:
                await report(said("late", files=NAMED, became="not_sent"), None)
            assert early.value.retryable, "the machine keeps its line until then"
        assert await report(said("late", files=NAMED, report="word", at=now - timedelta(hours=1))) == {"ok": True}
        assert await lines() == ["", "files.example.com", "files.example.com"]
        await ended(minutes=61)
        assert await report(said("late", files=NAMED, became="not_sent", at=now - timedelta(hours=2)), None) == {"ok": True}
        assert [row["became"] for row in await store.read_uses(application="board", owner="ana", project_ref="library", loan_id="loan-1")
                if row["at"] == now - timedelta(hours=1)] == ["done"], "the true one stands"
        for _ in range(2):
            assert await report(said("two", files=NAMED, at=now - timedelta(hours=2)), None) == {"ok": True}, "twice is once"
        assert await lines() == ["", *["files.example.com"] * 3]
        assert await report(said("other", files=NAMED), None, card="card-2") is None, "another agent's Card"
        assert await report(said("other", files=NAMED), "wrong") is None, "a wrong word is no late report"

        await ended(days=29)
        assert await report(said("after days", report="word"), "d") is None, "with its word it ends after an hour, as before"
        assert (await report(said("after days", files=NAMED), None))["error"]["code"] == "project_permit_call_not_allowed", "written, and marked"
        assert len(await lines()) == 5
        await ended(days=31)
        assert await report(said("too late", files=NAMED), None) is None
    places(test)


def test_a_late_line_leaves_the_gap_as_it_was(places):
    async def test(_store, where):
        rights = hub_service("application_rights")
        store = rights.PostgresApplicationRights(**{name: where[name] for name in ("pool", "tenant", "project")})
        await store.ensure_schema()
        await store.set_issuance(application="board", settings=rights.IssuanceSettings(1, True, True))
        now = datetime.now(timezone.utc)
        held = await store.record_holder(application="board", scope_ref="library", account_ref="loan-1", connector_id="notes", agent_ref="a",
                                         subject="ana", owner_subject="ana", card="card-1", expires_at=now + timedelta(hours=1))

        async def allowed(_):
            return True
        assert await store.confirm(application="board", grant=held, has_live_line=True, still_allowed=allowed, permit_id="p_1", report_digest="d",
                                   policy={"tools": [{"name": "add"}], "client_id": "c"})
        async with where["pool"].acquire() as connection:   # an access of one hour that ended two hours ago
            await connection.execute(f"UPDATE {store._holders} SET issued_at=$1, expires_at=$2", now - timedelta(hours=3), now - timedelta(hours=2))
        heard, late = now - timedelta(minutes=170), now - timedelta(minutes=131)
        about = dict(card="card-1", permit_id="p_1")
        async with where["pool"].acquire() as connection:   # reported while the access was there
            await connection.execute(f"""INSERT INTO {store._usage} (card, call, permit_id, right_id, tool, called_at, became, status, refused, counted)
                SELECT card, 'heard', permit_id, right_id, 'add', $1, 'done', 0, FALSE, FALSE FROM {store._holders}""", heard)
        assert await store.report_calls(**about, report_digest=None, calls=[rights.CallUse("late", "add", late, "done", 0, NAMED)]) == {"ok": True}
        rows = await store.read_uses(application="board", owner="ana", project_ref="library", loan_id="loan-1")
        [gap] = [row for row in rows if row["became"] == "reports_may_be_missing"]
        assert (gap["since"], gap["at"]) == (heard, now - timedelta(hours=2))
        assert [row["files"] for row in rows if row["at"] == late] == [NAMED]
    places(test)


@pytest.mark.parametrize("change", [{"files": []}, {"files": [{"filename": "a"}]}, {"files": NAMED * 11}, {"files": [{**NAMED[0], "sent_to": "https://x.example/?k=1"}]},
                                    {}, {"more": 1, "files": NAMED}])
def test_a_late_report_names_files_and_nothing_else(change):
    row = {"call": "c", "tool": "add", "at": datetime.now(timezone.utc).isoformat(), "became": "done", "status": 0, **change}
    with pytest.raises(ValueError, match="project_permit_calls_report_invalid"):
        hub_service("application_rights").read_calls({"id": "p_1", "calls": [row]})
