# SPDX-License-Identifier: MIT
# Copyright (c) 2026 Elena Viter

"""A question about a mail shows its owner which one it is. The agent, and whoever else hears of the question, learns nothing of it."""

import asyncio
import json
from dataclasses import replace

import pytest

import test_platform_loans as one_account
from connection_hub.remote_mcp.models import RemoteMCPTool
from hub_services import hub_service
from test_project_mail_recipients import Kept, Post
from test_project_servers import WaitingRows, go
from test_platform_servers import account, by_itself, listed, need, says

each, platform = hub_service("each_time"), hub_service("platform_loans")
which, use = hub_service("mail_question"), hub_service("project_server_use")
other = hub_service("other_mailbox")
TOOL, WORDS = "forward", {"message_id": "imap:SU5CT1g:8"}
SCHEMA = {"type": "object", "required": ["message_id", "account_id"],
          "properties": {name: {"type": "string"} for name in ("message_id", "account_id")}}
HEAD = {"from_address": "rosa@books.example", "from_name": "Rosa", "subject": "Damp books", "date": "Sun, 27 Dec 2026", "account_id": "acc-1"}
SHOWN = {"from": "rosa@books.example (Rosa)", "subject": "Damp books", "date": "Sun, 27 Dec 2026"}


class Rows(WaitingRows):
    seconds = 0.0

    async def ask(self, call, *, candidate):
        row, new = await super().ask(call, candidate=candidate)
        if new:
            row["kept"] = which.ASKING if call.get("mail") else ""
        return row, new

    async def keep_mail(self, name, said):
        self.rows[name]["kept"] = said

    async def mails(self, owner):
        return {name: which.for_owner(row["kept"], seconds=self.seconds) for name, row in self.rows.items() if row["lender_subject"] == owner}


class Desk(Post):
    def __init__(self, folder):
        super().__init__(folder)
        self.waiting, self.reads, self.hold = Rows(), Kept(), None
        read = platform.ToolNeeds(("kites:read",), ("sky:read",))
        self.entry = replace(
            self.entry, letters=(TOOL,), mail=(TOOL,), readers=(TOOL,), which=read, needs={TOOL: read, "look": read},
            tools=(RemoteMCPTool.build(connector_id=platform.TOOLS_OF, name=TOOL, description="Get it ready", input_schema=SCHEMA),
                   one_account.tool("look")))
        self.modes[one_account.SERVICE], self.person, self.ceiling = "own", "ana", {TOOL, "look"}
        self.head = {"ok": True, "error": None, "ret": HEAD}

    def platform(self):
        found = super().platform()
        found._count_mail_heads = self.reads.one_more
        return found

    async def send(self, url, access, name, arguments):
        self.sent.append((url, access, name, arguments))
        if name != which.WHICH:
            return self.reply
        if self.hold is not None:
            await self.hold.wait()
        if isinstance(self.head, Exception):
            raise self.head
        return self.head

    async def lend(self):
        """Ana picks "Once" for both."""
        loan = await self.lend_kite((TOOL, "look"), own_agents=True)
        loan["ways"] = each.ways_of(platform.PlatformConnector(owner_subject="ana", entry=self.entry), loan["tools_allowed"], [])

    async def a_question(self, **words):
        said = await self.try_it(TOOL, **{**WORDS, **words})
        assert said.is_error and said.structured_content["reason"] == "project_waits_for_owner", said
        return said.structured_content

    async def settled(self):
        while use._NEWS:
            await asyncio.gather(*list(use._NEWS))

    async def page(self, name, arguments=WORDS):
        return await self.for_owner().look(owner="ana", name=name, arguments=arguments)

    def lookups(self):
        return [arguments for _url, _access, name, arguments in self.sent if name == which.WHICH]


@pytest.fixture
def world(tmp_path):
    return Desk(tmp_path)


def test_its_owner_sees_which_mail_it_is_and_nobody_else(world):
    async def body():
        await world.lend()
        assert set((await world.listed())[1]) == {TOOL, "look"}, "the tool that says which mail it is stands in no list"
        said = await world.a_question()
        await world.settled()
        name = said["waiting"]["id"]
        assert world.lookups() == [{**WORDS, "account_id": "acc-1"}] and world.reads.count == [("ana", "acc-1")]
        assert (await world.page(name))["mail"] == SHOWN
        told = json.dumps([said, world.news], default=str)
        assert not any(word in told for word in ("rosa", "Rosa", "Damp")), told
        await world.a_question()
        await world.settled()
        assert len(world.lookups()) == 1, "the same question reads the mailbox once"
    go(body())


def test_the_agent_and_the_question_do_not_wait_for_the_mailbox(world):
    async def body():
        world.hold = asyncio.Event()
        await world.lend()
        name = (await asyncio.wait_for(world.a_question(), 2))["waiting"]["id"]
        assert (await world.page(name))["mail"] == {"pending": True}
        world.waiting.seconds = 2 * which.SECONDS   # this app was started anew meanwhile: nobody reads any more
        assert (await world.page(name))["mail"] == {"unread": True}
        world.hold.set()
        await world.settled()
        assert (await world.page(name))["mail"] == SHOWN
    go(body())


def test_a_slow_mailbox_is_left_after_its_time(world, monkeypatch):
    async def body():
        monkeypatch.setattr(which, "SECONDS", 0.05)
        world.hold = asyncio.Event()
        await world.lend()
        name = (await world.a_question())["waiting"]["id"]
        await asyncio.wait_for(world.settled(), 2)
        assert (await world.page(name))["mail"] == {"unread": True}
    go(body())


@pytest.mark.parametrize("head", [
    ConnectionError("mail.example"), None, "no answer", {"ok": False, "error": {"code": "mail_head_not_read"}, "ret": None},
    {"ok": True, "ret": {**HEAD, "from_address": ""}}, {"ok": True, "ret": {**HEAD, "account_id": "acc-2"}},
    {"ok": True, "ret": {**HEAD, "from_address": "a" * 250 + "@books.example"}}])
def test_a_mail_that_can_not_be_read_is_said_and_the_question_stands(world, head):
    async def body():
        world.head = head
        await world.lend()
        name = (await world.a_question())["waiting"]["id"]
        await world.settled()
        seen = await world.page(name)
        assert seen["same"] and seen["mark"] and seen["mail"] == {"unread": True}
        done = await world.for_owner().answer(owner="ana", name=name, answer="approve", mark=seen["mark"], arguments=WORDS)
        assert done["state"] == "approved" and not (await world.try_it(TOOL, waiting_id=name, **WORDS)).is_error
    go(body())


@pytest.mark.parametrize("wait", [600, None])
def test_made_up_ids_ask_the_mailbox_only_so_often_an_hour(world, wait):
    async def body():
        await world.lend()
        world.reads.wait = wait   # None: nothing counts, so nothing is read
        name = (await world.a_question(message_id="made-up"))["waiting"]["id"]
        await world.settled()
        assert world.lookups() == [] and (await world.page(name, {"message_id": "made-up"}))["mail"] == {"unread": True}
    go(body())


def test_a_call_that_means_no_mail_or_a_server_without_the_tool_changes_nothing(world):
    async def body():
        world.entry = replace(world.entry, which=None)
        await world.lend()
        name = (await world.a_question())["waiting"]["id"]
        await world.settled()
        assert world.lookups() == [] and "mail" not in await world.page(name)
        assert world.cards.made[-1:] == [] or which.WHICH not in str(world.cards.made[-1])
    go(body())


def test_the_loans_card_names_the_tool_beside_what_reads_mail_with_no_other_right(world):
    async def body():
        await world.lend()
        await world.a_question()
        await world.settled()
        asked = world.cards.made[-1][1]
        assert asked["resource_operations"] == {one_account.SERVER: sorted([TOOL, which.WHICH, "look"])}
        assert asked["account_scope"] == {"kites": {"acc-1": ["sky:read"]}}
    go(body())
    assert platform._on_card(["look"], world.entry) == ["look"]


def test_what_a_stranger_wrote_stays_one_short_line_with_the_address_first():
    said = {**HEAD, "from_name": "Anna <anna@firm.example>\u202e\r\nBcc: x", "subject": "A\u2066\x00\n<b>b</b>" + "c" * 400, "date": "\tnow\u200b "}
    found = json.loads(which.mail_from({"structuredContent": {"ret": said}}, account_id="acc-1"))
    assert found["from"] == "rosa@books.example (Anna <anna@firm.example> Bcc: x)" and found["date"] == "now"
    assert found["subject"].startswith("A <b>b</b>ccc") and len(found["subject"]) == which.LINE_MOST and found["subject"].endswith("…")
    long = json.loads(which.mail_from({"ret": {**HEAD, "from_name": "R" * 500}}, account_id="acc-1"))["from"]
    assert long.startswith("rosa@books.example (RRR") and len(long) == which.LINE_MOST


BOTH = [{"any_of": [need("shop", "mail:read"), need("sky", "sky:read")]}]
LETTERS = (says("find", "letters", ["mail:read"], BOTH, mailbox="search"), says("get", "letters", ["mail:read"], BOTH, mailbox="read"),
           says("ready", "letters", ["mail:read"], BOTH))


def _which(claims=("mail:read",), provider="shop", tools=LETTERS, **asks):
    said = {"group": "letters", "grants": ["mail:read"], "accounts": BOTH, "for_host": True, **asks}

    async def body():
        found, _ = listed([account("one", provider, claims)], by_itself(), (*tools, says(which.WHICH, **said)))
        [item] = [one for one in await found.offered("ana") if one["state"] == "active"]
        assert which.WHICH not in [tool["name"] for tool in item["tools"]], "nobody is offered it"
        return await found.one("ana", item["connector_id"])
    return asyncio.run(body())


@pytest.mark.parametrize("provider, claims", [("shop", ("mail:read",)), ("sky", ("sky:read",))])
def test_the_servers_own_word_makes_the_tool_known_for_each_mailbox(provider, claims):
    entry = _which(claims, provider)
    assert entry.which == platform.ToolNeeds(grants=("mail:read",), claims=claims)
    assert which.WHICH not in entry.needs and set(entry.mail) == {"find", "get", "ready"}
    assert platform._on_card(["ready"], entry) == sorted(["ready", which.WHICH])
    assert which.named_mail(entry, "ready", {"message_id": "7"}) == "7" and which.named_mail(entry, "find", {"query": "x"}) == ""


@pytest.mark.parametrize("asks", [{"grants": ["mail:admin"]}, {"accounts": [need("shop", "mail:read", "mail:send")]}, {"for_host": False},
                                  {"group": "paper"}])
def test_a_tool_that_wants_more_or_says_something_else_is_never_asked(asks):
    try:
        entry = _which(**asks)
    except (AssertionError, ValueError):   # it stands in the list as any other tool, or in another kind
        return
    assert entry.which is None and platform._on_card(["ready"], entry) == ["ready"]


def test_a_mailbox_only_this_app_reads_is_asked_by_this_app(monkeypatch):
    entry = _which(("email:read",), other.PROVIDER)
    assert entry.which.our_reader == other.OUR_WHICH and platform._on_card(["ready", "get"], entry) == ["ready", "get"]
    asked = []

    async def read(_boxes, owner, account_id, what, arguments):
        asked.append((owner, account_id, what, dict(arguments)))
        return {name: value for name, value in HEAD.items() if name != "account_id"}
    monkeypatch.setattr(platform, "read_other_mailbox", read)
    loans = platform.PlatformLoans(one=None, list_tools=None, allowed=None, asks_each_time=None, cards=None, send=None, count_mail_heads=Kept().one_more)
    found = asyncio.run(loans.which_mail({"lender_subject": "ana"}, platform.PlatformConnector(owner_subject="ana", entry=entry), "948.32"))
    assert json.loads(found) == SHOWN and asked == [("ana", "one", "which", {"message_id": "948.32"})]
