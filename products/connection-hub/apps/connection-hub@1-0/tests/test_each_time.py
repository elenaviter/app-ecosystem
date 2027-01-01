# SPDX-License-Identifier: MIT
# Copyright (c) 2026 Elena Viter

"""For each tool an owner picks "each time" or "always": what is kept, what goes without asking, and what never does."""

import dataclasses
import json
from types import SimpleNamespace

import pytest

from hub_services import hub_service
from test_project_servers import D1, D2, LIBRARY, LOAN, SCHEMA, accounts_loan, accounts_use, go, loans, refuses, run, world  # noqa: F401

each, platform = hub_service("each_time"), hub_service("platform_loans")
WRONG = accounts_loan.ProjectAccountLoanError
NOTES = "https://notes.example/mcp"
TICKS = {"search": "m1.1", "Add_note": "m1.2"}   # the project's own ticks, each with its mark


def ours(effects=(), sends=(), publishes=()):
    """An account at one of this platform's own servers, with these tools."""
    names = {*dict(effects), *sends, *publishes}
    entry = platform.PlatformEntry(
        connector_id="platform:a:b:c", label="", service="", provider_id="b", account_id="c", incarnation="i", connected=True,
        resource="r", url="u", tools=(), effects=dict(effects),
        needs={name: platform.ToolNeeds(grants=("g",), claims=("c",), sends=name in sends, publishes=name in publishes) for name in names})
    return platform.PlatformConnector("ana", entry)


def theirs(**said):
    """Somebody else's server: for each tool what it says of reading (True, False, None) or "deletes"."""
    return SimpleNamespace(pending_tools=(), tools=tuple(
        SimpleNamespace(name=name, reads=False if one == "deletes" else one, deletes=one == "deletes") for name, one in said.items()))


def record(connector, tools, always):
    allowed = {name: D1 for name in tools}
    return {"tools": allowed, "tools_allowed": allowed, "ways": each.ways_of(connector, allowed, always),
            "without_asking_removed": frozenset()}


OURS = ours({"look": "reads", "write": "changes", "drop": "deletes"}, sends=("mail",), publishes=("post",))
ALL = ("look", "write", "drop", "mail", "post")


def test_the_pick_decides_and_what_sends_or_posts_always_asks():
    none, every = record(OURS, ALL, []), record(OURS, ALL, ["look", "write", "drop"])
    assert [each.must_ask(none, OURS, tool) for tool in ALL] == [True] * 5
    assert [each.must_ask(every, OURS, tool) for tool in ALL] == [False, False, False, True, True]
    # also where a record says "always" at such a tool, however it came there
    forced = record(OURS, ALL, ALL)
    assert each.must_ask(forced, OURS, "mail") and each.must_ask(forced, OURS, "post")
    assert each.always_of(forced, OURS) == ["drop", "look", "write"]


def test_in_a_record_from_before_only_what_sends_posts_or_deletes_asks():
    before = record(OURS, ALL, None)
    assert before["ways"] is None
    assert [each.must_ask(before, OURS, tool) for tool in ALL] == [False, False, True, True, True]
    assert each.always_of(before, OURS) == ["look", "write"]


def test_the_pick_is_bound_to_the_version_of_the_tool():
    loan = record(OURS, ALL, ["look"])
    assert not each.must_ask(loan, OURS, "look")
    loan["tools_allowed"] = {**loan["tools_allowed"], "look": D2}   # as an older version of this app may write it
    assert each.must_ask(loan, OURS, "look") and each.always_of(loan, OURS) == []


@pytest.mark.parametrize("kept", [{}, {"look": {}}, {"look": {"always": True}}, {"look": {"digest": D1, "always": "yes", "said": "reads"}},
                                  {"look": {"digest": D1, "always": True}}, {"look": {"digest": D1, "always": True, "said": "else"}}])
def test_a_pick_that_can_not_be_read_asks(kept):
    assert each.must_ask({**record(OURS, ALL, None), "ways": kept}, OURS, "look")


def test_an_old_outside_write_choice_asks_with_or_without_reading_a_letter():
    outside = theirs(find=True, change=False, silent=None, drop="deletes")
    names = ["change", "drop", "find", "silent"]
    loan = record(outside, names, names)
    asks = {read: [each.must_ask(loan, outside, name, read=read) for name in names] for read in ((), (each.TEXT,), (each.LETTER,))}
    assert all(answer == [True, True, False, True] for answer in asks.values())
    no_choice = {**loan, "ways": None}
    assert each.must_ask(no_choice, outside, "change", read=(each.LETTER,))
    # our own servers say which of their tools send, so the others stay as they were picked
    own = record(OURS, ALL, ["look", "write", "drop"])
    assert [each.must_ask(own, OURS, tool, read=(each.LETTER,)) for tool in ("look", "write", "drop")] == [False] * 3


def test_an_outside_tool_goes_unasked_only_under_the_tick_of_now():
    """Nobody knows whether it sends: without the project's tick "always" can't be picked, with it nobody is asked, whatever was read."""
    outside, names = theirs(find=True, change=False, silent=None, drop="deletes"), ["change", "drop", "silent"]
    marks = {name: "m1.1" for name in names}
    for name in names:
        with pytest.raises(accounts_use.ProjectAccountRefused, match="project_server_always_asks"):
            each.checked_always([name], names, outside, {one: "m1.1" for one in names if one != name})
    assert each.checked_always(names, names, outside, marks) == names and each.checked_always(["find"], ["find"], outside) == ["find"]
    allowed = {name: D1 for name in names}
    loan = {"tools": allowed, "tools_allowed": allowed, "ways": each.ways_of(outside, allowed, names, marks), "without_asking": marks}
    assert not any(each.must_ask(loan, outside, name, read=read) for name in names for read in ((), (each.LETTER,)))
    # taken away, or taken away and set anew: it asks until its owner picks again
    for now in ({}, {name: "m1.2" for name in names}):
        assert all(each.must_ask({**loan, "without_asking": now}, outside, name) for name in names)
    old = {**record(outside, names, names), "without_asking": marks}
    assert not any(each.must_ask(old, outside, name, read=read) for name in names for read in ((), (each.LETTER,)))
    assert each.always_of(old, outside, marks, frozenset()) == names
    assert each.always_of(old, outside, marks) == []
    assert each.always_of(loan, outside, marks) == names
    assert not any(each.must_ask({**loan, "without_asking_removed": frozenset(names)}, outside, name) for name in names)


@pytest.mark.parametrize("tool", ["mail", "post", "post_image", "upload"])
def test_a_builtin_outbound_choice_needs_the_current_tick_and_for_a_legacy_pick_the_history(tool):
    own = ours({"upload": "changes"}, sends=("mail",), publishes=("post", "post_image"))
    for name in ("mail", "post_image"):
        own.entry.needs[name] = dataclasses.replace(own.entry.needs[name], shown_files=("files",), **({"recipients": ("to",)} if name == "mail" else {}))
    own.entry.needs["upload"] = dataclasses.replace(own.entry.needs["upload"], uploads=True)
    assert each.with_tick(own, tool)
    marks, allowed = {tool: "m1.1"}, {tool: D1}

    def asks(ways, ticks=marks, removed=None, read=()):
        loan = {"tools": allowed, "tools_allowed": allowed, "ways": ways,
                "without_asking": ticks, "without_asking_removed": removed}
        return each.must_ask(loan, own, tool, read=read)

    picked = each.ways_of(own, allowed, [tool], marks)
    assert not asks(picked) and not asks(picked, read=(each.LETTER,))
    assert asks(picked, ticks={}) and asks(picked, ticks={tool: "new"})
    before_ticks = each.ways_of(own, allowed, [tool])
    assert not asks(before_ticks, removed=frozenset())
    assert asks(before_ticks, ticks={}, removed=frozenset())
    assert asks(before_ticks, removed=frozenset({tool}))
    assert asks(before_ticks)
    under_an_older_tick = {tool: {**picked[tool], "tick": marks[tool]}}   # an older mark that allowed less
    assert asks(under_an_older_tick, removed=frozenset()) and asks(None, removed=frozenset())


def test_an_admin_hears_which_tools_of_the_added_services_need_a_tick_and_nothing_of_who_uses_them(world):
    async def body():
        world.server.offered["search"]["annotations"] = {"readOnlyHint": True}
        assert (await world.people.read(owner="ben", project_ref=LIBRARY))["added_services"] == []
        world.modes[NOTES] = "own"
        await world.lend(owner="carl", own_agents=True, names=("search",))
        said = await world.people.read(owner="ben", project_ref=LIBRARY)
        assert said["loans"] == [], "another person's own yes isn't shown"
        assert said["added_services"] == [{"service": NOTES, "always_with_tick": ["Add_note"], "deletes": []}]
        world.server.offered["Add_note"]["annotations"] = {"destructiveHint": True}
        await world.add(owner="ben")   # their own account of the same service: one line
        [one] = (await world.people.read(owner="ben", project_ref=LIBRARY))["added_services"]
        assert one == {"service": NOTES, "always_with_tick": ["Add_note"], "deletes": ["Add_note"]}
        await refuses("project_account_owner_or_admin_required", world.people.read(owner="carl", project_ref=LIBRARY))
    go(body())


def test_a_server_that_later_calls_a_tool_harmless_changes_nothing_until_its_owner_picks_anew():
    """The words are in no fingerprint, so the yes stays good while they change."""
    before, now = theirs(tool=False), theirs(tool=True)
    loan = record(before, ["tool"], ["tool"])
    assert each.must_ask(loan, now, "tool", read=(each.LETTER,))
    assert not each.must_ask(record(now, ["tool"], ["tool"]), now, "tool", read=(each.LETTER,))
    assert each.must_ask(record(before, ["tool"], []), now, "tool")


@pytest.mark.parametrize("before, now", [(theirs(tool=True), theirs(tool=None)), (theirs(tool=None), theirs(tool="deletes")),
                                         (theirs(tool=True), theirs()), (ours({"tool": "changes"}), ours({"tool": "deletes"})),
                                         (ours({"tool": "reads"}), ours({"tool": "changes"})), (ours({"tool": "changes"}), ours(sends=("tool",)))])
def test_a_tool_that_does_more_than_when_it_was_picked_asks(before, now):
    tools, marks = {"tool": D1}, {"tool": "present"}
    loan = {"tools": tools, "tools_allowed": tools, "ways": each.ways_of(before, tools, tools, marks), "without_asking": marks}
    assert not each.must_ask(loan, before, "tool") and each.must_ask(loan, now, "tool") and each.always_of(loan, now, marks) == []


def test_what_a_page_hears_of_a_tool():
    assert [each.for_page(OURS, tool) for tool in ALL] == [{"always": True}] * 3 + [{"always": False, "outward": True, "shared": False, "writes_to": "nobody_named"}, {
        "always": False, "always_with_tick": True, "outward": True, "shared": False, "writes_to": "nobody_named"}]
    outside = theirs(find=True, change=False, silent=None, drop="deletes")
    assert [each.for_page(outside, tool) for tool in ("find", "change", "silent", "drop")] == [
        {"always": True}, *[{"always": False, "always_with_tick": True, "outward": True}] * 3]


async def _asked(world, connector, always, names=("search", "Add_note")):
    return await world.people.open(owner="ana", session="s", project_ref=LIBRARY, connector_id=connector.connector_id, always=always,
                                   tools={tool.name: tool.descriptor_digest for tool in connector.tools if tool.name in names})


@pytest.mark.parametrize("always", [[], ["search"], ["search", "Add_note"]])
def test_a_question_with_a_pick_has_the_form_that_is_kept(world, always):
    async def body():
        world.ticks = TICKS
        await world.lend(always=always)
        await _asked(world, world.connector, always)
        [asked] = world.asked.kept["accounts"]
        assert sum(right.startswith("always:") for right in asked["rights"]) == len(always)
        assert (await world.people.question(owner="ana", session="s", name="q"))["server"]["always"] == sorted(always)
    go(body())


def test_a_yes_keeps_the_pick_and_the_page_reads_it_back(world):
    async def body():
        world.ticks = TICKS
        loan = await world.lend(always=["search"])
        assert {name: one["always"] for name, one in loan["ways"].items()} == {"search": True, "Add_note": False}
        assert {name: one["digest"] for name, one in loan["ways"].items()} == loan["tools_allowed"]
        [row] = (await world.people.shared(member="carl", project_ref=LIBRARY))["loans"]
        assert row["always"] == ["search"]
        await _asked(world, world.connector, [])
        assert (await world.people.question(owner="ana", session="s", name="q"))["server"]["always"] == []
        await world.yes()
        [row] = (await world.people.shared(member="carl", project_ref=LIBRARY))["loans"]
        assert row["always"] == []
        # a page from before: no word of a pick in the question, and the record is as one from before
        await _asked(world, world.connector, None)
        assert "always" not in (await world.people.question(owner="ana", session="s", name="q"))["server"]
        await world.yes()
        assert world.records.rows[loan["loan_id"]]["ways"] is None
    go(body())


def test_a_pick_that_can_not_be_is_refused_and_no_question_is_kept(world):
    async def body():
        connector = await world.add()
        for wrong in ("search", {"search": True}, [1], ["gone"]):
            await refuses("project_server_always_invalid", _asked(world, connector, wrong), WRONG)
        await refuses("project_server_always_invalid", _asked(world, connector, ["Add_note"], names=("search",)), WRONG)
        assert world.asked.kept is None
    go(body())
    with pytest.raises(accounts_use.ProjectAccountRefused, match="project_server_always_asks"):
        each.checked_always(["mail"], ALL, OURS)
    with pytest.raises(accounts_use.ProjectAccountRefused, match="project_server_always_asks"):
        each.checked_always(["post"], ALL, OURS)


def test_a_server_that_changes_its_word_between_question_and_yes_gets_no_yes(world):
    async def body():
        world.server.offered["search"]["annotations"] = {"readOnlyHint": True}
        connector = await world.add()
        await _asked(world, connector, ["search"])
        rights = world.asked.kept["accounts"][0]["rights"]
        assert any(one.startswith("always:reads:") for one in rights)
        world.asked.kept["accounts"][0]["rights"] = [one.replace("always:reads:", "always:unsaid:") for one in rights]
        await refuses("project_server_tool_changed", world.people.question(owner="ana", session="s", name="q"))
        await refuses("project_server_tool_changed", world.people.answer(owner="ana", session="s", name="q", allow=True))
        assert not world.records.rows
    go(body())


def test_only_the_owner_picks_and_who_lowers_the_tools_changes_no_pick(world):
    async def body():
        world.ticks = TICKS
        loan = await world.lend(always=["search"])
        await refuses("project_account_not_yours", world.people.open(
            owner="ben", session="s", project_ref=LIBRARY, connector_id=world.connector.connector_id, always=["Add_note"],
            tools=dict(loan["tools_allowed"])))
        kept = json.dumps(loan["ways"])
        await world.people.lower(owner="ben", project_ref=LIBRARY, loan_id=loan["loan_id"], tools=["Add_note"])
        assert json.dumps(world.records.rows[loan["loan_id"]]["ways"]) == kept
        [row] = (await world.people.shared(member="carl", project_ref=LIBRARY))["loans"]
        assert row["always"] == [], "a tool that is off goes nowhere"
    go(body())


WAYS = {"search": {"digest": D1, "always": True, "said": "reads"}}


def test_the_database_keeps_the_pick_beside_the_tools(run):  # noqa: F811
    async def test(records, _where):
        first = await records.allow(project_ref=LIBRARY, tools={"search": D1}, ways=WAYS, **LOAN)
        assert first["ways"] == WAYS and first["tools_allowed"] == {"search": D1}
        lowered = await records.set_tools(project_ref=LIBRARY, loan_id=first["loan_id"], tools={}, changed_by="ben", expected_revision=1)
        assert lowered["ways"] == WAYS
        for wrong in ({}, {"other": WAYS["search"]}, {"search": {**WAYS["search"], "digest": D2}}):
            await refuses("project_server_always_invalid", records.allow(
                project_ref=LIBRARY, tools={"search": D1}, ways=wrong, expected_revision=2, **LOAN), WRONG)
        again = await records.allow(project_ref=LIBRARY, tools={"search": D1}, expected_revision=2, **LOAN)
        assert again["ways"] is None
    run(test)


def test_a_table_from_before_gets_the_column_and_the_version_before_works_on_with_it(run):  # noqa: F811
    """The statements of the version before, as it writes and reads them: it knows nothing of the pick."""
    async def test(records, where):
        async with where["pool"].acquire() as connection:
            await connection.execute(f"ALTER TABLE {records._table} DROP COLUMN ways")
        await records.ensure_schema()
        new = await records.allow(project_ref=LIBRARY, tools={"search": D1}, ways=WAYS, **LOAN)
        async with where["pool"].acquire() as connection:
            await connection.execute(
                f"""INSERT INTO {records._table} (loan_id, application, project_ref, lender_subject, connector_id, incarnation,
                        lender_term, tools_allowed, tools, changed_by) VALUES ('old', 'board', $1, 'ana', 'mcp_2', 'first', 't', $2, $2, 'ana')""",
                LIBRARY, json.dumps({"search": D1}))
            await connection.execute(f"UPDATE {records._table} SET tools_allowed=$2, tools=$2, revision=revision+1 WHERE loan_id=$1",
                                     new["loan_id"], json.dumps({"search": D2, "drop": D1}))
        assert (await records.read(project_ref=LIBRARY, loan_id="old"))["ways"] is None
        after = await records.read(project_ref=LIBRARY, loan_id=new["loan_id"])
        assert all(each.must_ask(after, theirs(search=True, drop=True), tool) for tool in ("search", "drop"))
    run(test)


def test_a_pick_that_ends_is_kept_as_each_time_and_only_for_these_tools(run):
    async def test(records, _where):
        ways = {"search": {"digest": D1, "always": True, "said": "reads"}, "send": {"digest": D1, "always": True, "said": "sends", "tick": "2:t1"}}
        loan = await records.allow(project_ref=LIBRARY, tools={"search": D1, "send": D1}, ways=ways, **LOAN)
        place = {"project_ref": LIBRARY, "loan_id": loan["loan_id"], "tools": ["send"], "changed_by": "ana"}
        await refuses("project_account_revision_conflict", records.each_time_again(**place, expected_revision=loan["revision"] + 1), WRONG)
        now = await records.each_time_again(**place, expected_revision=loan["revision"])
        assert now["ways"] == {"search": ways["search"], "send": {"digest": D1, "always": False, "said": "sends"}}
        assert now["revision"] == loan["revision"] + 1 and now["tools"] == loan["tools"]
        assert await records.read(project_ref=LIBRARY, loan_id=loan["loan_id"]) == now
        await records.end(project_ref=LIBRARY, loan_id=loan["loan_id"], ended_by="ana", reason=accounts_loan.END_LENDER)
        await refuses("project_account_loan_not_found", records.each_time_again(**place, expected_revision=now["revision"]), WRONG)
    run(test)
