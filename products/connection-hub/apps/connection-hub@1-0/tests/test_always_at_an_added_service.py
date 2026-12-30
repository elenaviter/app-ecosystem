# SPDX-License-Identifier: MIT
# Copyright (c) 2026 Elena Viter

"""A service somebody added by its address: what goes without a question there is counted, and its owner sees that nobody was asked."""

import dataclasses
from copy import deepcopy

import pytest

from hub_services import hub_service
from test_project_servers import Places, World, accounts_use, go, use

platform, proof, each = hub_service("platform_loans"), hub_service("account_lender_proof"), hub_service("each_time")
TOOL = "Add_note"


class Counting(World):
    """The project has a tick for the tool. ``most``: how much goes in an hour, from one agent without a question and from the account."""

    def __init__(self, folder):
        super().__init__(folder)
        self.ticks, self.most, self.unasked, self.all, self.rights = {TOOL: "m1"}, {"agent": 2, "account": 3}, [], [], []
        self.limits = {}
        self.role = accounts_use.LenderRole(True, "term-1", an_hour=self.most, removed_ticks=frozenset())

    async def one_unasked(self, subject, account, *, project, agent, most):
        self.limits["agent"] = most
        self.unasked.append((subject, account, project, agent))
        return 0 if len(self.unasked) <= most else 1200

    async def one_more(self, subject, account, *, project, most, only_look=False):
        self.limits["account"] = most
        if not only_look:
            self.all.append((subject, account, project))
        return 0 if len(self.all) <= most else 900

    async def write(self, *, right="", **given):
        await super().write(**given)
        self.rights.append(right)

    def door(self):
        made = super().door()
        async def none(*_, **__):
            raise AssertionError("one of our own servers was asked")
        made._platform = platform.PlatformLoans(one=none, list_tools=none, allowed=none, asks_each_time=none, send=none, cards=None,
                                                count=self.one_more, count_unasked=self.one_unasked)
        return made

@pytest.fixture
def world(tmp_path):
    return Counting(tmp_path)


@pytest.mark.parametrize("own_agents", [False, True])
def test_under_the_tick_it_goes_up_to_its_number_and_its_owner_sees_that_nobody_was_asked(world, own_agents):
    async def body():
        if own_agents:
            world.person, world.modes["https://notes.example/mcp"] = "ana", "own"
        await world.lend(names=(TOOL,), own_agents=own_agents, always=[TOOL])
        tool = (await world.listed())[1][TOOL]
        for _ in range(2):
            assert not (await world.call(tool, text="hello")).is_error
        assert world.rights == [use.UNASKED] * 2 and len(world.all) == 2 and {one[1] for one in world.unasked} == {world.connector.connector_id}
        over = await world.call(tool, text="hello")
        assert over.is_error and over.structured_content["reason"] == "project_mail_limit_reached"
        assert over.structured_content["retry_after_seconds"] == 1200 and len(world.server.seen) == 2
    go(body())


@pytest.mark.parametrize("old_choice", ["unmarked", "implicit"])
def test_a_tick_is_required_in_both_the_list_and_call_without_rewriting_the_old_choice(world, old_choice):
    async def body():
        world.server.offered["search"]["annotations"] = {"readOnlyHint": True}
        loan = await world.lend(always=["search", TOOL] if old_choice == "unmarked" else None)
        if old_choice == "unmarked":
            loan["ways"][TOOL].pop("tick")
        previous_ways = deepcopy(loan["ways"])
        project = loan["project_ref"]
        binding, tools = await world.listed()
        world.readers.add(f"client:{binding.caller.client_id}")

        async def check(always):
            [mine] = (await world.people.mine(owner="ana", project_ref=project))["loans"]
            [shared] = (await world.people.shared(member="ben", project_ref=project))["loans"]
            expected = sorted(["search", *([TOOL] if always else [])])
            assert mine["always"] == shared["always"] == expected
            dispatches = len(world.server.seen)
            answer = await world.call_named(binding, tools[TOOL])
            if always:
                assert not answer.is_error, answer.structured_content
                assert world.rights[-1] == use.UNASKED
            else:
                assert answer.is_error and answer.structured_content["reason"] == "project_waits_for_owner"
            assert len(world.server.seen) == dispatches + int(always)

        assert not (await world.call_named(binding, tools["search"])).is_error
        world.ticks = {}
        await check(False)
        assert not world.unasked
        world.ticks = {TOOL: "first-tick"}
        await check(old_choice == "unmarked")
        assert loan["ways"] == previous_ways
        if previous_ways is not None:
            assert previous_ways[TOOL]["always"] and "tick" not in previous_ways[TOOL]

        world.role = dataclasses.replace(world.role, removed_ticks=None)
        await check(False)
        world.ticks = {}
        world.role = dataclasses.replace(world.role, removed_ticks=frozenset({TOOL}))
        await check(False)
        world.ticks = {TOOL: "different-tick"}
        await check(False)
        assert loan["ways"] == previous_ways

        await world.lend(world.connector, always=["search", TOOL])
        binding, tools = await world.listed()
        await check(True)
        world.ticks = {}
        await check(False)
        world.ticks = {TOOL: "third-tick"}
        await check(False)
        assert world.rights.count(use.UNASKED) == len(world.unasked) == (2 if old_choice == "unmarked" else 1)
    go(body())


@pytest.mark.parametrize("sign_in_refused", [False, True])
def test_the_list_requires_known_withdrawal_history_for_an_old_unmarked_choice(world, sign_in_refused):
    async def body():
        loan = await world.lend(names=(TOOL,), always=[TOOL])
        loan["ways"][TOOL].pop("tick")
        if sign_in_refused:
            loan["sign_in_refused_at"] = "2026-12-28T00:00:00Z"
        for removed in (frozenset(), frozenset({TOOL}), None):
            world.role = dataclasses.replace(world.role, removed_ticks=removed)
            [read] = (await world.people.mine(owner="ana", project_ref=loan["project_ref"]))["loans"]
            assert read["state"] == ("sign_in_needed" if sign_in_refused else "active")
            assert read["always"] == ([TOOL] if removed == frozenset() else [])
    go(body())


def test_a_marked_always_is_usable_when_the_withdrawal_history_is_full(world):
    async def body():
        world.role = dataclasses.replace(world.role, removed_ticks=None)
        loan = await world.lend(names=(TOOL,), always=[TOOL])
        [listed] = (await world.people.mine(owner="ana", project_ref=loan["project_ref"]))["loans"]
        assert listed["always"] == [TOOL] and listed["always_ticks"] == world.ticks
        tool = (await world.listed())[1][TOOL]
        assert not (await world.call(tool)).is_error
        assert len(world.unasked) == len(world.all) == len(world.server.seen) == 1
    go(body())


@pytest.mark.parametrize("uses_default, limits", [(True, {"agent": 200, "account": 600}), (False, {"agent": 10, "account": 30})])
def test_added_service_applies_its_default_only_when_board_says_it_should(world, uses_default, limits):
    async def body():
        world.role = dataclasses.replace(world.role, an_hour={"agent": 10, "account": 30}, an_hour_default=uses_default)
        await world.lend(names=(TOOL,), always=[TOOL])
        tool = (await world.listed())[1][TOOL]
        assert not (await world.call(tool)).is_error
        assert world.limits == limits
    go(body())


def test_a_busy_call_uses_neither_hourly_allowance(world):
    async def body():
        world.role = dataclasses.replace(world.role, an_hour_default=True)
        await world.lend(names=(TOOL,), always=[TOOL])
        tool = (await world.listed())[1][TOOL]
        world.places = places = Places(full=True)

        busy = await world.call(tool)
        assert busy.is_error and busy.structured_content["reason"] == "outside_service_busy"
        assert len(places.asked) == 1 and places.left == 0
        assert not world.limits and not world.unasked and not world.all and not world.server.seen

        places.full = False
        assert not (await world.call(tool)).is_error
        assert places.left == 1
        assert world.limits == {"agent": 200, "account": 600}
        assert len(world.unasked) == len(world.all) == len(world.server.seen) == 1
    go(body())


@pytest.mark.parametrize("full", ["agent", "account"])
def test_an_hourly_refusal_releases_the_call_place(world, full):
    async def body():
        world.role = dataclasses.replace(world.role, an_hour_default=True)
        await world.lend(names=(TOOL,), always=[TOOL])
        tool = (await world.listed())[1][TOOL]
        world.places = places = Places()
        if full == "agent":
            world.unasked[:] = [None] * 200
        else:
            world.all[:] = [None] * 600

        over = await world.call(tool)
        assert over.is_error and over.structured_content["reason"] == "project_mail_limit_reached"
        assert over.structured_content["retry_after_seconds"] == (1200 if full == "agent" else 900)
        assert len(places.asked) == places.left == 1 and not world.server.seen

        world.unasked.clear()
        world.all.clear()
        assert not (await world.call(tool)).is_error
        assert len(places.asked) == places.left == 2 and len(world.server.seen) == 1
    go(body())


@pytest.mark.parametrize("interrupted", ["timeout", "lost reply"])
def test_an_interrupted_write_counts_once_and_frees_its_call_place(world, interrupted):
    async def body():
        await world.lend(names=(TOOL,), always=[TOOL])
        tool = (await world.listed())[1][TOOL]
        world.places = places = Places()
        if interrupted == "timeout":
            world.seconds = (0.3, 0.1)
            world.server.wait = 60
            expected = "project_server_too_slow"
        else:
            world.server.answer = ConnectionError("The test transport disconnected after dispatch")
            expected = "project_server_unavailable"

        answer = await world.call(tool)
        assert answer.is_error and answer.structured_content["reason"] == expected
        assert len(places.asked) == places.left == 1
        assert len(world.unasked) == len(world.all) == len(world.server.seen) == 1
    go(body())


def test_a_call_with_its_owners_yes_counts_for_the_account_only_where_the_project_has_a_tick(world):
    async def body():
        await world.lend(names=(TOOL,), always=[])
        tool = (await world.listed())[1][TOOL]
        world.table = {TOOL}
        for ticks, counted in (({TOOL: "m1"}, 1), ({}, 1)):
            world.ticks = ticks
            asked = await world.call(tool, text="hello")
            assert asked.is_error and (name := asked.structured_content["waiting"]["id"])
            world.waiting.rows[name]["state"] = "approved"
            done = await world.call_named(await world.binding(), tool, waiting_id=name, text="hello")
            assert not done.is_error, done.structured_content
            assert len(world.all) == counted and world.unasked == []
    go(body())


def test_a_tool_that_becomes_harmless_just_goes_as_long_as_its_tick_stands(world):
    async def body():
        await world.lend(names=(TOOL,), always=[TOOL])
        world.server.offered[TOOL]["annotations"] = {"readOnlyHint": True}
        tool = (await world.listed())[1][TOOL]
        connector = (await world.servers.list(owner_subject="ana"))[0]
        loan = {**next(iter(world.records.rows.values())), "without_asking": world.ticks}
        reads = dataclasses.replace(connector, tools=tuple(dataclasses.replace(one, reads=True) for one in connector.tools))
        assert not each.must_ask(loan, reads, TOOL) and not each.goes_by_a_tick(loan, reads, TOOL)
        assert each.must_ask({**loan, "without_asking": {}}, reads, TOOL), "the tick was taken away"
        assert not (await world.call(tool)).is_error
    go(body())


@pytest.mark.parametrize("many, kept", [(21, 21), (255, 255), (256, 0)])
def test_a_large_service_keeps_all_its_ticks(many, kept):
    request = {"service": "s", "project_ref": "p", "subject": "ana"}
    said = proof.read_account_lender_answer({"request": request}, {"ok": True, "request": request, "admin": True, "term": "t", "chosen": True,
                                                                   "without_asking": {f"tool_{one}": "m" for one in range(many)}})
    assert len(said["without_asking"]) == kept


@pytest.mark.parametrize("another_changed_too", [False, True])
@pytest.mark.parametrize("tool", ["search", TOOL])
def test_a_tool_that_can_delete_by_now_asks_whatever_else_changed_in_the_list(world, tool, another_changed_too):
    """Its fingerprint stays, as only its rights are others. With another tool changed too, the new list waits beside the old one."""
    other = TOOL if tool == "search" else "search"

    async def body():
        loan = await world.lend(always=["search", TOOL])
        binding, tools = await world.listed()
        assert not (await world.call_named(binding, tools[tool])).is_error
        world.server.offered[tool]["annotations"] = {"readOnlyHint": False, "destructiveHint": True}
        if another_changed_too:
            world.server.offered[other]["description"] = "in other words"
        now = await world.servers.refresh(owner_subject="ana", connector_id=world.connector.connector_id,
                                          expected_revision=world.connector.revision)
        assert bool(now.pending_tools) == another_changed_too
        assert each.effect_of_call(now, tool) == each.DELETES
        [mine] = (await world.people.mine(owner="ana", project_ref=loan["project_ref"]))["loans"]
        assert tool not in mine["always"]
        before = len(world.server.seen)
        answer = await world.call_named(binding, tools[tool])
        assert answer.is_error and answer.structured_content["reason"] == "project_waits_for_owner"
        assert len(world.server.seen) == before
    go(body())
