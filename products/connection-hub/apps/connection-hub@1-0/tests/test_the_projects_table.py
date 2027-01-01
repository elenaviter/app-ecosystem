# SPDX-License-Identifier: MIT
# Copyright (c) 2026 Elena Viter

"""The project's own table: which tools of a server its admins allow, and for which "always" is the most. The smaller of the
table and the owner's pick counts, when a pick is saved and at every call."""

import dataclasses

import pytest

from hub_services import hub_service
from test_always_at_an_added_service import Counting
from test_each_time import OURS, theirs
from test_project_servers import LIBRARY, go, refuses, world  # noqa: F401 - ``world`` is the fixture

each, proof = hub_service("each_time"), hub_service("account_lender_proof")
READS, WRITES = "search", "Add_note"


async def reason(world, tool, **arguments):
    return (await world.call(tool, **arguments)).structured_content["reason"]


@pytest.mark.parametrize("tool", [READS, WRITES])
def test_a_person_cannot_set_to_always_what_is_set_to_once_by_admin(tmp_path, tool):
    """At saving and at a call, for a tool that only reads too."""
    world = Counting(tmp_path)

    async def body():
        world.table, world.ticks = {READS, WRITES}, {}   # both on Once
        with pytest.raises(hub_service("project_account_use").ProjectAccountRefused, match="^project_server_always_asks$"):
            await world.lend(names=(tool,), always=[tool])
        world.ticks = {tool: "m1"}                       # the admin allows Always, the person picks it
        await world.lend(connector=world.connector, names=(tool,), always=[tool])
        listed = (await world.listed())[1][tool]
        assert not (await world.call(listed, text="hello")).is_error and len(world.server.seen) == 1
        world.ticks = {}                                 # and the admin goes back to Once
        assert await reason(world, listed, text="hello") == "project_waits_for_owner", "the call asks, whatever the person picked"
        assert len(world.server.seen) == 1, "and nothing went out"
        [shown] = (await world.people.read(owner="ana", project_ref=LIBRARY))["loans"]
        assert shown["always"] == []
    go(body())


def test_once_and_then_always_again_needs_a_new_pick(world):
    async def body():
        world.table, world.ticks = {READS}, {READS: "m1"}
        await world.lend(names=(READS,), always=[READS])
        tool = (await world.listed())[1][READS]
        world.ticks = {READS: "m2"}
        assert await reason(world, tool) == "project_waits_for_owner"
        await world.lend(connector=world.connector, names=(READS,), always=[READS])
        assert not (await world.call((await world.listed())[1][READS])).is_error
    go(body())


def test_what_is_not_allowed_can_not_be_saved_is_in_no_list_and_never_goes_out(world):
    async def body():
        world.table, world.ticks = {READS}, {READS: "m1"}
        with pytest.raises(hub_service("project_account_use").ProjectAccountRefused, match="^project_tool_not_allowed$"):
            await world.lend()
        world.table = {READS, WRITES}
        await world.lend(connector=world.connector, always=[READS])
        before = (await world.listed())[1]
        assert set(before) == {READS, WRITES}
        world.table = {READS}
        assert set((await world.listed())[1]) == {READS}
        assert await reason(world, before[WRITES], text="hello") == "project_tool_not_allowed"   # an agent with the list from before
        assert world.server.seen == [] and world.rows[-1] == (WRITES, "project_tool_not_allowed")
        world.table = {READS, WRITES}
        assert set((await world.listed())[1]) == {READS, WRITES}, "the person's own choice was kept"
    go(body())


def test_a_table_that_nobody_filled_allows_nothing(world):
    async def body():
        world.table = set()
        with pytest.raises(hub_service("project_account_use").ProjectAccountRefused, match="^project_tool_not_allowed$"):
            await world.lend(names=(READS,))
    go(body())
    assert each.most_of(theirs(look=True), None, {"look": "m"}) == {}


def test_a_service_from_before_there_were_tables_goes_on_as_before(tmp_path):
    """No tool is closed and "always" follows the old rule. From the first saved table on, only that one counts."""
    world = Counting(tmp_path)

    async def body():
        world.table, world.ticks = proof.AS_BEFORE, {WRITES: "m1"}
        await world.lend(always=[READS, WRITES])
        before = (await world.listed())[1]
        assert set(before) == {READS, WRITES}
        assert not (await world.call(before[READS], text="a")).is_error and not (await world.call(before[WRITES], text="b")).is_error
        [shown] = (await world.people.read(owner="ana", project_ref=LIBRARY))["loans"]
        assert shown["always"] == sorted([READS, WRITES]) and len(world.server.seen) == 2
        world.table = {READS}                            # the admin saves the table: reading on Once, writing left out
        assert set((await world.listed())[1]) == {READS}
        assert await reason(world, before[WRITES], text="c") == "project_tool_not_allowed", "an agent that still holds the old list"
        assert await reason(world, before[READS], text="d") == "project_waits_for_owner" and len(world.server.seen) == 2
    go(body())


def test_a_change_between_the_question_and_the_yes_counts(world):
    async def body():
        connector = await world.add()
        chosen = {tool.name: tool.descriptor_digest for tool in connector.tools}
        await world.people.open(owner="ana", session="s", project_ref=LIBRARY, connector_id=connector.connector_id, tools=chosen)
        world.table = {READS}
        await refuses("project_tool_not_allowed", world.yes())
        assert world.records.rows == {}
    go(body())


def test_a_mailbox_has_no_such_table():
    assert each.most_of(OURS, None, None) == {}
    box = dataclasses.replace(OURS, entry=dataclasses.replace(OURS.entry, mailbox=True))
    assert each.most_of(box, None, None) is None and each.may_be_always(box, "look", {}, None)
    digest = "a" * 64
    assert "tick" not in each.ways_of(box, {"look": digest}, ["look"], {"look": "m1"})["look"], "its record stays as it was"


def answer(**said):
    request = {"service": "https://notes.example/mcp", "project_ref": "p", "subject": "ana"}
    return proof.read_account_lender_answer({"request": request}, {
        "ok": True, "request": request, "admin": True, "term": "t", "chosen": True, **said})


def test_the_applications_answer_names_the_table_or_there_is_none():
    assert answer(allowed_tools=["b", "a"])["allowed_tools"] == ["a", "b"]
    assert len(answer(allowed_tools=[f"t{n}" for n in range(255)])["allowed_tools"]) == 255
    for bad in (None, "a", {"a": 1}, [1], [""], [" a"], ["a\n"], ["x" * 129], [f"t{n}" for n in range(256)]):
        assert "allowed_tools" not in answer(allowed_tools=bad)
    assert "allowed_tools" not in answer() and "allowed_tools" not in answer(allowed_tools=["a"], admin=False)
    assert "allowed_tools" not in answer(allowed_tools=["a"], chosen=False)
    assert answer(allowed_tools="as_before")["allowed_tools"] == "as_before"
    for more in ({"admin": False}, {"chosen": False}):
        assert "allowed_tools" not in answer(allowed_tools="as_before", **more)
