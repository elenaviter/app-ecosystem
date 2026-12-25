"""A person opens a page that shows something from an account of its project: who may, what is read, and how often."""

from __future__ import annotations

import asyncio
import json
import os
import uuid
from dataclasses import replace
from types import SimpleNamespace

import httpx
import pytest

from connection_hub.delegated_to_kdcube.models import ConnectedAccount
from connection_hub.invocation_policy.models import POLICY_ALWAYS, POLICY_ONCE
from hub_services import hub_service

use, pages, proof = (hub_service(name) for name in ("project_account_use", "project_page_questions", "account_lender_proof"))
Refused = use.ProjectAccountRefused
LIBRARY, PAGE, LOAN, READ = "library", "page:shelves", "a" * 32, "docs:read"
KEY, SECOND_KEY = "secret-key-one", "secret-key-two"
SECRET = "s" * 40


def file(number, name="Shelf list", **more):
    return {"id": f"{number:030d}", "name": name, "modifiedTime": "2026-12-01T10:00:00.000Z", **more}


class World:
    """Ana, an admin of the library, allowed the page to show documents of her account. Ben opens it."""

    def __init__(self):
        self.page = pages.PageAllowed(artifact=PAGE, question="google.docs.newest", count=5, provider_id="google",
                                      loan_id=LOAN, allowed_by="ana", control_id="c", holder_subject="owner")
        self.loan = {"loan_id": LOAN, "project_ref": LIBRARY, "lender_subject": "ana", "provider_id": "google",
                     "account_id": "acc-1", "incarnation": "first", "rights": (READ,), "rights_allowed": (READ,),
                     "lender_term": "term-1", "ended_at": None}
        self.account = ConnectedAccount(account_id="acc-1", provider_id="google", external_subject="10042",
                                        email="team@library.example", claims=(READ,), credential_id="key-1",
                                        incarnation="first")
        self.role = use.LenderRole(True, "term-1")
        self.control = SimpleNamespace(issuer_kind="application", issuer_ref=LIBRARY, composition_mode="and", properties={})
        self.places, self.policies = {"door": (READ,)}, ()
        self.room, self.broken, self.projects = True, set(), {LIBRARY}
        self.seconds = 25.0
        self.rows, self.asked, self.marked, self.claims, self.keys = [], [], [], [], [KEY, SECOND_KEY]
        self.google = lambda request: httpx.Response(200, json={"files": [file(1)]})

    def answers(self, name):
        if name in self.broken:
            raise RuntimeError("team@library.example secret-key")

    async def allowed(self, project_ref, artifact, person):
        self.answers("board")
        assert (project_ref, artifact, person) == (LIBRARY, "asked-page", "ben")
        if self.page is None:
            raise Refused("page_not_allowed")
        return self.page

    async def read(self, *, project_ref, loan_id):
        return self.loan if (project_ref, loan_id) == (LIBRARY, LOAN) else None

    async def end(self, *, reason, **_):
        self.loan.update(ended_at="now", end_reason=reason)

    async def write_opening(self, *, loan, person, artifact, right, refused, most):
        self.answers("trace")
        if self.room:
            self.rows.append((loan["loan_id"], person, artifact, right, refused))
        return self.room

    async def lender_role(self, project_ref, subject, caller):
        assert (project_ref, subject, caller) == (LIBRARY, "ana", "ben")
        return self.role

    async def account_of(self, subject, _provider, account_id):
        assert (subject, account_id) == ("ana", "acc-1")
        return self.account

    async def held(self, control_id, holder):
        self.answers("control")
        assert (control_id, holder) == ("c", "owner")
        return self.control and SimpleNamespace(card=self.control, policies=self.policies,
                                                effective=SimpleNamespace(resource_grants=self.places))

    def client_of(self, subject):
        assert subject == "ana"   # never the person who opens the page

        async def ensure_claim(*, force_refresh, claim, **_):
            self.claims.append(claim)
            key = self.keys[1 if force_refresh else 0]
            return SimpleNamespace(ok=bool(key), credential=SimpleNamespace(credential={"access_token": key}))

        async def mark(account_id):
            self.marked.append(account_id)
        return SimpleNamespace(ensure_claim=ensure_claim, mark_account_auth_failure=mark)

    async def answer(self, request):
        self.asked.append(request)
        reply = self.google(request)
        return await reply if asyncio.iscoroutine(reply) else reply

    def opens(self):
        door = pages.ProjectPageDoor(
            loans=self, trace=self, lender_role=self.lender_role, account=self.account_of, claim_of=lambda _p, right: right,
            offered=frozenset({READ}), counts_for=lambda one: one in self.projects, allowed=self.allowed, held=self.held, client_of=self.client_of,
            transport=httpx.MockTransport(self.answer), seconds=self.seconds)
        return door.open(person="ben", project_ref=LIBRARY, artifact="asked-page")

    def refuses(self, reason):
        with pytest.raises(Refused) as caught:
            asyncio.run(self.opens())
        assert caught.value.reason == reason
        assert "library.example" not in str(caught.value) and "secret" not in str(caught.value)
        assert self.asked == []


@pytest.fixture
def world():
    return World()


def test_a_member_sees_the_newest_documents_of_the_admins_account(world):
    answer = asyncio.run(world.opens())
    assert answer == {"ok": True, "kind": "list", "question": "google.docs.newest", "account": "team@library.example", "rows": [
        {"title": "Shelf list", "url": f"https://docs.google.com/document/d/{1:030d}/edit", "at": "2026-12-01T10:00:00+00:00"}]}
    [asked] = world.asked
    assert (asked.method, asked.url.host, asked.url.path) == ("GET", "www.googleapis.com", "/drive/v3/files")
    assert (asked.url.params["pageSize"], asked.url.params["fields"]) == ("5", "files(id,name,modifiedTime)")
    assert world.rows == [(LOAN, "ben", PAGE, READ, "")]   # the page as the application names it, not as the browser did
    assert KEY not in json.dumps(answer)


@pytest.mark.parametrize("reason, change", [
    ("page_not_allowed", lambda w: setattr(w, "page", None)),
    ("page_question_unknown", lambda w: setattr(w, "page", replace(w.page, question="google.mail.newest"))),
    ("project_accounts_off", lambda w: w.projects.clear()),
    ("page_question_unknown", lambda w: setattr(w, "page", replace(w.page, count=21))),
    ("page_question_unknown", lambda w: setattr(w, "page", replace(w.page, provider_id="slack"))),
    ("project_account_loan_not_found", lambda w: setattr(w, "page", replace(w.page, loan_id="b" * 32))),
    ("page_account_of_somebody_else", lambda w: setattr(w, "page", replace(w.page, allowed_by="cleo"))),
    ("project_account_loan_ended", lambda w: w.loan.update(ended_at="now")),
    ("project_account_right_not_given", lambda w: w.loan.update(rights=())),
    ("project_does_not_allow_this", lambda w: setattr(w, "places", {"door": ("docs:write",)})),
    ("project_does_not_allow_this", lambda w: setattr(w, "control", None)),
    ("project_does_not_allow_this", lambda w: setattr(w.control, "issuer_ref", "choir")),
    ("project_does_not_allow_this", lambda w: setattr(w.control, "issuer_kind", "project")),
    ("project_account_not_with_either_one", lambda w: setattr(w.control, "composition_mode", "or")),
    ("project_control_unavailable", lambda w: w.broken.add("control")),
    ("page_answer_unavailable", lambda w: w.broken.add("board")),
    ("project_account_trace_unavailable", lambda w: w.broken.add("trace")),
    ("lender_no_longer_admin", lambda w: setattr(w, "role", use.LenderRole(False, ""))),
    ("lender_no_longer_admin", lambda w: setattr(w, "role", use.LenderRole(True, "term-2"))),
    ("project_account_paused", lambda w: setattr(w, "role", use.LenderRole(True, "term-1", "2026-12-26"))),
    ("project_account_loan_ended", lambda w: setattr(w, "account", replace(w.account, incarnation="second", external_subject=""))),
    ("lender_must_allow_at_the_provider", lambda w: setattr(w, "account", replace(w.account, claims=()))),
    ("page_opened_too_often", lambda w: setattr(w, "room", False)),
])
def test_nothing_is_read_when_one_thing_is_missing(world, reason, change):
    change(world)
    world.refuses(reason)


def test_ask_me_each_time_at_that_place_is_a_no_and_elsewhere_it_is_not(world):
    def policy(mode, resource):
        return SimpleNamespace(mode=mode, authority=SimpleNamespace(resource=resource))
    world.policies = (policy(POLICY_ONCE, "another"), policy(POLICY_ALWAYS, "door"))
    assert asyncio.run(world.opens())["ok"]
    world.asked.clear()
    world.policies = (policy(POLICY_ONCE, "door"),)
    world.refuses("project_account_asks_each_time")
    assert world.rows[-1][-1] == "project_account_asks_each_time"   # the account's person can look up why


def test_a_title_is_one_line_of_text_and_the_address_is_made_here(world):
    world.google = lambda _request: httpx.Response(200, json={"files": [
        file(1, "<b>Open</b>\n\u202eon Sundays", webViewLink="https://elsewhere.example"), {**file(2), "id": "../../x"},
        "no file", file(3, ""), file(4, "x" * 900, modifiedTime="soon")]})
    rows = asyncio.run(world.opens())["rows"]
    assert [row["title"] for row in rows] == ["<b>Open</b> on Sundays", "Untitled", "x" * 300]
    assert all(row["url"].startswith("https://docs.google.com/document/d/0") for row in rows) and rows[2]["at"] == ""


def test_an_old_key_is_renewed_once_and_then_the_account_must_sign_in(world):
    world.google = lambda request: httpx.Response(
        200 if request.headers["authorization"].endswith(SECOND_KEY) else 401, json={"files": []})
    assert asyncio.run(world.opens())["rows"] == [] and world.marked == []
    world.google = lambda _request: httpx.Response(401)
    with pytest.raises(Refused, match="lender_must_sign_in_again"):
        asyncio.run(world.opens())
    assert world.marked == ["acc-1"] and len(world.asked) == 4


@pytest.mark.parametrize("status, word", [(429, "page_try_again"), (500, "page_try_again"), (404, "page_not_available")])
def test_googles_own_message_never_reaches_the_browser(world, status, word):
    world.google = lambda _request: httpx.Response(status, text="team@library.example")
    answer = asyncio.run(pages.shown(world.opens()))
    assert answer["error"] == word and "example" not in json.dumps(answer)


@pytest.mark.parametrize("reason, word", [
    ("userRateLimitExceeded", "page_try_again"), ("insufficientPermissions", "page_not_available"), (None, "page_not_available")])
def test_a_missing_permission_at_google_is_no_reason_to_try_again(world, reason, word):
    world.google = lambda _request: httpx.Response(403, json={"error": {"errors": [{"reason": reason}]}} if reason else [])
    assert asyncio.run(pages.shown(world.opens()))["error"] == word


def test_one_reading_ends_in_time_however_slowly_google_sends(world):
    class Slow(httpx.AsyncByteStream):
        async def __aiter__(self):
            while True:
                yield b" "
                await asyncio.sleep(0.01)
    world.seconds, world.google = 0.1, lambda _request: httpx.Response(200, stream=Slow())
    assert asyncio.run(pages.shown(world.opens()))["error"] == "page_try_again"
    assert world.rows == [(LOAN, "ben", PAGE, READ, "")]


def test_only_a_listed_project_and_the_next_opening_hears_that_it_was_taken_off(world):
    assert asyncio.run(world.opens())["ok"]
    world.projects, world.broken = {"choir"}, {"board"}   # the application isn't even asked
    world.asked.clear()
    world.refuses("project_accounts_off")


def test_the_browser_hears_one_of_three_words_and_never_why(world):
    world.loan["rights"] = ()
    assert asyncio.run(pages.shown(world.opens())) == {"ok": False, "error": "page_not_available", "status": 409}
    world.loan["rights"], world.room = (READ,), False
    assert asyncio.run(pages.shown(world.opens()))["error"] == "page_try_later"
    world.room = True
    world.broken.add("board")
    assert asyncio.run(pages.shown(world.opens()))["error"] == "page_try_again"


def signed(**changes):
    return proof.sign_page_question(**{"secret": SECRET, "application": "board", "tenant": "t", "project": "p",
                                       "project_ref": LIBRARY, "artifact": PAGE, "subject": "ben", **changes})


def test_an_answer_counts_only_for_exactly_this_question():
    question = signed()
    answer = {"ok": True, "request": dict(question["request"]), "control": {"control_id": "c", "holder_subject": "owner"},
              "page": {"artifact": PAGE, "digest": "d", "right": READ, "question": "google.docs.newest", "count": 5,
                       "provider_id": "google", "loan_id": LOAN, "allowed_by": "ana"}}
    assert pages.PageAllowed(**proof.read_page_answer(question, answer)) == World().page
    for status in (403, 409):
        assert proof.read_page_answer(question, {"ok": False, "status": status}) is None
    without = {name: value for name, value in answer["page"].items() if name != "allowed_by"}
    for bad in (None, {}, {"ok": False, "status": 500}, {**answer, "request": signed()["request"]}, {**answer, "page": without},
                {**answer, "page": {**answer["page"], "count": True}}, {**answer, "page": {**answer["page"], "allowed_by": ""}},
                {**answer, "control": {}}):
        with pytest.raises(proof.AccountLenderAnswerInvalid):
            proof.read_page_answer(question, bad)
    with pytest.raises(ValueError, match="page_question_invalid"):
        signed(artifact="")


def test_openings_are_counted_together_for_a_person_a_page_and_a_project():
    dsn = os.environ.get("CONNECTION_HUB_TEST_POSTGRES_DSN")
    if not dsn:
        pytest.skip("CONNECTION_HUB_TEST_POSTGRES_DSN is not set")
    asyncpg = pytest.importorskip("asyncpg")

    async def body():
        pool = await asyncpg.create_pool(dsn, min_size=1, max_size=8)
        trace = use.PostgresProjectAccountTrace(pool=pool, tenant="t" + uuid.uuid4().hex[:10], project="p")
        loan = World().loan

        def opens(person="ben", artifact=PAGE, refused="", minute=5, hour=20, project=300, project_ref=LIBRARY):
            return trace.write_opening(loan={**loan, "project_ref": project_ref}, person=person, artifact=artifact, right=READ,
                                       refused=refused, most={"minute": minute, "hour": hour, "project": project})
        try:
            await trace.ensure_schema()
            together = await asyncio.gather(*(opens(refused="x" if n % 2 else "") for n in range(12)))
            assert together.count(True) == 5   # also when all come at the same moment, and a refused one counts too
            assert await opens("cleo") and await opens(artifact="page:roof")
            async with pool.acquire() as connection:
                await connection.execute(f"UPDATE {trace._table} SET at = at - INTERVAL '5 minutes'")
            assert await opens() and not await opens(hour=6)
            assert not await opens("dora", project=8) and await opens("dora", project=8, project_ref="choir")
            # An agent's calls are counted elsewhere and take nothing from a page.
            await trace.write(loan=loan, access_id="card", client_id="ben", right=READ, operation=f"page:{PAGE}")
            assert await opens("dora", project=9)
            rows = await trace.read(project_ref=LIBRARY, loan_id=LOAN)
            assert {row["client_id"] for row in rows} == {"ben", "cleo", "dora"}
        finally:
            async with pool.acquire() as connection:
                await connection.execute(f"DROP SCHEMA IF EXISTS {trace._schema} CASCADE")
            await pool.close()
    asyncio.run(body())


def test_the_example_the_application_has_too(monkeypatch):
    names = iter(("request-id-0123456789", "nonce-0123456789abcdef"))
    monkeypatch.setattr(proof.secrets, "token_urlsafe", lambda _size: next(names))
    body = signed(project_ref="work:project:library", now=1800000000)
    assert body["service_proof"]["signature"] == "Hf8klNXBkow33rTT_cl7rl8HXXSXnPyfUCcqSETEvIM"


@pytest.mark.parametrize(("held", "opened"), [(("docs:list",), "docs:list"), (("docs:open", "docs:list"), "docs:list"),
                                              (("docs:read",), "docs:read")])
def test_the_names_need_a_right_of_their_own_or_the_wide_one(world, held, opened):
    world.account = replace(world.account, claims=held)
    assert asyncio.run(world.opens())["ok"]
    assert world.claims == [opened]


def test_an_account_that_only_opens_documents_by_their_link_shows_no_names(world):
    world.account = replace(world.account, claims=("docs:open",))
    world.refuses("lender_must_allow_at_the_provider")
    assert world.claims == []
