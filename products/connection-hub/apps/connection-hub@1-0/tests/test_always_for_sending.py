# SPDX-License-Identifier: MIT
# Copyright (c) 2026 Elena Viter

"""A mailbox's owner may let its agents send without a question, where the project has ticked it: only to listed addresses, only
for the tick of now, and a few in an hour. Then nobody is asked, whatever the agent has read."""

import asyncio
import os
import uuid
from dataclasses import replace
from pathlib import Path
from types import SimpleNamespace

import pytest

from hub_services import hub_service
from test_files_in_a_mail import PLAN, Mail, one_account
from test_project_servers import LIBRARY, go

each, use, loans = hub_service("each_time"), hub_service("project_server_use"), hub_service("project_account_loan")
loans_platform, servers = hub_service("platform_loans"), hub_service("project_servers")
REFUSED = hub_service("project_account_use").ProjectAccountRefused
ANA = "ana@example.com"


class Ticked(Mail):
    def __init__(self, folder):
        super().__init__(folder)
        self.ticks, self.unasked, self.traced, self.read = {"fly": "t1"}, [], [], frozenset()
        self.an_hour = {}

    async def one_unasked(self, subject, account_id, *, project, agent, most):
        if self.unasked is None:
            raise ConnectionError("redis.example")
        self.unasked.append((subject, account_id, project, agent))
        return 0 if self.unasked.count(self.unasked[-1]) <= most else 900

    def platform(self):
        made = super().platform()
        made._count_unasked = self.one_unasked
        return made

    @property
    def people(self):
        found, before = super().people, super().people._may_allow

        async def may_allow(*args, **more):
            return {**(await before(*args, **more) or {}), "without_asking": self.ticks}
        found._may_allow = may_allow
        return found

    def door(self):
        made, before, write = super().door(), None, None
        before, write = made._lender_still_may, made._trace.write

        async def still_may(*args, **more):
            return replace(await before(*args, **more), without_asking=self.ticks, an_hour=self.an_hour)

        async def had(*_args, **_more):
            return self.read

        async def written(**row):
            self.traced.append((row["right"], row["operation"], row["refused"]))
            return await write(**row)
        made._lender_still_may, made._had_letters = still_may, had
        made._trace = type("Trace", (), {"write": staticmethod(written), "__getattr__": lambda _s, name: getattr(self, name)})()
        return made

    async def lend(self, always=("fly",), own_agents=True, listed=(ANA,)):
        self.person = "ana"
        self.modes.update({one_account.SERVICE: "own"} if own_agents else {})
        chosen = {one.name: one.descriptor_digest for one in self.entry.tools if one.name in ("look", "fly")}
        await self.people.open(owner="ana", session="s", project_ref=LIBRARY, connector_id=self.entry.connector_id,
                               tools=chosen, own_agents=own_agents, always=list(always),
                               may_write_to={"everyone": False, "recipients": list(listed)})
        [loan_id] = (await self.yes())["loans"]
        loan = self.records.rows[loan_id]
        await self.allow(loan, recipients=[ANA])
        return loan

    async def asks(self, **arguments):
        before = len(self.sent)
        said = await self.try_it(**(arguments or {"text": ANA}))
        asked = (said.structured_content or {}).get("reason") == "project_waits_for_owner"
        assert asked == (len(self.sent) == before), said
        return asked


@pytest.fixture
def world(tmp_path, monkeypatch):
    monkeypatch.setattr(each, "A_SHARED_ACCOUNT_SENDS", True)
    monkeypatch.setattr(each, "A_TICK_COUNTS", True)
    return Ticked(tmp_path)


async def refused_for_the_hour(world):
    """Over the number nobody is asked and nothing goes; the agent hears when it goes on."""
    before = len(world.sent)
    said = (await world.try_it(text=ANA)).structured_content
    assert (said["reason"], said["retry_after_seconds"]) == ("project_mail_limit_reached", 900)
    assert len(world.sent) == before and world.waiting.rows == {}


def test_as_long_as_no_tick_counts_every_mail_asks_and_nobody_can_pick_it(world, monkeypatch):
    async def body():
        await world.lend()   # picked while it could be
        monkeypatch.setattr(each, "A_TICK_COUNTS", False)
        assert await world.asks()
        assert "always_with_tick" not in each.for_page(loans_platform.PlatformConnector(owner_subject="ana", entry=world.entry), "fly")
        with pytest.raises(REFUSED):
            await world.lend()
        assert world.sent == []
    go(body())


def test_once_mails_go_unasked_a_list_is_saved_only_by_a_window_that_says_what_it_began_with(world):
    async def body():
        loan = await world.lend()
        save = lambda recipients, **more: world.people.write_to(
            owner="ana", project_ref=LIBRARY, loan_id=loan["loan_id"], everyone=False, recipients=recipients, **more)
        for older in ({}, {"was": None}):
            with pytest.raises(REFUSED, match="^project_server_page_too_old$"):
                await save([ANA, "yann@b.example"], **older)
        now = (await world.people._shown(loan, "ana"))["may_write_to"]
        assert (await save([ANA, "yann@b.example"], was=now))["ok"]
        with pytest.raises(REFUSED, match="^project_server_list_changed$"):
            await save([ANA], was=now)
        assert not await world.asks(text="yann@b.example")
        loan = await world.lend(always=())   # each mail asks: an older page is still heard
        assert (await save([ANA]))["ok"]
    go(body())


def test_with_the_tick_and_the_pick_a_mail_to_a_listed_address_goes_and_its_owner_sees_which(world):
    async def body():
        loan = await world.lend()
        assert not await world.asks() and world.waiting.rows == {} and world.traced[-1] == (use.UNASKED, "fly", "")
        shown = await world.people._shown(loan, "ana")
        assert shown["always"] == ["fly"] and shown["always_ticks"] == {"fly": "t1"}
        assert world.hour.count and len(world.unasked) == 1, "it counts among the thirty too"
    go(body())


def test_without_the_tick_it_can_not_be_picked_and_an_agents_call_changes_nothing(world):
    async def body():
        world.ticks = {}
        with pytest.raises(REFUSED, match="project_server_always_asks"):
            await world.lend()
        world.ticks = {"look": "t1"}   # another tool's tick opens nothing here
        with pytest.raises(REFUSED, match="project_server_always_asks"):
            await world.lend()
    go(body())


@pytest.mark.parametrize("later", [{}, {"fly": "t2"}])
def test_a_tick_taken_back_asks_at_once_and_a_new_one_brings_no_earlier_pick_back(world, later):
    async def body():
        await world.lend()
        assert not await world.asks()
        world.ticks = later
        assert await world.asks()
    go(body())


def test_a_yes_from_before_never_becomes_always(world):
    async def body():
        loan = await world.lend(always=())
        assert await world.asks()
        world.waiting.rows.clear()
        world.records.rows[loan["loan_id"]]["ways"] = None   # from before there was a pick
        assert await world.asks()
    go(body())


@pytest.mark.parametrize("read", [{each.LETTER}, {each.TEXT}, {each.LETTER, each.TEXT}])
def test_what_the_agent_has_read_brings_no_question_back_and_loosens_nothing(world, read):
    async def body():
        loan = await world.lend()
        world.read = frozenset(read)
        assert not await world.asks()
        said = await world.try_it(text="x@evil.example")
        assert said.structured_content["reason"] == "project_mail_recipient_not_allowed" and len(world.sent) == 1
        for _ in range(9):
            assert not await world.asks()
        await refused_for_the_hour(world)
        world.unasked.clear()
        world.ticks = {}
        assert await world.asks(), "the tick was taken away, and the same agent asks at once"
        world.waiting.rows.clear()
        world.ticks = {"fly": "t2"}
        assert await world.asks(), "a new tick brings no earlier pick back"
        world.waiting.rows.clear()
        await world.lend(always=())
        assert await world.asks(), "nobody picked it"
        assert loan
    go(body())


def test_a_file_inside_the_call_is_neither_sent_nor_asked_about(world):
    async def body():
        loan = await world.lend()
        said = await world.try_it(text=ANA, already=PLAN)
        assert said.structured_content["reason"] == "project_server_argument_not_given"
        assert world.sent == [] == world.unasked == world.scanned and world.waiting.rows == {}
        world.ticks = {}
        assert await world.asks(text=ANA, already=PLAN), "without the tick the file is seen first"
        world.waiting.rows.clear()
        world.ticks = {"fly": "t1"}
        for everyone in (True, False):   # no address listed: every message asks
            await world.allow(loan, everyone=everyone)
            assert await world.asks()
        assert world.unasked == []
    go(body())


def test_the_eleventh_of_an_hour_is_refused_and_so_is_one_nobody_can_count(world):
    async def body():
        await world.lend()
        assert [await world.asks() for _ in range(10)] == [False] * 10
        await refused_for_the_hour(world)
        world.unasked = None
        said = (await world.try_it(text=ANA)).structured_content
        assert said["reason"] == "project_mail_limit_unavailable" and len(world.sent) == 10
    go(body())


def test_the_projects_own_number_holds_from_the_next_call_on_and_a_zero_is_the_one_of_the_start(world):
    async def body():
        await world.lend()
        world.an_hour = {"agent": 2, "account": 30}
        assert [await world.asks() for _ in range(2)] == [False] * 2
        await refused_for_the_hour(world)
        world.an_hour = {"agent": 0, "account": 0}   # from before: no "without a limit", it is the number of the start
        assert [await world.asks() for _ in range(7)] == [False] * 7   # three were counted already
        await refused_for_the_hour(world)
    go(body())


@pytest.mark.parametrize("said", [None, [], {}, {"agent": True, "account": "30"}, {"agent": -1, "account": 1001}, {"agent": 0, "account": 0}, {"agent": 10.0}])
def test_a_number_nobody_can_read_is_the_one_of_the_start(said):
    assert hub_service("an_hour").an_hour(said) == {"agent": 10, "account": 30}


@pytest.mark.parametrize("nobody", [{"everyone": False, "recipients": []}, {"everyone": True, "recipients": []}])
def test_a_list_that_names_nobody_ends_the_pick_itself(world, nobody):
    async def body():
        loan = await world.lend()
        listed, save = {"everyone": False, "recipients": [ANA]}, lambda **more: world.people.write_to(
            owner="ana", project_ref=LIBRARY, loan_id=loan["loan_id"], **more)
        with pytest.raises(REFUSED, match="^project_server_list_changed$"):
            await save(**nobody, was={"everyone": False, "recipients": ["yann@b.example"]})
        assert world.records.rows[loan["loan_id"]]["ways"]["fly"]["always"], "a window that knew another list ends nothing"
        shown = (await save(**nobody, was=listed))["loan"]
        assert "fly" not in shown["always"] and "fly" not in shown["always_ticks"]
        assert await world.asks()
        world.waiting.rows.clear()
        assert "fly" not in (await save(**listed, was=nobody))["loan"]["always"], "an address added later brings it not back"
        assert await world.asks()
    go(body())


@pytest.mark.parametrize("read", [set(), {each.LETTER}])
@pytest.mark.parametrize("to", [ANA, "x@evil.example"])
@pytest.mark.parametrize("nobody", [{"recipients": []}, {"everyone": True}])
def test_a_pick_that_still_stands_beside_a_list_that_names_nobody_asks(world, nobody, to, read):
    async def body():
        loan = await world.lend()
        picked = world.records.rows[loan["loan_id"]]["ways"]
        await world.allow(loan, **nobody)
        world.records.rows[loan["loan_id"]]["ways"] = picked   # as when both were saved at the same moment
        assert picked["fly"]["always"] and picked["fly"]["tick"]
        world.read = frozenset(read)
        assert await world.asks(text=to) and world.sent == [] == world.unasked
        [row] = world.waiting.rows.values()
        assert row["has_read"] is bool(read)
    go(body())


@pytest.mark.parametrize("read", [set(), {each.LETTER}])
def test_a_list_nobody_can_read_sends_nothing(world, read, monkeypatch):
    async def body():
        await world.lend()
        world.read = frozenset(read)

        async def away(*_):
            raise ConnectionError("db.example")
        monkeypatch.setattr(type(world.platform().recipients), "read", away)
        said = (await world.try_it(text=ANA)).structured_content
        assert said["reason"] in ("project_mail_recipients_unavailable", "project_waits_for_owner") and world.sent == [] == world.unasked
    go(body())


def test_a_pick_from_before_nobody_was_asked_is_no_pick(world):
    async def body():
        loan = await world.lend()
        way = world.records.rows[loan["loan_id"]]["ways"]["fly"]
        assert way["tick"] == "2:t1" and each.ticks_of(world.records.rows[loan["loan_id"]])["fly"] == "t1"
        way["tick"] = "t1"   # as an earlier version wrote it
        assert await world.asks() and each.ticks_of(world.records.rows[loan["loan_id"]]) == {}
        shown = await world.people._shown(world.records.rows[loan["loan_id"]], "ana")
        assert "fly" not in shown["always"]
    go(body())


def test_the_pick_holds_for_its_version_of_the_tool_and_for_a_post_too(monkeypatch):
    monkeypatch.setattr(each, "A_TICK_COUNTS", True)
    from test_each_time import D2, OURS, ours, record
    mailer = ours(sends=("mail",), publishes=("post",))
    mailer = replace(mailer, entry=replace(mailer.entry, needs={**mailer.entry.needs, "mail": replace(mailer.entry.needs["mail"], recipients=("to",))}))
    ticks = {"mail": "t1", "post": "t1"}
    kept = {**record(mailer, ("mail", "post"), []), "ways": each.ways_of(mailer, record(mailer, ("mail", "post"), [])["tools"], ["mail", "post"], ticks),
            "without_asking": ticks}
    assert not each.must_ask(kept, mailer, "mail") and not each.must_ask(kept, mailer, "post")
    assert each.must_ask({**kept, "tools_allowed": {**kept["tools_allowed"], "mail": D2}}, mailer, "mail")
    assert each.must_ask({**kept, "without_asking": {}}, mailer, "mail") and each.must_ask({**kept, "without_asking": {}}, mailer, "post")
    assert not each.may_be_always(OURS, "mail", ticks), "it names nobody it writes to"
    assert each.for_page(mailer, "mail")["always_with_tick"] is True is each.for_page(mailer, "post")["always_with_tick"]


def test_not_from_an_account_everybodys_agents_use(world, monkeypatch):
    async def body():
        await world.lend(own_agents=False)
        monkeypatch.setattr(each, "A_SHARED_ACCOUNT_SENDS", False)
        said = await world.try_it(text=ANA)
        assert said is None or said.is_error and world.sent == []
    go(body())


@pytest.mark.parametrize("listed", [None, {"everyone": True, "recipients": [ANA]}, {"everyone": False, "recipients": []}, "ana"])
def test_without_an_address_on_the_list_it_can_not_be_picked(world, listed):
    async def body():
        chosen = {one.name: one.descriptor_digest for one in world.entry.tools if one.name == "fly"}
        world.person, world.modes[one_account.SERVICE] = "ana", "own"
        ask = lambda **more: world.people.open(owner="ana", session="s", project_ref=LIBRARY, connector_id=world.entry.connector_id,
                                               tools=chosen, own_agents=True, always=["fly"], **more)
        with pytest.raises(REFUSED, match="project_server_always_needs_addresses"):
            await ask(may_write_to=listed)
        await world.lend(always=())
        assert (await ask())["ok"], "the record's own list has one"
    go(body())


def _asking(world, always=("fly",), listed=(ANA,)):
    chosen = {one.name: one.descriptor_digest for one in world.entry.tools if one.name in ("look", "fly")}
    return world.people.open(owner="ana", session="s", project_ref=LIBRARY, connector_id=world.entry.connector_id, tools=chosen,
                             own_agents=True, always=list(always), may_write_to={"everyone": False, "recipients": list(listed)})


async def _listed_now(world, loan, now):
    """The record's own list as somebody left it in another window. None: it can't be read."""
    if now is None:
        world.kept.away = True
    else:
        await world.allow(loan, **now)


@pytest.mark.parametrize("now", [
    {"recipients": [ANA, "ben@example.com"]}, {"recipients": ["@example.com"]}, {"recipients": [ANA], "everyone": True}, None])
def test_a_list_that_allows_more_than_the_page_shows_opens_no_question(world, now):
    async def body():
        loan = await world.lend(always=())
        await _listed_now(world, loan, now)
        before = dict(world.records.rows[loan["loan_id"]])
        with pytest.raises(REFUSED, match="^project_server_list_changed$"):
            await _asking(world)
        assert world.records.rows[loan["loan_id"]] == before
        assert (await _asking(world, always=()))["ok"], "what asks each time needs no list"
    go(body())


@pytest.mark.parametrize("now", [
    {"recipients": [ANA, "ben@example.com"]}, {"recipients": []}, {"recipients": [ANA], "everyone": True}, None])
def test_a_list_changed_between_the_question_and_the_yes_changes_nothing(world, now):
    async def body():
        loan = await world.lend(always=())
        await _asking(world)
        await _listed_now(world, loan, now)
        before = dict(world.records.rows[loan["loan_id"]])
        with pytest.raises(REFUSED, match="^project_server_list_changed$"):
            await world.yes()
        assert world.records.rows[loan["loan_id"]] == before and len(world.records.rows) == 1
    go(body())


def test_the_same_list_in_other_letters_and_a_wider_one_on_the_page_are_a_yes(world):
    async def body():
        loan = await world.lend(always=())
        await _asking(world, listed=(ANA.upper(), "ben@example.com"))
        await world.allow(loan, recipients=[ANA.upper()])
        await world.yes()
        assert not await world.asks()
    go(body())


def test_a_question_from_before_the_hub_kept_the_list_is_no_yes_to_always(world, monkeypatch):
    async def body():
        await world.lend(always=())
        monkeypatch.setattr(servers, "_LISTED", "somethingelse:")
        await _asking(world)
        monkeypatch.setattr(servers, "_LISTED", "listed:")
        with pytest.raises(REFUSED, match="^project_server_list_changed$"):
            await world.yes()
    go(body())


def test_the_boards_answer_names_each_tick_or_counts_as_none():
    proof = hub_service("account_lender_proof")
    from test_account_lender_proof import question
    body = question(service="https://mail.example/mcp")
    said = lambda ticks, **more: proof.read_account_lender_answer(body, {
        "ok": True, "admin": True, "term": "m1.4", "chosen": True, "request": body["request"], "without_asking": ticks, **more})["without_asking"]
    assert said({"send": "t1"}) == {"send": "t1"}
    for bad in (None, ["send"], "send", {"send": True}, {"send": ""}, {"send": "x" * 65}, {"": "t"}, {str(n): "t" for n in range(256)}):
        assert said(bad) == {}
    assert said({"send": "t1"}, admin=False) == {}
