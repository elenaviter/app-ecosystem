from __future__ import annotations

import asyncio
import copy
import os
import uuid

import pytest
from hub_services import hub_service

_loan = hub_service("project_account_loan")
END_ADMIN = _loan.END_ADMIN
END_LENDER = _loan.END_LENDER
PostgresProjectAccountLoans = _loan.PostgresProjectAccountLoans
ProjectAccountLoanError = _loan.ProjectAccountLoanError
call_name = _loan.call_name
covers = _loan.covers
loan_id_of = _loan.loan_id_of
normalized_rights = _loan.normalized_rights
_question = hub_service("project_account_question")
PostgresProjectAccountQuestions = _question.PostgresProjectAccountQuestions
checked_accounts = _question.checked_accounts
_use = hub_service("project_account_use")
KEEP_DAYS = _use.KEEP_DAYS
PostgresProjectAccountTrace = _use.PostgresProjectAccountTrace

LIBRARY, CHOIR = "project:library", "project:choir"
READ, EDIT, SEND = "docs:read", "docs:write", "mail:send"
ACCOUNT = {"lender_subject": "ana", "provider_id": "google", "account_id": "account-1", "incarnation": "first",
           "lender_term": "term-1"}


def refused(reason, work):
    with pytest.raises(ProjectAccountLoanError, match=f"^{reason}$"):
        return work()


async def refuses(reason, work):
    with pytest.raises(ProjectAccountLoanError, match=f"^{reason}$"):
        await work


def test_a_call_names_the_record_and_never_an_ordinary_account():
    loan_id = uuid.uuid4().hex
    assert loan_id_of(call_name(loan_id)) == loan_id
    assert loan_id_of("account-1") == loan_id_of("") == loan_id_of(None) == ""
    for name in ("pa_", "pa_x", f"pa_{loan_id}0", f"pa_{loan_id.upper()}G", f"pa_{loan_id}:document"):
        refused("project_account_loan_invalid", lambda: loan_id_of(name))


def test_rights_are_exact_names_and_a_wildcard_is_none():
    assert normalized_rights([EDIT, READ, READ]) == (READ, EDIT)
    assert normalized_rights([]) == ()
    for bad in ("docs:read", None, ["*"], ["docs"], ["docs:*"], [""], [" docs:read"], [1], ["a:b"] * 65):
        refused("project_account_rights_invalid", lambda: normalized_rights(bad))


def test_only_an_open_record_with_every_needed_right_covers_a_call():
    loan = {"ended_at": None, "rights": (READ,)}
    assert covers(loan, [READ])
    assert not covers(loan, [READ, EDIT]) and not covers(loan, []) and not covers({**loan, "ended_at": "now"}, [READ])


@pytest.fixture
def run():
    dsn = os.environ.get("CONNECTION_HUB_TEST_POSTGRES_DSN")
    if not dsn:
        pytest.skip("CONNECTION_HUB_TEST_POSTGRES_DSN is not set")
    asyncpg = pytest.importorskip("asyncpg")

    def go(test):
        async def body():
            pool = await asyncpg.create_pool(dsn, min_size=1, max_size=8)
            loans = PostgresProjectAccountLoans(pool=pool, tenant="t" + uuid.uuid4().hex[:10], project="p",
                                                application="board")
            try:
                await asyncio.gather(loans.ensure_schema(), loans.ensure_schema())
                await test(loans)
            finally:
                async with pool.acquire() as connection:
                    await connection.execute(f"DROP SCHEMA IF EXISTS {loans._schema} CASCADE")
                await pool.close()
        asyncio.run(body())
    return go


def test_a_higher_level_needs_the_lender_and_a_lower_one_does_not(run):
    async def body(loans):
        loan = await loans.allow(project_ref=LIBRARY, rights=[READ, EDIT], **ACCOUNT)
        one = {"project_ref": LIBRARY, "loan_id": loan["loan_id"], "changed_by": "ben"}
        await refuses("lender_must_allow", loans.set_rights(rights=[READ, SEND], expected_revision=1, **one))
        lower = await loans.set_rights(rights=[READ], expected_revision=1, **one)
        assert (lower["rights"], lower["rights_allowed"], lower["changed_by"]) == ((READ,), (READ, EDIT), "ben")
        again = await loans.set_rights(rights=[EDIT, READ], expected_revision=2, **one)
        assert again["rights"] == (READ, EDIT)
        off = await loans.set_rights(rights=[], expected_revision=3, **one)
        assert not covers(off, [READ])
        raised = await loans.allow(project_ref=LIBRARY, rights=[SEND], expected_revision=4, **ACCOUNT)
        assert raised["loan_id"] == loan["loan_id"]
        assert (raised["rights"], raised["rights_allowed"]) == ((SEND,), (SEND,)), "the latest yes is the whole of it"
    run(body)


@pytest.mark.parametrize("ben_first", [False, True])
def test_what_the_lender_took_back_no_other_admin_gives_again(run, ben_first):
    async def body(loans):
        loan = await loans.allow(project_ref=LIBRARY, rights=[READ, EDIT], **ACCOUNT)
        one = {"project_ref": LIBRARY, "loan_id": loan["loan_id"]}
        if ben_first:   # then her word changes nothing that counts, and is the limit all the same
            loan = await loans.set_rights(rights=[READ], changed_by="ben", expected_revision=1, **one)
        lower = await loans.set_rights(rights=[READ], changed_by="ana", expected_revision=loan["revision"], **one)
        assert (lower["rights"], lower["rights_allowed"], lower["changed_by"]) == ((READ,), (READ,), "ana")
        same = await loans.set_rights(rights=[READ], changed_by="ana", expected_revision=lower["revision"], **one)
        assert same["revision"] == lower["revision"], "the same word again changes nothing"
        off = await loans.set_rights(rights=[], changed_by="ana", expected_revision=same["revision"], **one)
        assert (off["rights"], off["rights_allowed"]) == ((), ())
        for who in ("ben", "ana"):   # she too raises it only on the page that asks her
            await refuses("lender_must_allow", loans.set_rights(rights=[READ], changed_by=who, expected_revision=off["revision"], **one))
        again = await loans.allow(project_ref=LIBRARY, rights=[READ], expected_revision=off["revision"], **ACCOUNT)
        assert again["loan_id"] == loan["loan_id"] and covers(again, [READ])
    run(body)


@pytest.mark.parametrize("now", [{}, {"lender_term": "term-2"}, {"incarnation": "second"}])
def test_an_earlier_yes_brings_nothing_back(run, now):
    async def body(loans):
        await loans.allow(project_ref=LIBRARY, rights=[READ, EDIT], **ACCOUNT)
        new = await loans.allow(project_ref=LIBRARY, rights=[READ], expected_revision=1, **{**ACCOUNT, **now})
        assert (new["rights"], new["rights_allowed"]) == ((READ,), (READ,))
    run(body)


def test_an_ended_record_stays_ended_and_the_same_account_gets_a_new_one(run):
    async def body(loans):
        loan = await loans.allow(project_ref=LIBRARY, rights=[READ], **ACCOUNT)
        one = {"project_ref": LIBRARY, "loan_id": loan["loan_id"]}
        ended = await loans.end(ended_by="ben", reason=END_ADMIN, **one)
        assert (await loans.end(ended_by="ana", reason=END_LENDER, **one)) == ended
        assert (ended["ended_by"], ended["end_reason"]) == ("ben", END_ADMIN)
        await refuses("project_account_loan_ended",
                      loans.set_rights(rights=[READ], changed_by="ana", expected_revision=ended["revision"], **one))
        assert await loans.open_in_project(LIBRARY) == []
        new = await loans.allow(project_ref=LIBRARY, rights=[READ], **ACCOUNT)
        assert new["loan_id"] != loan["loan_id"]
        assert (await loans.read(**one))["ended_at"] is not None
    run(body)


def test_a_record_belongs_to_its_project_alone(run):
    async def body(loans):
        loan = await loans.allow(project_ref=LIBRARY, rights=[READ], **ACCOUNT)
        other = {"project_ref": CHOIR, "loan_id": loan["loan_id"]}
        assert await loans.read(**other) is None
        await refuses("project_account_loan_not_found", loans.end(ended_by="eva", reason=END_ADMIN, **other))
        shop = copy.copy(loans)   # another application may name a project of its own the same
        shop._application = "shop"
        assert await shop.read(project_ref=LIBRARY, loan_id=loan["loan_id"]) is None
        assert await shop.open_in_project(LIBRARY) == [] and await shop.end_project(project_ref=LIBRARY, ended_by="x") == 0
        await refuses("project_account_loan_not_found",
                      loans.set_rights(rights=[], changed_by="eva", expected_revision=1, **other))
        assert covers(await loans.read(project_ref=LIBRARY, loan_id=loan["loan_id"]), [READ])
    run(body)


def test_what_ends_with_the_account_the_role_and_the_project(run):
    async def body(loans):
        for project in (LIBRARY, CHOIR):
            await loans.allow(project_ref=project, rights=[READ], **ACCOUNT)
            await loans.allow(project_ref=project, rights=[READ], **{**ACCOUNT, "account_id": "account-2"})
            await loans.allow(project_ref=project, rights=[READ], **{**ACCOUNT, "lender_subject": "ben"})
        assert len(await loans.open_of_lender("ana")) == 4
        assert await loans.end_account(lender_subject="ana", provider_id="google", account_id="account-1",
                                       ended_by="ana") == 2
        assert await loans.end_lender(project_ref=CHOIR, lender_subject="ana", ended_by="application") == 1
        assert [one["project_ref"] for one in await loans.open_of_lender("ana")] == [LIBRARY]
        assert await loans.end_project(project_ref=LIBRARY, ended_by="application") == 2
        assert [one["lender_subject"] for one in await loans.open_in_project(CHOIR)] == ["ben"]
    run(body)


def test_of_two_changes_at_once_one_wins_and_the_other_is_told(run):
    async def body(loans):
        results = await asyncio.gather(*(loans.allow(project_ref=LIBRARY, rights=[READ], **ACCOUNT) for _ in range(6)),
                                       return_exceptions=True)
        won = [one for one in results if isinstance(one, dict)]
        assert len(won) == 1 and {str(one) for one in results if one is not won[0]} == {
            "project_account_revision_conflict"}
        change = {"project_ref": LIBRARY, "loan_id": won[0]["loan_id"], "expected_revision": 1}
        results = await asyncio.gather(loans.set_rights(rights=[], changed_by="ben", **change),
                                       loans.set_rights(rights=[], changed_by="eva", **change), return_exceptions=True)
        assert sorted(type(one).__name__ for one in results) == ["ProjectAccountLoanError", "dict"]
        assert len(await loans.open_in_project(LIBRARY)) == 1
    run(body)


def test_an_end_that_rolls_back_with_its_disconnect_leaves_the_record_open(run):
    async def body(loans):
        await loans.allow(project_ref=LIBRARY, rights=[READ], **ACCOUNT)
        async with loans._pool.acquire() as connection:
            transaction = connection.transaction()
            await transaction.start()
            assert await loans.end_account(lender_subject="ana", provider_id="google", account_id="account-1",
                                           ended_by="ana", connection=connection) == 1
            await transaction.rollback()
        assert len(await loans.open_in_project(LIBRARY)) == 1
    run(body)


def test_the_trace_names_agent_right_and_refusal_and_is_dropped_after_its_time(run):
    async def body(loans):
        trace = PostgresProjectAccountTrace(pool=loans._pool, tenant="x", project="p")
        trace._schema, trace._table = loans._schema, f"{loans._schema}.connection_hub_project_account_use"
        trace._readers = f"{loans._schema}.connection_hub_project_letter_reader"
        await asyncio.gather(trace.ensure_schema(), trace.ensure_schema())
        loan = await loans.allow(project_ref=LIBRARY, rights=[READ], **ACCOUNT)
        for refused_with in ("", "lender_must_allow"):
            await trace.write(loan=loan, access_id="card", client_id="agent", right=READ, operation="object.get",
                              refused=refused_with)
        rows = await trace.read(project_ref=LIBRARY, loan_id=loan["loan_id"])
        assert {(row["client_id"], row["right_name"], row["refused"]) for row in rows} == {
            ("agent", READ, ""), ("agent", READ, "lender_must_allow")}
        assert await trace.read(project_ref=CHOIR, loan_id=loan["loan_id"]) == []
        async with loans._pool.acquire() as connection:
            await connection.execute(
                f"UPDATE {trace._table} SET at = NOW() - make_interval(days => $1) WHERE refused <> ''", KEEP_DAYS + 1)
        assert await trace.prune() == 1
        assert len(await trace.read(project_ref=LIBRARY, loan_id=loan["loan_id"])) == 1
    run(body)


ASKED = {"provider_id": "google", "account_id": "account-1", "incarnation": "first", "rights": [READ],
         "expected_revision": 0}


def test_a_question_names_each_account_once_with_its_rights():
    assert checked_accounts([ASKED]) == [ASKED]
    for bad in ([], "x", None, [ASKED, ASKED], [{**ASKED, "rights": []}], [{**ASKED, "more": 1}],
                [{**ASKED, "expected_revision": True}], [{**ASKED, "account_id": ""}], [ASKED] * 21):
        refused("project_account_question_invalid", lambda: checked_accounts(bad))


def test_a_question_is_for_one_person_in_one_browser_and_answered_once(run):
    async def body(loans):
        questions = PostgresProjectAccountQuestions(pool=loans._pool, tenant="x", project="p", application="board")
        questions._schema, questions._table = loans._schema, f"{loans._schema}.connection_hub_project_account_question"
        await questions.ensure_schema()
        me = {"owner_subject": "ana", "session": "browser-1"}
        name = await questions.ask(project_ref=LIBRARY, accounts=[ASKED], **me)
        assert await questions.read(name, **me) == {"project_ref": LIBRARY, "accounts": [ASKED]}
        for other in ({**me, "owner_subject": "ben"}, {**me, "session": "browser-2"}, {**me, "session": ""}):
            assert await questions.read(name, **other) is None
            assert await questions.take(name, **other) is None
        assert await questions.read(name + "x", **me) is None
        taken = await asyncio.gather(*(questions.take(name, **me) for _ in range(5)))
        assert len([one for one in taken if one]) == 1
        assert await questions.read(name, **me) is None
        late = await questions.ask(project_ref=LIBRARY, accounts=[ASKED], **me)
        async with loans._pool.acquire() as connection:
            await connection.execute(f"UPDATE {questions._table} SET expires_at = NOW() - INTERVAL '1 second'")
        assert await questions.take(late, **me) is None
    run(body)


def test_a_yes_to_several_accounts_is_saved_whole_or_not_at_all(run):
    async def body(loans):
        one = {"project_ref": LIBRARY, "rights": [READ], **ACCOUNT}
        await loans.allow(**one)
        two = {**one, "account_id": "account-2"}
        await refuses("project_account_revision_conflict", loans.allow_all([two, one]))
        assert [row["account_id"] for row in await loans.open_in_project(LIBRARY)] == ["account-1"]
        saved = await loans.allow_all([two, {**one, "expected_revision": 1}])
        assert [row["account_id"] for row in saved] == ["account-1", "account-2"]
    run(body)
