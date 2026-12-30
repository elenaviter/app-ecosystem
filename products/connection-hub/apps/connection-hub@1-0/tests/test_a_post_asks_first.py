# SPDX-License-Identifier: MIT
# Copyright (c) 2026 Elena Viter

"""A post in a channel asks its account's owner each time. The service says which channel it is before the question, and the yes fits
only this channel, this text and this agent."""

import asyncio
from dataclasses import replace
from types import SimpleNamespace

import pytest

import test_files_by_upload as files_too
import test_platform_loans as one_account
from connection_hub.remote_mcp.models import RemoteMCPTool
from hub_services import hub_service
from test_project_mail_recipients import Kept, Post
from test_project_servers import go
from test_platform_servers import account, by_itself, listed, need, says

each, platform, post = hub_service("each_time"), hub_service("platform_loans"), hub_service("post_question")
waiting = hub_service("waiting_calls")
Refused = hub_service("project_account_use").ProjectAccountRefused
door = hub_service("project_server_use")
TOOL, WORDS = "notice_write", {"channel": "#reading-room", "text": "Open on Sunday"}
SCHEMA = {"type": "object", "required": ["channel", "text", "account_id"],
          "properties": {name: {"type": "string"} for name in ("channel", "text", "account_id", "channel_id", "sent_by")}}
ROOM = {"id": "C0ROOM", "name": "reading-room", "workspace": "The library", "private": False, "account_id": "acc-1"}
CLAIMS = ("sky:read", "sky:write")


def no(code):
    return {"ok": False, "error": {"code": code, "message": "No."}, "ret": None}


class Wall(Post):
    """The account of ana for her own agents, at a service with a post and with the question for its channel."""

    def __init__(self, folder):
        super().__init__(folder)
        self.entry = replace(
            self.entry, letters=(), tools=(RemoteMCPTool.build(connector_id=platform.TOOLS_OF, name=TOOL, description="Post it", input_schema=SCHEMA),
                                           one_account.tool("look", more=("post",))),
            needs={TOOL: platform.ToolNeeds(("kites:write",), CLAIMS, not_given=("channel_id", "sent_by"), publishes=True),
                   "look": platform.ToolNeeds(("kites:read",), ("sky:read",))},
            channel=platform.ToolNeeds(("kites:write",), ("sky:read",)), channel_tool="notice_board")
        self.modes[one_account.SERVICE], self.person, self.ceiling = "own", "ana", {TOOL, "look"}
        self.room = {"ok": True, "error": None, "ret": ROOM}
        self.answer = {"ok": True, "error": None, "ret": {"channel": "C0ROOM", "timestamp": "1.2"}}

        self.wrong = Kept()

    def platform(self):
        found = super().platform()
        found._count_wrong_channels = self.wrong.one_more
        return found

    async def send(self, url, access, name, arguments):
        self.sent.append((url, access, name, arguments))
        found = self.room if name == "notice_board" else self.answer
        if isinstance(found, Exception):
            raise found
        return found

    async def lend(self):
        return await self.lend_kite((TOOL, "look"), own_agents=True)

    def posts(self):
        return [arguments for _url, _access, name, arguments in self.sent if name == TOOL]

    async def reason(self, **changed):
        said = await self.try_it(TOOL, **{**WORDS, **changed})
        assert said.is_error
        return said.structured_content["reason"]


@pytest.fixture
def world(tmp_path):
    return Wall(tmp_path)


@pytest.mark.parametrize("has_read", [False, True])
def test_its_owner_is_asked_with_the_channel_and_the_post_goes_there_under_the_agents_name(world, has_read):
    async def body():
        await world.lend()
        if has_read:
            async def read(**_):
                return frozenset({"text"})
            world.had_letters = read
        shown = (await world.listed())[1]
        assert set(shown) == {TOOL, "look"}, "the question for the channel is in no list"
        assert set(shown[TOOL].input_schema["properties"]) == {"channel", "text"}
        assert await world.reason() == "project_waits_for_owner" and world.posts() == []
        [row] = world.waiting.rows.values()
        assert world.sent[-1][2:] == ("notice_board", {"channel": "#reading-room", "account_id": "acc-1"}) and row["has_read"] is has_read
        seen = await world.for_owner().look(owner="ana", name=row["id"], arguments=WORDS)
        assert seen["same"] is True and seen["has_read"] is has_read and seen["post"] == {
            "workspace": "The library", "channel": "#reading-room", "private": False, "agent": "kite@tower", "person": "ana"}
        assert seen["outside"] == [] and seen["post_asks_each_time"] is True
        await world.for_owner().answer(owner="ana", name=row["id"], answer="approve", mark=seen["mark"], arguments=WORDS)
        done = await world.try_it(TOOL, waiting_id=row["id"], **WORDS)
        assert not done.is_error and world.posts() == [{**WORDS, "account_id": "acc-1", "channel_id": "C0ROOM", "sent_by": "kite"}], "its owner saw the whole name"
        assert row["state"] == "sent"
        assert (await world.try_it(TOOL, waiting_id=row["id"], **WORDS)).is_error and len(world.posts()) == 1, "one yes, one post"
    go(body())


def test_the_loans_card_names_the_question_for_the_channel_only_beside_the_post_and_with_no_other_right(world):
    async def body():
        await world.lend()
        await world.reason()
        asked = world.cards.made[-1][1]
        assert asked["resource_operations"] == {one_account.SERVER: sorted([TOOL, "notice_board", "look"])}
        assert asked["account_scope"] == {"kites": {"acc-1": sorted(CLAIMS)}}
        made = len(world.cards.made)
        await world.reason(text="Another one")
        assert len(world.cards.made) == made, "the Card is used again"
    go(body())
    alone = platform._on_card(["look"], world.entry)
    assert alone == ["look"]


@pytest.mark.parametrize("seen", [True, False])
def test_a_yes_to_the_post_holds_for_the_question_for_its_channel_too(world, seen):
    """Its owner never sees that tool, so it counts with the post: else the server would refuse it after it changed."""
    async def body():
        loan = await world.lend()
        saw = {TOOL: "1" * 64, "look": "2" * 64}
        world.entry = replace(world.entry, said={**saw, "notice_board": "3" * 64} if seen else {**saw, TOOL: "4" * 64})
        await world.platform().cards.make({**loan, "access_allowed": saw}, world.entry)
        told = world.cards.made[-1][1]["_accepted_operations"]
        assert told == {one_account.SERVER: sorted([TOOL, "notice_board", "look"]) if seen else ["look"]}
    go(body())


@pytest.mark.parametrize("passed", [{"channel_id": "C0OTHER"}, {"sent_by": "somebody@else"}])
def test_an_agent_that_fills_in_what_only_this_app_may_is_refused_before_anybody_is_asked(world, passed):
    async def body():
        await world.lend()
        assert await world.reason(**passed) == "project_server_argument_not_given"
        assert world.sent == [] and world.waiting.rows == {}
    go(body())


@pytest.mark.parametrize("room, reason", [
    (no("channel_not_found"), post.NOT_THIS_CHANNEL), (no("channel_shared_outside"), post.NOT_THIS_CHANNEL),
    (no("channel_not_read"), post.NOT_READ), (no("rate_limited"), post.NOT_READ), (ConnectionError("slack"), post.NOT_READ),
    ({"ok": True, "ret": None}, post.NOT_READ), ("no answer", post.NOT_READ), (None, post.NOT_READ),
    *[({"ok": True, "ret": {**ROOM, **wrong}}, post.NOT_READ) for wrong in (
        {"id": ""}, {"id": 7}, {"id": "c0<x>"}, {"name": "other-room"}, {"workspace": ""}, {"workspace": "The\u202elibrary"}, {"private": None},
        {"account_id": "acc-2"})]])
def test_without_a_clear_answer_which_channel_it_is_nobody_is_asked(world, room, reason):
    async def body():
        await world.lend()
        world.room = room
        assert await world.reason() == reason
        assert world.waiting.rows == {} and world.news == [] and world.posts() == []
    go(body())


def test_other_letters_are_answered_with_the_channels_own_name(world):
    async def body():
        await world.lend()
        said = await world.try_it(TOOL, **{**WORDS, "channel": "#Reading-Room"})
        found = said.structured_content
        assert said.is_error and (found["reason"], found["channel"]) == (post.OTHER_LETTERS, "#reading-room") and not found.get("retryable")
        assert world.waiting.rows == {} and world.posts() == [] and len(world.wrong.count) == 1
        assert await world.reason(channel=found["channel"]) == "project_waits_for_owner"
    go(body())


def test_names_that_lead_nowhere_are_counted_and_stop_no_post_that_has_its_yes(world):
    async def body():
        await world.lend()
        assert await world.reason() == "project_waits_for_owner" and world.wrong.count == [], "a right name takes no place"
        [row] = world.waiting.rows.values()
        seen = await world.for_owner().look(owner="ana", name=row["id"], arguments=WORDS)
        await world.for_owner().answer(owner="ana", name=row["id"], answer="approve", mark=seen["mark"], arguments=WORDS)
        right, world.room = world.room, no("channel_not_found")
        assert await world.reason(channel="#attic") == post.NOT_THIS_CHANNEL and world.wrong.count == [("ana", "acc-1")]
        world.wrong.wait, asked = 600, len(world.sent)
        said = (await world.try_it(TOOL, **{**WORDS, "channel": "#cellar"})).structured_content
        assert (said["reason"], said["retry_after_seconds"]) == (post.TOO_MANY, 600) and len(world.sent) == asked, "the service isn't asked"
        for number, name in (("w_" + "x" * 43, "#cellar"), (row["id"], "#cellar"), ("w_" + "x" * 43, WORDS["channel"])):
            said = await world.try_it(TOOL, waiting_id=number, **{**WORDS, "channel": name})
            assert said.structured_content["reason"] == post.TOO_MANY, "neither a made-up number nor a yes for another channel helps"
        assert len(world.sent) == asked and row["state"] == "approved"
        world.room = right
        assert not (await world.try_it(TOOL, waiting_id=row["id"], **WORDS)).is_error and len(world.posts()) == 1
        world.wrong.wait = None
        assert await world.reason() == post.NOT_READ and len(world.waiting.rows) == 1, "nothing counts: nobody is asked"
    go(body())


@pytest.mark.parametrize("channel", ["", "#", "C0ROOM", "@ana", " #reading-room x", 7, None, "#" + "a" * 81])
def test_only_the_name_that_was_asked_for_counts(world, channel):
    async def body():
        await world.lend()
        said = await world.try_it(TOOL, **{**WORDS, "channel": channel})
        assert said.is_error and world.waiting.rows == {} and world.posts() == []
    try:
        go(body())
    except one_account.DelegatedGatewayError:   # the gateway's own look at the arguments
        assert world.waiting.rows == {} and world.posts() == []


@pytest.mark.parametrize("change", [
    lambda w: w.room["ret"].update(id="C0OTHER"), lambda w: w.room["ret"].update(workspace="Another library"),
    lambda w: setattr(w, "agent", "crow@tower")])
def test_a_yes_fits_only_this_channel_and_this_agent(world, change):
    async def body():
        world.room = {"ok": True, "ret": dict(ROOM)}
        await world.lend()
        assert await world.reason() == "project_waits_for_owner"
        [name] = world.waiting.rows
        seen = await world.for_owner().look(owner="ana", name=name, arguments=WORDS)
        await world.for_owner().answer(owner="ana", name=name, answer="approve", mark=seen["mark"], arguments=WORDS)
        change(world)
        assert await world.reason(waiting_id=name) == "project_waiting_call_over" and world.posts() == []
    go(body())


@pytest.mark.parametrize("agent", ["", "k" * 81])
def test_an_agent_nobody_can_name_asks_nothing(world, agent):
    async def body():
        await world.lend()
        world.agent = agent
        assert await world.reason() == "project_post_agent_not_known" and world.sent == [] and world.waiting.rows == {}
    go(body())


def test_when_nobody_can_tell_whether_it_read_its_owner_hears_that_it_did(world):
    async def body():
        await world.lend()

        async def away(**_):
            raise ConnectionError("db.example")
        world.had_letters = away
        assert await world.reason() == "project_waits_for_owner" and [row["has_read"] for row in world.waiting.rows.values()] == [True]
    go(body())


def test_whatever_was_picked_a_post_asks(world, monkeypatch):
    monkeypatch.setattr(door, "must_ask", lambda *_, **__: False)

    async def body():
        await world.lend()
        assert await world.reason() == "project_waits_for_owner" and world.posts() == []
    go(body())


@pytest.mark.parametrize("everybody_sends", [False, True])
def test_a_shared_account_posts_nothing_whatever_else_it_sends(world, monkeypatch, everybody_sends):
    monkeypatch.setattr(each, "A_SHARED_ACCOUNT_SENDS", everybody_sends)

    async def body():
        world.modes[one_account.SERVICE] = "project"
        loan = await world.lend_kite((TOOL, "look"))
        for kept in ({}, {"keeps": True, "candidate": "w_" + "a" * 40}):
            with pytest.raises(Refused, match="project_server_tool_not_given"):
                await world.door().call(access_id="a", client_id="c", loan_id=loan["loan_id"], tool=TOOL, digest=loan["tools"][TOOL],
                                        arguments=WORDS, kept=door.Kept(arrived=WORDS, **kept))
        assert world.sent == [] and world.waiting.rows == {}
    go(body())


def test_every_other_post_asks_after_reading_too_and_its_owner_can_open_what_is_changed(world):
    async def body():
        needs = world.entry.needs
        world.entry = replace(world.entry, needs={**needs, "look": replace(
            needs["look"], publishes=True, opens=(("post", "https://service.example/posts/"),))})
        await world.lend()

        async def read(**_):
            return frozenset({"text"})
        world.had_letters = read
        said = await world.try_it("look", text="Open on Sunday")
        assert said.structured_content["reason"] == "project_waits_for_owner" and world.sent == []
        [row] = world.waiting.rows.values()
        assert row["has_read"] is True
        wanted = {"text": "Open on Sunday", "post": "https://service.example/posts/urn:li:share:7"}
        key = (await world.try_it("look", **wanted)).structured_content["waiting"]["id"]
        assert (await world.for_owner().look(owner="ana", name=key, arguments=wanted))["opens"] == {"post": wanted["post"]}
        key = (await world.try_it("look", text="Closed")).structured_content["waiting"]["id"]
        assert "opens" not in await world.for_owner().look(owner="ana", name=key, arguments={"text": "Closed"})

        async def opened(post):
            loan = next(iter(world.records.rows.values()))
            return await world.platform().opens_in(loan, "look", {"text": "Open", "post": post})
        assert await opened("https://service.example/posts/urn:li:share:7") == {"post": "https://service.example/posts/urn:li:share:7"}
        for other in ("https://service.example.evil/posts/7", "https://service.example/posts/", "https://service.example/posts/../7",
                      "https://service.example/posts/7?next=https://evil.example", "https://service.example/posts/a@b", "7", None, ["x"]):
            assert await opened(other) == {}, other
    go(body())


@pytest.mark.parametrize("answer, became", [
    ({"ok": False, "error": {"code": "timeout", "message": "It isn't known."}, "ret": {"outcome_unknown": True}}, "unknown"),
    ({"structuredContent": {"ok": False, "ret": {"outcome_unknown": True}}}, "unknown"),
    ({"ok": False, "error": {"code": "channel_changed"}, "ret": None}, "failed"),
    (TimeoutError(), "unknown"), ({"ok": True, "ret": {"outcome_unknown": False}}, "sent")])
def test_what_became_of_it_is_said_as_the_service_says_it(world, answer, became):
    async def body():
        await world.lend()
        await world.reason()
        [name] = world.waiting.rows
        seen = await world.for_owner().look(owner="ana", name=name, arguments=WORDS)
        await world.for_owner().answer(owner="ana", name=name, answer="approve", mark=seen["mark"], arguments=WORDS)
        world.answer = answer
        await world.try_it(TOOL, waiting_id=name, **WORDS)
        assert world.waiting.rows[name]["state"] == became
    go(body())


@pytest.mark.parametrize("missing", [{"channel": None}, {"not_given": ("channel_id",)}])
def test_a_server_that_can_not_be_asked_or_lets_an_agent_name_itself_gets_no_post(world, missing):
    async def body():
        if "channel" in missing:
            world.entry = replace(world.entry, channel=None)
        else:
            world.entry = replace(world.entry, needs={**world.entry.needs, TOOL: replace(world.entry.needs[TOOL], **missing)})
        await world.lend()
        assert await world.reason() == post.NOT_READ and world.sent == [] and world.waiting.rows == {}
    go(body())


def test_the_checksum_of_every_other_call_is_the_one_an_earlier_version_makes():
    """The number was made by the version before this one, from the same words: its questions stay good after the change, and it reads
    those of this one."""
    about = {"loan_id": "loan-1", "incarnation": "first", "tool": "fly", "digest": "1" * 64, "arguments": {"to": "ana@example.com", "n": 1.0}}
    assert waiting.checksum("secret", **about) == waiting.checksum("secret", **about, post=None) == EARLIER
    assert waiting.checksum("secret", **about, post={"channel_id": "C0"}) != EARLIER


EARLIER = "b642d4b0f2cc3fe58fb37061a67678b6ba2e8de16fe7ebf6bfa44b3d15b5e7be"
PAIR = (says(TOOL, "chat", ["chat:post", "chat:channels"], [need("shop", "chat:write", "chat:list")], publishes=True, not_given=["channel_id", "sent_by"]),
        says("notice_board", "chat", ["chat:channels"], [need("shop", "chat:list")], for_host=True, others_text=True),
        says("search", "chat", ["chat:read"], [need("shop", "chat:read")], others_text=True))
MEMBER = account("one", claims=("chat:write", "chat:list", "chat:read"))


def test_the_question_for_the_channel_is_offered_to_nobody():
    async def body():
        found, _ = listed([MEMBER], by_itself(), PAIR)
        [item] = await found.offered("ana")
        assert [tool["name"] for tool in item["tools"]] == [TOOL, "search"] and "notice_board" not in str(await found.kinds())
        entry = await found.one("ana", item["connector_id"])
        assert set(entry.needs) == {TOOL, "search"} and "notice_board" not in (*entry.readers, *entry.letters)
        assert entry.channel == platform.ToolNeeds(("chat:channels",), ("chat:list",)) and post.can_ask(entry, TOOL) and entry.channel_tool == "notice_board"
    asyncio.run(body())


@pytest.mark.parametrize("asks", [
    {"grants": ["chat:admin"]}, {"accounts": [need("shop", "chat:list", "chat:read")]}, {"accounts": [need("sky", "chat:list")]},
    {"for_host": False}, {"group": "paper"}])
def test_it_is_not_asked_when_it_wants_more_than_the_post_or_is_for_agents(asks):
    said = {"grants": ["chat:channels"], "accounts": [need("shop", "chat:list")], "for_host": True, "group": "chat", **asks}

    async def body():
        found, _ = listed([MEMBER], by_itself(), (PAIR[0], says("notice_board", **said)))
        name = next(one["connector_id"] for one in await found.offered("ana") if one["kind"].endswith("/chat"))
        assert (await found.one("ana", name)).channel is None
    asyncio.run(body())


def test_two_that_say_which_channel_are_none_and_a_post_with_one_of_the_two_marks_is_refused():
    async def body():
        also = says("notice_other", "chat", ["chat:channels"], [need("shop", "chat:list")], for_host=True)
        found, _ = listed([MEMBER], by_itself(), (*PAIR, also))
        name = next(one["connector_id"] for one in await found.offered("ana") if one["kind"].endswith("/chat"))
        entry = await found.one("ana", name)
        assert entry.channel is None and entry.channel_tool == "" and not post.can_ask(entry, TOOL)
    asyncio.run(body())
    half = SimpleNamespace(needs={"any_name": platform.ToolNeeds((), (), publishes=True, not_given=("channel_id",))}, channel=object())
    assert post.is_post(half, "any_name") and not post.can_ask(half, "any_name")


def test_a_page_hears_of_the_tool_itself_where_it_writes(tmp_path):
    entry = Wall(tmp_path).entry
    ours = platform.PlatformConnector(owner_subject="ana", entry=replace(entry, needs={
        **entry.needs, "mail": platform.ToolNeeds((), (), sends=True, recipients=("to",)), "tell": platform.ToolNeeds((), (), publishes=True)}))
    assert [each.for_page(ours, tool).get("writes_to") for tool in (TOOL, "mail", "tell", "look")] == ["channels", "addresses", "nobody_named", None]


class Drop(Wall):
    """The same channel, and what goes there is a file that was laid down before."""

    def __init__(self, folder):
        super().__init__(folder)
        schema = {"type": "object", "required": ["channel", "files"], "properties": {
            **{name: {"type": "string"} for name in ("channel", "comment", "account_id", "channel_id", "sent_by")}, "files": {"type": "array"}}}
        look = self.entry.needs["look"]
        self.entry = replace(
            self.entry, tools=(RemoteMCPTool.build(connector_id=platform.TOOLS_OF, name="notice_hang", description="Post a file", input_schema=schema),
                               one_account.tool("look")),
            needs={"look": look, "notice_hang": platform.ToolNeeds(("kites:write",), CLAIMS, not_given=("channel_id", "files", "sent_by"),
                                                                 shown_files=("files",), publishes=True)})
        self.ceiling, self.scanned, self.store = {"notice_hang", "look"}, [], files_too.Store()
        self.slots = files_too.Slots()
        self.staged = files_too.staged.StagedFiles(load=self.store.load, delete=self.store.delete)

    async def scan(self, held):
        assert self.waiting.rows == {} and all(name == "notice_board" for _u, _a, name, _w in self.sent), "before anybody is asked"
        self.scanned.append(held)

    def door(self):
        made = super().door()
        made._staged, made._scan, made._upload_slots = self.staged, self.scan, self.slots
        return made

    def for_owner(self):
        made = super().for_owner()
        made._staged = self.staged
        return made

    lay = files_too.Upload.lay


def test_a_file_is_looked_through_and_asked_about_with_its_channel_and_goes_once(tmp_path):
    async def body():
        world = Drop(tmp_path)
        await world.lend_kite(("notice_hang", "look"), own_agents=True)
        one = world.lay()
        words = {"channel": "#reading-room", "comment": "The new plan", "files": [one]}
        said = await world.try_it("notice_hang", **words)
        assert said.structured_content["reason"] == "project_waits_for_owner", said
        assert world.scanned == [[files_too.PNG]] and [name for _u, _a, name, _w in world.sent] == ["notice_board"]
        [row] = world.waiting.rows.values()
        seen = await world.for_owner().look(owner="ana", name=row["id"], arguments=words)
        assert seen["same"] is True and seen["shown_files"] == ["files"] and seen["post"]["channel"] == "#reading-room"
        opened = await world.for_owner().file(owner="ana", name=row["id"], mark=seen["mark"], staged_ref=one["staged_ref"])
        assert opened["ok"] and opened["sha256"] == one["sha256"]
        await world.for_owner().answer(owner="ana", name=row["id"], answer="approve", mark=seen["mark"], arguments=words)
        other = {**words, "files": [world.lay("staged:other", b"other")]}
        assert (await world.try_it("notice_hang", waiting_id=row["id"], **other)).is_error, "the yes fits only the file its owner saw"
        assert not (await world.try_it("notice_hang", waiting_id=row["id"], **words)).is_error
        went = [arguments for _u, _a, name, arguments in world.sent if name == "notice_hang"]
        assert went == [{**words, "account_id": "acc-1", "channel_id": "C0ROOM", "sent_by": "kite"}]
        assert ("ana", one["staged_ref"]) not in world.store.held, "nothing stays behind"
        assert (await world.try_it("notice_hang", waiting_id=row["id"], **words)).is_error, "one yes, one file"
    go(body())


def test_a_card_for_files_alone_holds_the_question_for_the_channel(tmp_path):
    world = Drop(tmp_path)
    assert post.is_post(world.entry, "notice_hang") and post.can_ask(world.entry, "notice_hang")
    assert set(platform._on_card(["notice_hang"], world.entry)) == {"notice_board", "notice_hang"}
    assert set(platform._on_card(["look"], world.entry)) == {"look"}
