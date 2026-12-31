# SPDX-License-Identifier: MIT
# Copyright (c) 2026 Elena Viter

"""The rows of calls that wait for an account's owner, against PostgreSQL: one question, one answer, one use."""

import asyncio
import json
import os
import secrets
import uuid
from datetime import datetime, timedelta, timezone
from types import SimpleNamespace

import pytest

from hub_services import hub_service

waiting = hub_service("waiting_calls")
REFUSED = hub_service("project_account_use").ProjectAccountRefused
CALL = {"project_ref": "library", "loan_id": "loan-1", "incarnation": "first", "lender_subject": "ana", "access_id": "card-1",
        "client_id": "client-1", "machine_id": "m1", "session_id": "s1", "service": "Notes", "account": "Our notes", "tool": "add",
        "title": "Add a note", "digest": "1" * 64, "checksum": "a" * 64, "has_read": False, "was_always": False,
        "from_before": False}
BOUND = ("project_ref", "loan_id", "incarnation", "lender_subject", "access_id", "client_id", "machine_id", "session_id", "tool", "digest",
         "checksum")


def new_id():
    return f"w_{secrets.token_urlsafe(32)}"


@pytest.fixture
def calls():
    dsn = os.environ.get("CONNECTION_HUB_TEST_POSTGRES_DSN")
    if not dsn:
        pytest.skip("CONNECTION_HUB_TEST_POSTGRES_DSN is not set")
    asyncpg = pytest.importorskip("asyncpg")

    def start(test):
        async def body():
            pool = await asyncpg.create_pool(dsn, min_size=1, max_size=8)
            where = dict(pool=pool, tenant="t" + uuid.uuid4().hex[:10], project="p")
            rows = waiting.PostgresWaitingCalls(**where, application="board")
            try:
                await rows.ensure_schema()
                await rows.ensure_schema()
                await test(rows, where)
            finally:
                async with pool.acquire() as connection:
                    await connection.execute(f"DROP SCHEMA IF EXISTS {rows._schema} CASCADE")
                await pool.close()
        asyncio.run(body())
    return start


async def ask(rows, **changed):
    row, _new = await rows.ask({**CALL, **changed}, candidate=new_id())
    return row["id"]


async def approve(rows, name, checksum=CALL["checksum"], owner="ana"):
    return await rows.answer(name, owner=owner, approve=True, checksum=checksum)


async def refused(reason, work):
    with pytest.raises(REFUSED) as said:
        await work
    assert said.value.reason == reason


async def age(rows, name, *columns, **by):
    [(unit, number)] = by.items()
    async with rows._pool.acquire() as connection:
        for column in columns:
            await connection.execute(f"UPDATE {rows._table} SET {column}={column} - make_interval({unit} => $2) WHERE id=$1", name, number)


async def state(rows, name):
    row = await rows.read(name, owner="ana")
    return row and row["state"]


async def count(rows):
    async with rows._pool.acquire() as connection:
        return await connection.fetchval(f"SELECT COUNT(*) FROM {rows._table}")


def test_the_same_call_of_the_same_agent_waits_once(calls):
    async def test(rows, _where):
        first, new = await rows.ask(CALL, candidate=new_id())
        again, anew = await rows.ask(CALL, candidate=new_id())
        assert (new, anew) == (True, False) and again["id"] == first["id"] and first["state"] == "waiting"
        others = [await ask(rows, **{name: value}) for name, value in (
            ("session_id", "s2"), ("machine_id", "m2"), ("access_id", "card-2"), ("checksum", "b" * 64), ("project_ref", "choir"),
            ("lender_subject", "ben"))]
        assert len({first["id"], *others}) == 7 == await count(rows)
        await approve(rows, first["id"])
        assert (await rows.ask(CALL, candidate=new_id()))[0]["id"] == first["id"], "approved and not used yet: still the same"
    calls(test)


def test_the_same_call_asked_twice_at_once_is_one_question(calls):
    async def test(rows, where):
        other = waiting.PostgresWaitingCalls(**where, application="board")
        asked = await asyncio.gather(*((rows, other)[number % 2].ask(CALL, candidate=new_id()) for number in range(8)))
        assert len({row["id"] for row, _ in asked}) == 1 == await count(rows) and sum(new for _, new in asked) == 1
    calls(test)


def test_an_agent_has_five_and_an_owner_twenty_in_one_project(calls):
    async def test(rows, _where):
        for session in range(4):
            for number in range(5):
                await ask(rows, session_id=f"s{session}", checksum=f"{number:064x}")
            await refused("project_too_many_waiting", ask(rows, session_id=f"s{session}", checksum="f" * 64))
        await refused("project_too_many_waiting", ask(rows, session_id="s9"))
        assert await count(rows) == 20
        assert await ask(rows, session_id="s0", checksum=f"{0:064x}"), "what waits already is answered, not refused"
        await ask(rows, session_id="s9", project_ref="choir")
        await ask(rows, session_id="s9", lender_subject="ben")
        [name] = [row["id"] for row in (await rows.of_owner("ana"))[0] if (row["session_id"], row["checksum"]) == ("s0", f"{1:064x}")]
        await rows.answer(name, owner="ana", approve=False)
        await ask(rows, session_id="s9")
    calls(test)


def test_the_limits_hold_when_many_ask_at_once(calls):
    async def test(rows, where):
        doors = [rows, waiting.PostgresWaitingCalls(**where, application="board")]
        async def one(number, session):
            try:
                return await ask(doors[number % 2], session_id=session, checksum=f"{number:064x}")
            except REFUSED as refusal:
                return refusal.reason
        asked = await asyncio.gather(*(one(number, "s1") for number in range(12)))
        assert asked.count("project_too_many_waiting") == 7 and await count(rows) == 5
        asked = await asyncio.gather(*(one(number, f"s{number}") for number in range(10, 40)))
        assert asked.count("project_too_many_waiting") == 15 and await count(rows) == 20
    calls(test)


def test_questions_that_are_over_take_no_room(calls):
    async def test(rows, _where):
        names = [await ask(rows, checksum=f"{number:064x}") for number in range(5)]
        await age(rows, names[0], "asked_at", "until", hours=24)
        assert await state(rows, names[0]) == "over"
        await ask(rows, checksum="f" * 64)
        assert await approve(rows, names[0], f"{0:064x}") is None
    calls(test)


def test_a_denied_call_is_not_asked_again_for_a_day(calls):
    async def test(rows, _where):
        name = await ask(rows)
        denied = await rows.answer(name, owner="ana", approve=False)
        assert (denied["state"], denied["approved"]) == ("denied", False)
        await refused("project_owner_said_no", ask(rows))
        await refused("project_owner_said_no", ask(rows, access_id="card-2"))   # a new Card of the same agent
        await ask(rows, session_id="s2")
        await ask(rows, checksum="b" * 64)
        await age(rows, name, "asked_at", "answered_at", "until", hours=25)
        await ask(rows)
        assert await state(rows, name) is None, "the old row went with this question"
    calls(test)


def test_old_rows_go_with_the_next_question_of_the_same_owner_only(calls):
    async def test(rows, _where):
        mine, bens = await ask(rows), await ask(rows, lender_subject="ben")
        for name in (mine, bens):
            await age(rows, name, "asked_at", "until", hours=49)
        young = await ask(rows, checksum="b" * 64)
        await age(rows, young, "asked_at", hours=23)
        await ask(rows, checksum="c" * 64)
        assert await rows.read(mine, owner="ana") is None and await rows.read(bens, owner="ben") and await state(rows, young) == "waiting"
    calls(test)


def test_one_yes_is_used_once_also_by_two_servers_at_the_same_time(calls):
    async def test(rows, where):
        other = waiting.PostgresWaitingCalls(**where, application="board")
        for _ in range(5):
            name = await ask(rows)
            await approve(rows, name)
            used = await asyncio.gather(*((rows, other)[number % 2].use(name, CALL) for number in range(8)))
            assert sum(row is not None for row in used) == 1 and await state(rows, name) == "sending"
            await rows.end(name, "sent")
            assert await rows.use(name, CALL) is None and await state(rows, name) == "sent"
    calls(test)


@pytest.mark.parametrize("bound", BOUND)
def test_a_yes_is_bound_to_every_single_value(calls, bound):
    async def test(rows, _where):
        name = await ask(rows)
        await approve(rows, name)
        assert await rows.use(name, {**CALL, bound: CALL[bound][:-1] + "x"}) is None and await state(rows, name) == "approved"
        assert await rows.use(name, CALL)
    calls(test)


def test_a_yes_is_looked_up_without_being_used_and_only_for_its_agent_and_tool(calls):
    async def test(rows, where):
        name, bound = await ask(rows), [one for one in BOUND if one != "checksum"]
        assert await rows.approved(name, CALL) is None, "nobody answered"
        await approve(rows, name)
        assert (await rows.approved(name, CALL))["id"] == name and await state(rows, name) == "approved"
        for one in bound:
            assert await rows.approved(name, {**CALL, one: CALL[one][:-1] + "x"}) is None, one
        assert await waiting.PostgresWaitingCalls(**where, application="another").approved(name, CALL) is None
        assert await rows.approved(new_id(), CALL) is None
        await rows.use(name, CALL)
        assert await rows.approved(name, CALL) is None, "used up"
        second = await ask(rows, checksum="b" * 64)
        await approve(rows, second, "b" * 64)
        await age(rows, second, "until", mins=10)
        assert await rows.approved(second, CALL) is None, "over"
    calls(test)


def test_nothing_but_a_yes_that_still_counts_can_be_used(calls):
    async def test(rows, where):
        name = await ask(rows)
        assert await rows.use(name, CALL) is None, "nobody answered"
        assert await waiting.PostgresWaitingCalls(**where, application="another").use(name, CALL) is None
        await rows.answer(name, owner="ana", approve=False)
        assert await rows.use(name, CALL) is None
        second = await ask(rows, checksum="b" * 64)
        yes = await approve(rows, second, "b" * 64)
        assert 590 < (yes["until"] - yes["at"]).total_seconds() <= 600
        await age(rows, second, "until", mins=10)
        assert await state(rows, second) == "over" and await rows.use(second, {**CALL, "checksum": "b" * 64}) is None
        assert await rows.use(new_id(), CALL) is None
    calls(test)


def test_a_call_nothing_more_was_heard_of_is_unknown_and_stays_used(calls):
    async def test(rows, _where):
        name = await ask(rows)
        await approve(rows, name)
        await rows.use(name, CALL)
        await age(rows, name, "used_at", secs=80.0)
        assert await state(rows, name) == "sending"
        await age(rows, name, "used_at", secs=10.0)
        assert await state(rows, name) == "unknown"
        assert await rows.use(name, CALL) is None and await approve(rows, name) is None
        assert [row["id"] for row in (await rows.of_owner("ana"))[1]] == [name]
        await rows.end(name, "sent")   # the answer came late after all
        assert await state(rows, name) == "sent"
        await rows.end(name, "failed")
        assert await state(rows, name) == "sent", "the first end stays"
    calls(test)


def test_how_a_call_ends_is_said_only_of_one_that_began(calls):
    async def test(rows, _where):
        name = await ask(rows)
        await rows.end(name, "sent")
        assert await state(rows, name) == "waiting"
        await approve(rows, name)
        await rows.end(name, "failed")
        assert await state(rows, name) == "approved"
        for wrong in ("approved", "waiting", "over", ""):
            with pytest.raises(ValueError):
                await rows.end(name, wrong)
    calls(test)


def test_only_the_owner_answers_only_once_and_a_yes_names_what_it_is_for(calls):
    async def test(rows, where):
        name = await ask(rows)
        for owner in ("ben", "", "ANA"):
            assert await approve(rows, name, owner=owner) is None and await rows.read(name, owner=owner) is None
        assert await waiting.PostgresWaitingCalls(**where, application="another").answer(name, owner="ana", approve=False) is None
        for checksum in ("", "b" * 64, CALL["checksum"].upper()):
            assert await approve(rows, name, checksum) is None
        assert await state(rows, name) == "waiting"
        assert (await approve(rows, name))["approved"] is True
        assert await rows.answer(name, owner="ana", approve=False) is None and await approve(rows, name) is None
        second = await ask(rows, checksum="b" * 64)
        both = await asyncio.gather(approve(rows, second, "b" * 64), rows.answer(second, owner="ana", approve=False))
        assert sum(row is not None for row in both) == 1
    calls(test)


def test_an_id_that_exists_is_never_written_over(calls):
    async def test(rows, where):
        name = new_id()
        await rows.ask(CALL, candidate=name)
        await refused("project_waiting_id_used", rows.ask({**CALL, "checksum": "b" * 64}, candidate=name))
        await refused("project_waiting_id_used", rows.ask({**CALL, "lender_subject": "ben"}, candidate=name))
        other = waiting.PostgresWaitingCalls(**where, application="another")
        await refused("project_waiting_id_used", other.ask(CALL, candidate=name))
        assert (await rows.read(name, owner="ana"))["checksum"] == CALL["checksum"] and await count(rows) == 1
    calls(test)


def test_an_agent_hears_of_its_own_questions_only(calls):
    async def test(rows, _where):
        name, second = await ask(rows), await ask(rows, checksum="b" * 64)
        mine = {key: CALL[key] for key in ("project_ref", "access_id", "machine_id", "session_id")}
        assert {row["id"] for row in await rows.of_agent(**mine, ids=None)} == {name, second}
        assert [row["id"] for row in await rows.of_agent(**mine, ids=[name, new_id()])] == [name]
        assert await rows.of_agent(**mine, ids=[]) == []
        for key in mine:
            assert await rows.of_agent(**{**mine, key: "other"}, ids=[name]) == []
    calls(test)


def test_an_agent_takes_back_its_own_question_only_while_it_waits(calls):
    async def test(rows, _where):
        name, yes = await ask(rows), await ask(rows, checksum="b" * 64)
        mine = {key: CALL[key] for key in ("project_ref", "access_id", "machine_id", "session_id")}
        for key in mine:
            assert await rows.take_back(name, **{**mine, key: "other"}) is None
        assert [row["state"] for row in await rows.of_agent(**mine, ids=[name])] == ["waiting"]
        assert (await rows.take_back(name, **mine))["state"] == "over"
        assert await rows.take_back(name, **mine) is None, "said twice"
        assert [row["id"] for row in (await rows.of_owner("ana"))[0]] == [yes]
        assert await approve(rows, name) is None, "nobody can say yes to it any more"
        assert await ask(rows) != name, "the same call can be asked again"
        await approve(rows, yes, "b" * 64)
        assert await rows.take_back(yes, **mine) is None, "a yes may be on its way"
    calls(test)


def test_the_owner_reads_what_waits_oldest_first_and_what_ended_newest_first(calls):
    async def test(rows, _where):
        names = [await ask(rows, checksum=f"{number:064x}") for number in range(4)]
        for hours, name in zip((4, 3, 2, 1), names):
            await age(rows, name, "asked_at", hours=hours)
        await rows.answer(names[1], owner="ana", approve=False)
        await approve(rows, names[2], f"{2:064x}")
        open_ones, lately = await rows.of_owner("ana")
        assert [row["id"] for row in open_ones] == [names[0], names[3]] and [row["id"] for row in lately] == [names[2], names[1]]
        assert await rows.of_owner("ben") == ([], [])
        name = await ask(rows, checksum="f" * 64, was_always=True, from_before=True)
        page = waiting.WaitingCallsForPeople(calls=rows, secret=None, tell=None, outside=None)
        listed = {row["id"]: row for row in (await page.list(owner="ana"))["waiting"]}
        assert listed[name]["always"] is listed[name]["from_before"] is True and not {"always", "from_before"} & set(listed[names[0]])
    calls(test)


SECRET = {"loan_id": "loan-1", "incarnation": "first", "tool": "add", "digest": "1" * 64}


def test_the_checksum_changes_with_every_value_and_is_the_same_for_what_a_page_sends_back():
    def of(arguments, secret="s" * 40, **other):
        return waiting.checksum(secret, arguments=arguments, **{**SECRET, **other})
    values = {"to": ["ana@example.test", "ben@example.test"], "text": "Grüße", "size": 1.0, "open": True, "deep": {"a": [1, None]}}
    same = {"deep": {"a": [1, None]}, "open": True, "size": 1, "text": "Grüße", "to": ["ana@example.test", "ben@example.test"]}
    assert of(values) == of(same)
    others = [{**values, "to": values["to"][::-1]}, {**values, "text": "Grüße "}, {**values, "text": "Gru\u0308ße"}, {**values, "size": 1.5},
              {**values, "size": "1"}, {**values, "open": 1}, {**values, "open": "true"}, {**values, "deep": {"a": [1]}}, {**values, "bcc": []},
              {}, {name: one for name, one in values.items() if name != "open"}]
    found = [of(values), *map(of, others), of(values, "t" * 40), *(of(values, **{name: "x"}) for name in SECRET)]
    assert len(set(found)) == len(found)


@pytest.mark.parametrize("arguments", [{"n": float("nan")}, {"n": float("inf")}, {"n": b"x"}, {"n": {1, 2}}])
def test_what_has_no_fixed_form_gets_no_checksum(arguments):
    with pytest.raises(REFUSED, match="project_call_can_not_be_shown"):
        waiting.checksum("s" * 40, arguments=arguments, **SECRET)


@pytest.mark.parametrize("secret", ["", "  ", None])
def test_without_a_secret_there_is_no_checksum(secret):
    with pytest.raises(REFUSED, match="project_waiting_unavailable"):
        waiting.checksum(secret, arguments={}, **SECRET)


def test_a_yes_on_its_way_stands_in_lately_until_it_is_used(calls):
    async def test(rows, _where):
        name = await ask(rows)

        async def lists():
            return [[(row["id"], row["state"]) for row in one] for one in await rows.of_owner("ana")]
        assert await lists() == [[(name, "waiting")], []]
        assert await approve(rows, name)
        assert await lists() == [[], [(name, "approved")]]
        assert await rows.use(name, CALL)
        assert await lists() == [[], [(name, "sending")]]
        await rows.end(name, "sent")
        assert await lists() == [[], [(name, "sent")]]
    calls(test)


def test_a_question_with_files_ends_before_they_do_and_knows_each_place_of_them(calls):
    """The same file laid down anew is the same question: it opens at both places, and ends no later than before."""
    kept = hub_service("staged_files").kept
    one = {"staged_ref": "staged:one", "filename": "plan.png", "size": 3, "sha256": "b" * 64}
    two = {**one, "staged_ref": "staged:two"}

    async def body(rows, _where):
        plain, _ = await rows.ask({**CALL, "checksum": "c" * 64}, candidate=new_id())
        row, new = await rows.ask({**CALL, "staged": kept([one])}, candidate=new_id())
        assert new and row["staged"] == kept([one]) and plain["staged"] == "[]"
        hours = [(each["until"] - each["asked_at"]).total_seconds() / 3600 for each in (row, plain)]
        assert [round(each) for each in hours] == [22, 24]
        for _ in range(2):
            again, new = await rows.ask({**CALL, "staged": kept([two])}, candidate=new_id())
            assert not new and (again["id"], again["until"], again["staged"]) == (row["id"], row["until"], kept([two, one]))
        assert await approve(rows, row["id"])
        assert (await rows.use(row["id"], {**CALL, "staged": kept([two])}))["state"] == "sending", "wherever it lies"
    calls(body)


POST = {"channel_id": "C0ROOM", "channel": "#reading-room", "workspace": "The library", "private": False, "agent": "kite@tower", "person": "ana"}


def test_a_post_keeps_what_its_owner_is_shown_and_is_not_asked_about_again_while_nobody_knows_whether_it_arrived(calls):
    async def body(rows, _where):
        async def secret():
            return "secret"
        words = {"channel": "#reading-room", "text": "Open on Sunday"}
        about = {name: CALL[name] for name in ("loan_id", "incarnation", "tool", "digest")}
        mark = waiting.checksum("secret", **about, arguments=words, post=POST)
        name = await ask(rows, checksum=mark, post=POST)
        people = waiting.WaitingCallsForPeople(calls=rows, secret=secret, tell=nothing, outside=nobody)
        shown = {key: value for key, value in POST.items() if key != "channel_id"}
        assert (await people.list(owner="ana"))["waiting"][0]["post"] == shown
        seen = await people.look(owner="ana", name=name, arguments=words)
        assert seen["same"] and seen["mark"] == mark and seen["post"] == shown
        assert not (await people.look(owner="ana", name=name, arguments={**words, "text": "Closed"}))["same"]
        await approve(rows, name, checksum=mark)
        assert await rows.use(name, {**CALL, "checksum": mark, "post": POST})
        with pytest.raises(REFUSED, match="project_post_not_known"):
            await ask(rows, checksum=mark, post=POST)   # it is on its way
        await rows.end(name, "unknown")
        with pytest.raises(REFUSED, match="project_post_not_known"):
            await ask(rows, checksum=mark, post=POST)
        assert await ask(rows, checksum="b" * 64, post=POST), "another post is asked about"
        assert (await people.list(owner="ana"))["lately"][0]["post"] == shown
        plain = await ask(rows)
        assert "post" not in next(one for one in (await people.list(owner="ana"))["waiting"] if one["id"] == plain)
    calls(body)


MAIL = {"from": "rosa@books.example (Rosa)", "subject": "Damp books", "date": "Sun, 27 Dec 2026"}


@pytest.mark.parametrize("over", ["approve", "deny", "stop", "time", "time_and_a_new_question"])
def test_which_mail_a_question_means_is_forgotten_with_it(calls, over):
    async def body(rows, where):
        async def kept():
            async with where["pool"].acquire() as connection:
                return await connection.fetchval(f"SELECT mail FROM {rows._table} WHERE id=$1", name)
        name, other = await ask(rows, mail=True), await ask(rows, checksum="b" * 64)
        assert await rows.mails("ana") == {name: {"mail": {"pending": True}}} and await rows.mails("ben") == {}, other
        await rows.keep_mail(name, json.dumps(MAIL))
        await rows.keep_mail(name, "unread")   # the first answer stays
        await rows.keep_mail(other, json.dumps(MAIL))   # it means no mail
        assert await rows.mails("ana") == {name: {"mail": MAIL}}
        page = {one["id"]: one.get("mail") for one in (await waiting.WaitingCallsForPeople(
            calls=rows, secret=None, tell=nothing, outside=nobody).list(owner="ana"))["waiting"]}
        assert page == {name: MAIL, other: None}
        assert "rosa" not in str(await rows.of_owner("ana")) + str(await rows.read(name, owner="ana")), "it goes nowhere with a row"
        if over in ("approve", "deny"):
            await rows.answer(name, owner="ana", approve=over == "approve", checksum=CALL["checksum"])
        elif over == "stop":
            await rows.stop_waiting(name, owner="ana")
        else:
            async with where["pool"].acquire() as connection:
                await connection.execute(f"UPDATE {rows._table} SET until=NOW() WHERE id=$1", name)
            await (rows.mails("ana") if over == "time" else ask(rows, checksum="c" * 64))
        assert await kept() == "" and await rows.mails("ana") == {}
        await rows.keep_mail(name, json.dumps(MAIL))   # the mailbox answers only now
        assert await kept() == ""
    calls(body)


def test_a_table_of_the_version_before_is_read_on_and_that_version_goes_on_writing(calls):
    async def body(rows, where):
        async with where["pool"].acquire() as connection:
            await connection.execute(f"ALTER TABLE {rows._table} DROP COLUMN post")
            old = f"""INSERT INTO {rows._table} (id, application, project_ref, loan_id, incarnation, lender_subject, access_id, client_id, machine_id,
                          session_id, service, account, tool, title, digest, checksum, has_read, state, until)
                      VALUES ($1,'board','library','loan-1','first','ana','card-1','client-1','m1','s1','Notes','Ours','add','Add',$2,$3,FALSE,'waiting',
                              NOW() + INTERVAL '1 hour')"""
            before, after = new_id(), new_id()
            await connection.execute(old, before, "1" * 64, "a" * 64)
            await rows.ensure_schema()
            await connection.execute(old, after, "1" * 64, "b" * 64)   # the version before, beside this one
        for name in (before, after):
            assert (await rows.read(name, owner="ana"))["post"] == ""
        await approve(rows, before)
        assert await rows.use(before, CALL)
    calls(body)


async def nothing(_row):
    return None


async def nobody(_row, _arguments):
    return []


def test_upload_uses_a_separate_table_but_shares_the_waiting_limit(calls):
    async def check(rows, where):
        upload = {"site": "uploads.example", "new_host": False}
        ordinary = await ask(rows, checksum="ordinary")
        upload_id = await ask(rows, checksum="upload", upload=upload)
        waiting_calls, _ = await rows.of_owner("ana")
        assert {row["id"] for row in waiting_calls} == {ordinary, upload_id}
        async with where["pool"].acquire() as connection:
            assert await connection.fetchval(f"SELECT id FROM {rows._table}") == ordinary
            assert await connection.fetchval(f"SELECT id FROM {rows._uploads}") == upload_id
        for existing, opposite in ((ordinary, upload), (upload_id, None)):
            conflicting = {**CALL, "checksum": existing, "upload": opposite}
            await refused("project_waiting_id_used", rows.ask(conflicting, candidate=existing))
        for index in range(waiting.PER_AGENT - 2):
            await ask(rows, checksum=str(index), upload=upload)
        await refused("project_too_many_waiting", rows.ask({**CALL, "checksum": "overflow"}, candidate=new_id()))

    calls(check)


async def stored_upload(rows, name):
    async with rows._pool.acquire() as connection:
        return await connection.fetchval(f"SELECT upload FROM {rows._uploads} WHERE id=$1", name)


@pytest.mark.parametrize(("ending", "state"), [("deny", waiting.DENIED), ("stop", waiting.OVER)])
def test_denying_or_stopping_an_upload_forgets_its_approval_text(calls, ending, state):
    async def check(rows, _where):
        name = await ask(rows, upload={"site": "files.example", "new_host": False})
        assert await stored_upload(rows, name)
        if ending == "deny":
            stopped = await rows.answer(name, owner=CALL["lender_subject"], approve=False)
        else:
            stopped = await rows.stop_waiting(name, owner=CALL["lender_subject"])
        assert stopped["state"] == state and stopped["upload"] == ""
        assert await stored_upload(rows, name) == ""

    calls(check)


@pytest.mark.parametrize(("before", "clock", "after"), [
    (waiting.WAITING, "until", waiting.OVER),
    (waiting.APPROVED, "until", waiting.OVER),
    (waiting.SENDING, "used_at", waiting.UNKNOWN),
])
def test_expiring_an_upload_forgets_its_approval_text(calls, before, clock, after):
    async def check(rows, where):
        acts = hub_service("upload_act_store").PostgresUploadActs(**where, application="board")
        await acts.ensure_schema()
        details = {"site": "files.example", "new_host": False}
        name = await ask(rows, upload=details)
        if before in (waiting.APPROVED, waiting.SENDING):
            assert await approve(rows, name)
        if before == waiting.SENDING:
            assert await rows.use(name, {**CALL, "upload": details})
        assert await stored_upload(rows, name)
        async with rows._pool.acquire() as connection:
            await connection.execute(f"UPDATE {rows._uploads} SET {clock}=NOW()-INTERVAL '11 minutes' WHERE id=$1", name)
        expired = await rows.read(name, owner=CALL["lender_subject"])
        assert expired["state"] == after and expired["upload"] == ""
        await rows.expired_uploads()
        assert await stored_upload(rows, name) == ""

    calls(check)


@pytest.mark.parametrize("outcome", [waiting.SENT, waiting.FAILED, waiting.UNKNOWN])
def test_finishing_an_upload_clears_the_approval_text(calls, outcome):
    async def check(rows, _where):
        details = {"site": "files.example", "new_host": False}
        name = await ask(rows, upload=details)
        assert await approve(rows, name)
        spent = await rows.use(name, {**CALL, "upload": details})
        assert waiting.upload_of(spent) == details
        await rows.end(name, outcome)
        ended = await rows.read(name, owner=CALL["lender_subject"])
        assert ended["state"] == outcome
        assert ended["upload"] == ""
        assert await stored_upload(rows, name) == ""

    calls(check)


async def upload_test_loan(where):
    loans = hub_service("project_server_loan").PostgresProjectServerLoans(**where, application="board")
    await loans.ensure_schema()
    async with where["pool"].acquire() as connection:
        await connection.execute(f"""
            INSERT INTO {loans._table} (loan_id, application, project_ref, lender_subject, connector_id,
                incarnation, lender_term, tools_allowed, tools, changed_by, ways)
            VALUES ('loan-1','board','library','ana','connector','first','term','{{}}','{{}}','ana',
                    '{{"add":{{"always":true}}}}')
        """)
    return loans, {**CALL, "revision": 1}


@pytest.mark.parametrize(("reported", "copy_dropped"), [
    (None, False), (None, True), (waiting.SENT, True), (waiting.FAILED, True), (waiting.DENIED, True),
])
def test_expiring_an_act_closes_its_linked_question_and_preserves_recorded_outcomes(calls, reported, copy_dropped):
    async def check(rows, where):
        upload_store = hub_service("upload_act_store")
        acts = upload_store.PostgresUploadActs(**where, application="board")
        await acts.ensure_schema()
        _loans, loan = await upload_test_loan(where)
        owner = CALL["lender_subject"]
        details = {"site": "files.example", "new_host": False}
        question = await ask(rows, upload=details)
        if reported == waiting.DENIED:
            assert await rows.answer(question, owner=owner, approve=False)
        else:
            assert await approve(rows, question)
            assert await rows.use(question, {**CALL, "upload": details})
            if reported is not None:
                await rows.end(question, reported)
        act = "linked"
        until = datetime.now(timezone.utc) + timedelta(minutes=5)
        scope = {"access_id": CALL["access_id"], "client_id": CALL["client_id"]}
        assert await acts.begin(id=act, loan=loan, binding="bound", staged_ref="staged:fixture", receipt="receipt",
                                until=until, mode="once", waiting_id=question, copy_key="", last_tool="finish",
                                reference_name="reference", sha256="d" * 64, size=5, **scope)
        async with where["pool"].acquire() as connection:
            await connection.execute(f"UPDATE {acts._table} SET until=NOW()-INTERVAL '1 second', dropped=$2 WHERE id=$1",
                                     act, copy_dropped)
            await connection.execute(f"UPDATE {rows._uploads} SET used_at=NOW()-INTERVAL '11 minutes' WHERE id=$1", question)

        expected = reported or waiting.UNKNOWN
        assert (await rows.read(question, owner=owner))["state"] == expected
        if reported is None:
            assert await stored_upload(rows, question)
        await rows.expired_uploads()
        assert (await rows.read(question, owner=owner))["state"] == expected
        assert await stored_upload(rows, question) == ""
        async with where["pool"].acquire() as connection:
            assert await connection.fetchval(f"SELECT state FROM {rows._uploads} WHERE id=$1", question) == expected

    calls(check)


def test_an_expired_question_forgets_text_even_when_the_first_file_removal_fails(calls, monkeypatch):
    from test_oauth_discovery import _load_entrypoint_module

    async def check(rows, where):
        module = _load_entrypoint_module()
        entrypoint = SimpleNamespace(pg_pool=where["pool"])
        acts = module.PostgresUploadActs(**where, application="board")
        await acts.ensure_schema()
        dropped = []

        async def delete(owner, ref):
            assert owner == CALL["lender_subject"] and ref == "staged:fixture"
            dropped.append(ref)
            if len(dropped) == 1:
                raise OSError("the fixture store is temporarily unavailable")

        monkeypatch.setattr(module, "_project_servers_config", lambda _: SimpleNamespace(enabled=True))
        monkeypatch.setattr(module, "_waiting_calls", lambda _: rows)
        monkeypatch.setattr(module, "_upload_acts", lambda _: acts)
        monkeypatch.setattr(module, "_staged_files", lambda _: module.StagedFiles(delete=delete))
        staged = json.dumps([{"staged_ref": "staged:fixture"}])
        question = await ask(rows, upload={"site": "files.example"}, staged=staged)
        async with where["pool"].acquire() as connection:
            await connection.execute(f"UPDATE {rows._uploads} SET until=NOW()-INTERVAL '1 second' WHERE id=$1", question)
        tick = module.ConnectionHubEntrypoint.prune_project_upload_files
        assert (await tick(entrypoint))["dropped"] == 0
        assert await stored_upload(rows, question) == ""
        assert (await rows.read(question, owner=CALL["lender_subject"]))["staged"] == staged
        assert (await tick(entrypoint))["dropped"] == 1
        assert json.loads((await rows.read(question, owner=CALL["lender_subject"]))["staged"]) == []
        assert len(dropped) == 2

    calls(check)


@pytest.mark.parametrize("change", ["new_signin", "same_signin_new_yes", "ask_each_time"])
def test_remembered_upload_hosts_end_with_the_loan_approval(calls, change):
    async def check(rows, where):
        loans, first = await upload_test_loan(where)
        hosts = ("uploads.example", "other-files.example")
        for host in hosts:
            name = await ask(rows, was_always=True, checksum=host, upload={"site": host, "new_host": True, "revision": first["revision"]})
            assert await rows.answer(name, owner="ana", approve=True, checksum=host, remember_upload=True)
        for host in hosts:
            assert await rows.upload_site_allowed(loan=first, host=host)

        async with where["pool"].acquire() as connection:
            legacy = {"site": "legacy.example", "incarnation": first["incarnation"]}
            await connection.execute(f"UPDATE {loans._table} SET upload_sites=upload_sites || $1::jsonb", json.dumps([legacy]))
            assert not await rows.upload_site_allowed(loan=first, host=legacy["site"])
            if change == "new_signin":
                await connection.execute(f"UPDATE {loans._table} SET incarnation='second', revision=revision+1 WHERE loan_id='loan-1'")
            elif change == "same_signin_new_yes":
                # Older binaries never changed the remembered-host JSON.
                await connection.execute(f"UPDATE {loans._table} SET revision=revision+1 WHERE loan_id='loan-1'")
        if change == "ask_each_time":
            await loans.each_time_again(project_ref="library", loan_id="loan-1", tools=["add"], changed_by="ana", expected_revision=1)
        current = await loans.read(project_ref="library", loan_id="loan-1")
        assert current["revision"] == 2
        for host in hosts:
            assert not await rows.upload_site_allowed(loan=first, host=host)
            assert not await rows.upload_site_allowed(loan=current, host=host)

    calls(check)


def test_upload_approval_and_act_commit_together_at_each_approval(calls):
    async def check(rows, where):
        upload_store = hub_service("upload_act_store")
        acts = upload_store.PostgresUploadActs(**where, application="board")
        await acts.ensure_schema()
        loans, loan = await upload_test_loan(where)
        upload = {"site": "files.example", "new_host": False}
        question = {**CALL, "upload": upload}
        approval = await ask(rows, upload=upload)
        assert await approve(rows, approval)
        until = datetime.now(timezone.utc) + timedelta(minutes=5)
        scope = {"access_id": CALL["access_id"], "client_id": CALL["client_id"]}

        async def consume(connection):
            return await rows.use_on(connection, approval, question)

        async def start(id):
            try:
                return await acts.begin(
                    id=id, loan=loan, binding="bound", staged_ref=f"staged:{id}", receipt="receipt",
                    until=until, mode="once", waiting_id=approval, copy_key="key", reference_name="reference",
                    last_tool="finish", sha256="d" * 64, size=5, consume_approval=consume, **scope,
                )
            except REFUSED as refusal:
                assert refusal.reason == "project_waiting_call_over"
                return False

        first, second = await asyncio.gather(start("act1"), start("act2"))
        assert first != second
        accepted = "act1" if first else "act2"
        assert await acts.read(id="act2" if first else "act1", **scope) is None

        host_details = {"site": "elsewhere.example", "new_host": True}
        second_approval = await ask(rows, checksum="another", upload=host_details)
        assert await approve(rows, second_approval, checksum="another")

        async def consume_host(connection):
            return await rows.use_on(connection, second_approval, {**question, "upload": host_details, "checksum": "another"})

        async def bytes_grant():
            return await acts.advance(
                id=accepted, binding="bound", phase=upload_store.FIRST, receipt="receipt",
                next_phase=upload_store.BYTES, next_receipt="receipt", host="elsewhere.example",
                address_sha256="b" * 64, copy_key="single-copy", waiting_id=second_approval, consume_approval=consume_host,
                loan=loan, **scope,
            )

        grants = [one for one in await asyncio.gather(bytes_grant(), bytes_grant()) if one is not None]
        assert len(grants) == 1 and grants[0]["until"] == until
        assert grants[0]["address_sha256"] == "b" * 64
        copy = {"lender_subject": CALL["lender_subject"], "staged_ref": f"staged:{accepted}", "copy_key": "single-copy"}
        assert await acts.pending_copy(**copy)
        claims = await asyncio.gather(acts.claim_copy(loan=loan, **copy), acts.claim_copy(loan=loan, **copy))
        assert claims.count(True) == 1
        assert (await rows.read(second_approval, owner=CALL["lender_subject"]))["state"] == waiting.SENDING
        async with where["pool"].acquire() as connection:
            await connection.execute(f"UPDATE {loans._table} SET revision=revision+1 WHERE loan_id='loan-1'")
        await refused("project_upload_permission_changed", acts.advance(
            id=accepted, binding="bound", phase=upload_store.COPY, receipt="receipt",
            next_phase=upload_store.LAST, next_receipt="receipt", loan=loan, **scope,
        ))
        assert (await acts.read(id=accepted, **scope))["phase"] == upload_store.COPY

    calls(check)
