# SPDX-License-Identifier: MIT
# Copyright (c) 2026 Elena Viter

"""A post goes without a question where the project has ticked it and its account's owner picked "always": in a channel only to the
channels they listed, by their ids, and a few in an hour. What is published for everybody has no list. All else asks as before."""

import asyncio
from dataclasses import replace

import pytest

from connection_hub.remote_mcp.models import RemoteMCPTool
from hub_services import hub_service
from test_a_post_asks_first import ROOM, SCHEMA, TOOL, WORDS, Drop, Wall, files_too, no
from test_platform_loans import SERVICE
from test_project_servers import LIBRARY, go

listed = hub_service("project_mail_recipients")
each, post, TOOLS_OF = hub_service("each_time"), hub_service("post_question"), hub_service("platform_loans").TOOLS_OF
Refused = hub_service("project_account_use").ProjectAccountRefused
CHANNEL = "#reading-room"


class Ticked(Wall):
    """``rooms``: what the service says a name is. ``channel`` False: what is posted is for everybody, as on a profile."""

    def __init__(self, folder, channel=True):
        super().__init__(folder)
        self.ticks, self.unasked, self.read, self.an_hour = {TOOL: "t1"}, [], frozenset(), {}
        self.an_hour_default, self.limits = False, {}
        self.rooms = {CHANNEL: ROOM, "#shelves": {**ROOM, "id": "C1SHELF", "name": "shelves"}}
        if not channel:
            needs = self.entry.needs
            self.entry = replace(self.entry, channel=None, needs={"look": needs["look"], "say": replace(needs[TOOL], not_given=())},
                                 tools=(self.entry.tools[1], RemoteMCPTool.build(connector_id=TOOLS_OF, name="say", description="Say it to all", input_schema=SCHEMA)))
            self.ticks, self.ceiling = {"say": "t1"}, {"say", "look"}

    async def one_unasked(self, subject, account_id, *, project, agent, most):
        self.limits["agent"] = most
        self.unasked.append(agent)
        return 0 if len(self.unasked) <= most else 900

    def platform(self):
        made = super().platform()
        count = made._count

        async def account(*args, most, **kwargs):
            self.limits["account"] = most
            return await count(*args, most=most, **kwargs)

        made._count = account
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
        made = super().door()
        before = made._lender_still_may

        async def still_may(*args, **more):
            return replace(await before(*args, **more), without_asking=self.ticks, an_hour=self.an_hour, an_hour_default=self.an_hour_default)

        async def had(*_args, **_more):
            return self.read
        made._lender_still_may, made._had_letters = still_may, had
        return made

    async def send(self, url, access, name, arguments):
        if name == "notice_board":
            said = self.rooms.get(arguments["channel"])
            self.room = {"ok": True, "error": None, "ret": said} if said else no("channel_not_found")
        return await super().send(url, access, name, arguments)

    async def lend(self, always=(TOOL,), channels=(CHANNEL,), tool=TOOL):
        chosen = {one.name: one.descriptor_digest for one in self.entry.tools if one.name in (tool, "look")}
        await self.people.open(owner="ana", session="s", project_ref=LIBRARY, connector_id=self.entry.connector_id, tools=chosen, own_agents=True,
                               always=list(always), **({} if channels is None else {"may_write_to": {"everyone": False, "recipients": list(channels)}}))
        [name] = (await self.yes())["loans"]
        loan = self.records.rows[name]
        if channels:
            await self.allow(loan, recipients=channels)
        return loan


class TickedDrop(Ticked, Drop):
    """The same, with one file in the post."""


@pytest.fixture
def world(tmp_path):
    return Ticked(tmp_path)


@pytest.mark.parametrize("read", [frozenset(), frozenset({"letter"}), frozenset({"text"})])
def test_a_post_in_a_listed_channel_goes_at_once_whatever_was_read(world, read):
    async def body():
        await world.lend()
        world.read = read
        assert not (await world.try_it(TOOL, **WORDS)).is_error
        assert world.posts() == [{**WORDS, "account_id": "acc-1", "channel_id": "C0ROOM", "sent_by": "kite"}]
        assert world.waiting.rows == {} and len(world.unasked) == 1
    go(body())


@pytest.mark.parametrize("always", [(), (TOOL,)])
def test_another_channel_is_refused_and_nobody_is_asked(world, always):
    async def body():
        await world.lend(always=always)
        assert await world.reason(channel="#shelves") == post.NOT_LISTED
        assert world.posts() == [] and world.waiting.rows == {} and world.unasked == []
    go(body())


def test_a_channel_counts_by_its_id_not_by_its_name(world):
    async def body():
        await world.lend()
        world.rooms = {CHANNEL: {**ROOM, "id": "C9NEW"}, "#moved": {**ROOM, "name": "moved"}}
        assert await world.reason() == post.NOT_LISTED, "another channel has its name now"
        assert not (await world.try_it(TOOL, **{**WORDS, "channel": "#moved"})).is_error, "the same one, renamed"
        assert [one["channel_id"] for one in world.posts()] == ["C0ROOM"] and world.waiting.rows == {}
    go(body())


def test_without_a_list_each_post_asks_and_any_channel_is_possible(world):
    async def body():
        await world.lend(always=(), channels=())
        for name in (CHANNEL, "#shelves"):
            assert await world.reason(channel=name) == "project_waits_for_owner"
        assert world.posts() == [] and len(world.waiting.rows) == 2
    go(body())


@pytest.mark.parametrize("channels", [(), None])
def test_always_can_not_be_picked_without_a_channel_or_without_the_tick(world, channels):
    async def body():
        with pytest.raises(Refused, match="project_server_always_needs_addresses"):
            await world.lend(channels=channels)
        world.ticks = {}
        with pytest.raises(Refused, match="project_server_always_asks"):
            await world.lend()
    go(body())


@pytest.mark.parametrize("later", [{}, {TOOL: "t2"}])
def test_a_tick_taken_back_asks_at_once_and_a_new_one_wakes_no_earlier_pick(world, later):
    async def body():
        await world.lend()
        world.ticks = later
        assert await world.reason() == "project_waits_for_owner" and world.posts() == []
    go(body())


def test_an_old_unnumbered_post_choice_respects_the_tick_and_channel_list(world):
    async def body():
        loan = await world.lend()
        loan["ways"][TOOL].pop("tick")
        assert await world.reason(channel="#shelves") == post.NOT_LISTED
        assert not (await world.try_it(TOOL, **WORDS)).is_error
        assert len(world.posts()) == len(world.unasked) == 1

        world.ticks = {}
        assert await world.reason() == "project_waits_for_owner"
        world.role = replace(world.role, removed_ticks=frozenset({TOOL}))
        world.ticks = {TOOL: "t2"}
        assert await world.reason() == "project_waits_for_owner"
        assert len(world.posts()) == 1
    go(body())


def test_the_number_of_the_hour_holds_for_posts(world):
    async def body():
        await world.lend()
        world.an_hour = {"agent": 2}
        for _ in range(2):
            assert not (await world.try_it(TOOL, **WORDS)).is_error
        assert await world.reason() == "project_mail_limit_reached" and len(world.posts()) == 2 and world.waiting.rows == {}
    go(body())


def test_a_builtin_post_keeps_its_default_when_board_marks_it_as_default(world):
    async def body():
        await world.lend()
        world.an_hour, world.an_hour_default = {"agent": 10, "account": 30}, True
        assert not (await world.try_it(TOOL, **WORDS)).is_error
        assert world.limits == {"agent": 10, "account": 30}
    go(body())


def test_a_list_taken_away_ends_the_pick_and_one_nobody_can_read_lets_nothing_out(world, monkeypatch):
    async def body():
        loan = await world.lend()
        await world.allow(loan, recipients=[])
        assert await world.reason() == "project_waits_for_owner"
        await world.allow(world.records.rows[loan["loan_id"]], recipients=[CHANNEL])
        assert await world.reason(text="Another") == "project_waits_for_owner", "a channel added later doesn't bring it back"

        async def away(*_):
            raise ConnectionError("postgres.example")
        monkeypatch.setattr(world.kept, "read", away)
        assert await world.reason(text="A third") == "project_mail_recipients_unavailable" and world.posts() == []
    go(body())


@pytest.mark.parametrize("now", [listed.MayWriteTo(), listed.MayWriteTo(everyone=True, recipients=("C0ROOM #reading-room",)), listed.MayWriteTo(recipients=("C1SHELF #shelves",))])
def test_a_list_changed_while_the_service_is_asked_for_the_channel_lets_nothing_out_unasked(world, now, monkeypatch):
    async def body():
        await world.lend()
        before, looks = world.kept.read, []

        async def read(loan):
            looks.append(loan)
            return await before(loan) if len(looks) == 1 else now
        monkeypatch.setattr(world.kept, "read", read)
        if now.everyone:
            now_listed = await world.try_it(TOOL, **WORDS)
            assert not now_listed.is_error, "it stands on the list itself"
        else:
            assert await world.reason() == post.NOT_LISTED and world.posts() == [] and world.unasked == []
        assert len(looks) == 2 and world.waiting.rows == {}
    go(body())


def test_a_name_that_leads_nowhere_changes_nothing_of_the_list(world):
    async def body():
        loan = await world.lend()
        with pytest.raises(Refused, match="project_post_channel_not_possible"):
            await world.allow(loan, recipients=[CHANNEL, "#nowhere"])
        said = await world.allow(loan, recipients=[CHANNEL, "#shelves"])
        assert said["may_write_to"] == {"everyone": False, "recipients": [CHANNEL, "#shelves"], "of": "channels"}
        [kept] = world.kept.rows.values()
        assert kept.recipients == ("C0ROOM #reading-room", "C1SHELF #shelves") and said["always"] == [TOOL]
    go(body())


@pytest.mark.parametrize("names", [["reading-room"], ["ana@example.com"], ["#a b"], ["#"], [7], "#a", [f"#c{n}" for n in range(21)]])
def test_only_plain_names_of_channels_are_a_list(names):
    with pytest.raises(Refused, match="project_mail_recipients_invalid"):
        post.checked_channels(False, names)


def test_a_channel_taken_off_the_list_while_a_post_waits_gets_no_yes(world):
    async def body():
        loan = await world.lend(always=())
        assert await world.reason() == "project_waits_for_owner"
        [row] = world.waiting.rows.values()
        seen = await world.for_owner().look(owner="ana", name=row["id"], arguments=WORDS)
        assert seen["outside"] == []
        await world.allow(loan, recipients=["#shelves"])
        assert (await world.for_owner().look(owner="ana", name=row["id"], arguments=WORDS))["outside"] == [CHANNEL]
        with pytest.raises(Refused, match=post.NOT_LISTED):
            await world.for_owner().answer(owner="ana", name=row["id"], answer="approve", mark=seen["mark"], arguments=WORDS)
    go(body())


@pytest.mark.parametrize("read", [frozenset(), frozenset({"letter"})])
def test_what_is_published_for_everybody_needs_the_tick_and_no_list(tmp_path, read):
    async def body():
        world = Ticked(tmp_path, channel=False)
        loan = await world.lend(always=("say",), channels=None, tool="say")
        world.read = read
        assert "may_write_to" not in await world.people._shown(loan, "ana")
        assert not (await world.try_it("say", channel="x", text="Open")).is_error and len(world.unasked) == 1
        world.ticks = {}
        said = await world.try_it("say", channel="x", text="Open again")
        assert said.structured_content["reason"] == "project_waits_for_owner" and len(world.sent) == 1
    go(body())


def test_an_account_everybodys_agents_use_still_publishes_nothing(tmp_path):
    async def body():
        world = Ticked(tmp_path, channel=False)
        world.modes[SERVICE] = "project"
        entry = await world.platform().named(owner_subject="ana", connector_id=world.entry.connector_id)
        assert each.kept_from_shared(entry, "say") is True and each.for_page(entry, "say")["shared"] is False
    asyncio.run(body())


def test_a_file_goes_at_once_too_after_it_was_looked_through(tmp_path):
    async def body():
        world = TickedDrop(tmp_path)
        world.ticks, world.read = {"notice_hang": "t1"}, frozenset({"letter"})
        await world.lend(always=("notice_hang",), tool="notice_hang")
        one = world.lay()
        words = {"channel": CHANNEL, "comment": "The new plan", "files": [one]}
        assert not (await world.try_it("notice_hang", **words)).is_error
        assert world.scanned == [[files_too.PNG]] and world.waiting.rows == {} and len(world.unasked) == 1
        assert [sent for _u, _a, name, sent in world.sent if name == "notice_hang"] == [
            {**words, "account_id": "acc-1", "channel_id": "C0ROOM", "sent_by": "kite"}]
        assert ("ana", one["staged_ref"]) not in world.store.held, "nothing stays behind"
    go(body())
