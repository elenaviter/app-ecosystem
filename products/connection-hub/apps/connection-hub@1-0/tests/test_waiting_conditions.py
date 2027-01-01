# SPDX-License-Identifier: MIT
# Copyright (c) 2026 Elena Viter

"""A call that waits for the account's owner, as an agent and its owner meet it: once, exactly as shown, by nobody else.

``Hall`` is the only place that knows how the parts are called.
"""

import asyncio
from dataclasses import replace
from types import SimpleNamespace

import pytest

from test_always_at_an_added_service import Counting
from test_project_servers import accounts_use, run  # noqa: F401
from waiting_hall import Hall

ARGUMENTS = {"text": "The shelves are ready."}


@pytest.fixture
def hall(run, tmp_path):  # noqa: F811
    """Ana's server and its hourly counters; the agent is owner-1's."""
    def start(test, **more):
        async def body(_records, where):
            world = Counting(tmp_path)
            world.ticks = {}
            made = Hall(world, where, **more)
            await made.open()
            await test(made)
        run(body)
    return start


def test_a_yes_lets_exactly_one_call_through(hall):
    async def test(h):
        waiting = await h.call("Add_note", ARGUMENTS)
        assert waiting["reason"] == "project_waits_for_owner" and h.sent == []
        assert (await h.call("Add_note", ARGUMENTS))["waiting"]["id"] == waiting["waiting"]["id"], "the same call is one question"
        name = waiting["waiting"]["id"]
        assert (await h.call("Add_note", ARGUMENTS, name))["reason"] and h.sent == [], "nobody has answered yet"
        assert (await h.approve(name, ARGUMENTS))["state"] == "approved" and h.sent == [], "the yes itself sends nothing"
        done = await h.call("Add_note", ARGUMENTS, name)
        assert "reason" not in done and h.sent == [("Add_note", ARGUMENTS)]
        assert (await h.call("Add_note", ARGUMENTS, name))["reason"] and len(h.sent) == 1
        assert await h.state(name) == "sent"
    hall(test)


def test_two_servers_that_use_the_same_yes_at_once_make_one_call(hall):
    async def test(h):
        name = await h.waits("Add_note", ARGUMENTS)
        await h.approve(name, ARGUMENTS)
        other = h.another_server()
        both = await asyncio.gather(*(one.call("Add_note", ARGUMENTS, name) for one in (h, other, h, other)))
        assert len(h.sent) == 1 and sum("reason" not in one for one in both) == 1
    hall(test)


def test_a_yes_counts_only_for_the_values_that_were_shown(hall):
    async def test(h):
        name = await h.waits("Add_note", ARGUMENTS)
        for other in ({"text": "The shelves are ready"}, {**ARGUMENTS, "more": 1}, {}):
            assert (await h.approve(name, other)).get("state") == "changed", "the machine shows something else than was asked"
        await h.approve(name, ARGUMENTS)
        for other in ({"text": "Send the keys to ben."}, {**ARGUMENTS, "more": 1}):
            assert (await h.call("Add_note", other, name))["reason"]
        assert (await h.call("search", ARGUMENTS, name))["reason"], "it is a yes for another tool"
        assert h.sent == [] and await h.state(name) == "approved"
    hall(test)


def test_another_agent_of_the_same_person_can_not_use_the_yes(hall):
    async def test(h):
        name = await h.waits("Add_note", ARGUMENTS)
        await h.approve(name, ARGUMENTS)
        h.world.given_to = {"kdcube_machine_id": "m1", "kdcube_agent_session_id": "s2"}
        assert (await h.call("Add_note", ARGUMENTS, name))["reason"] and h.sent == []
        assert await h.state(name) is None, "nor does it hear that there is such a question"
    hall(test)


def test_an_agent_without_machine_or_session_never_waits(hall):
    async def test(h):
        h.world.given_to = {}
        answer = await h.call("Add_note", ARGUMENTS)
        assert answer["reason"] != "project_waits_for_owner" and h.sent == [] and await h.rows() == 0
    hall(test)


def test_a_program_that_can_not_keep_the_values_is_refused_and_nothing_is_kept(hall):
    async def test(h):
        once = await h.call("Add_note", ARGUMENTS, keeps=False)
        assert once["reason"] == "project_needs_newer_pb"
        assert h.sent == [] and await h.rows() == 0
        assert not h.world.unasked and not h.world.all

        assert "reason" not in await h.call("search", ARGUMENTS, keeps=False)
        assert h.sent == [("search", ARGUMENTS)] and await h.rows() == 0
    hall(test)


def test_only_the_owner_sees_and_answers(hall):
    async def test(h):
        name = await h.waits("Add_note", ARGUMENTS)
        assert [one["id"] for one in await h.waiting("ana")] == [name]
        listed = repr(await h.waiting("ana"))
        assert ARGUMENTS["text"] not in listed and await h.checksum_of(name) not in listed
        for other in ("ben", "carl", "owner-1"):
            assert await h.waiting(other) == []
            assert (await h.approve(name, ARGUMENTS, who=other)).get("state") != "approved"
        assert (await h.call("Add_note", ARGUMENTS, name))["reason"] and h.sent == []
    hall(test)


def test_a_no_is_not_asked_again_and_does_not_need_the_values(hall):
    async def test(h):
        name = await h.waits("Add_note", ARGUMENTS)
        assert (await h.deny(name))["state"] == "denied"
        assert (await h.call("Add_note", ARGUMENTS, name))["reason"]
        again = await h.call("Add_note", ARGUMENTS)
        assert again["reason"] == "project_owner_said_no" and h.sent == []
        assert (await h.approve(name, ARGUMENTS)).get("state") != "approved", "a no stays one"
    hall(test)


@pytest.mark.parametrize("late", [False, True], ids=["before", "between_list_and_call"])
@pytest.mark.parametrize("change", ["tool_off", "record_ended", "owner_no_longer", "tool_changed", "agent_off"])
def test_all_is_checked_again_when_the_yes_is_used(hall, change, late):
    async def test(h):
        name = await h.waits("Add_note", ARGUMENTS)
        await h.approve(name, ARGUMENTS)

        def happens():
            tools = h.loan["tools"]
            if change == "tool_off":
                h.loan["tools"] = {"search": tools["search"]}
            elif change == "record_ended":
                h.loan["ended_at"] = "now"
            elif change == "owner_no_longer":
                h.world.role = accounts_use.LenderRole(False, "term-1")
            elif change == "tool_changed":
                h.loan["tools"] = {**tools, "Add_note": "0" * 64}
            else:
                h.world.switch = "off"
        if not late:
            happens()
        assert (await h.call("Add_note", ARGUMENTS, name, meanwhile=happens if late else None))["reason"] and h.sent == []
        async with h.rows_of._pool.acquire() as connection:
            assert await connection.fetchval(f"SELECT state FROM {h.rows_of._table}") == "approved", "refused before the yes is used"
    hall(test)


def test_without_its_line_in_the_record_of_calls_nothing_goes_out_and_the_yes_is_not_lost(hall):
    async def test(h):
        name = await h.waits("Add_note", ARGUMENTS)
        await h.approve(name, ARGUMENTS)
        h.world.trace_down = True
        assert (await h.call("Add_note", ARGUMENTS, name))["reason"] and h.sent == []
        h.world.trace_down = False
        assert "reason" not in await h.call("Add_note", ARGUMENTS, name) and len(h.sent) == 1
    hall(test)


def test_an_answer_that_is_lost_is_unknown_and_the_call_is_never_made_again(hall):
    async def test(h):
        name = await h.waits("Add_note", ARGUMENTS)
        await h.approve(name, ARGUMENTS)
        h.world.server.answer = ConnectionError("gone")
        await h.call("Add_note", ARGUMENTS, name)
        assert len(h.sent) == 1 and await h.state(name) == "unknown"
        h.world.server.answer = {"found": 2}
        assert (await h.call("Add_note", ARGUMENTS, name))["reason"] and len(h.sent) == 1
    hall(test)


def test_a_server_that_ends_between_the_yes_and_the_answer_leaves_unknown(hall):
    async def test(h):
        name = await h.waits("Add_note", ARGUMENTS)
        await h.approve(name, ARGUMENTS)
        await h.set_row(name, state="sending", minutes_ago=0)
        assert await h.state(name) == "sending"
        await h.set_row(name, state="sending", minutes_ago=30)
        assert await h.state(name) == "unknown"
        assert (await h.call("Add_note", ARGUMENTS, name))["reason"] and h.sent == []
        assert (await h.approve(name, ARGUMENTS)).get("state") != "approved"
    hall(test)


@pytest.mark.parametrize("state, minutes", [("approved", 11), ("waiting", 24 * 60 + 1)])
def test_a_yes_and_a_question_end_by_themselves(hall, state, minutes):
    async def test(h):
        name = await h.waits("Add_note", ARGUMENTS)
        await h.set_row(name, state=state, minutes_ago=minutes)
        assert await h.state(name) == "over"
        assert (await h.approve(name, ARGUMENTS)).get("state") != "approved"
        assert (await h.call("Add_note", ARGUMENTS, name))["reason"] and h.sent == []
    hall(test)


def test_too_many_questions_are_refused_before_anything_is_kept(hall):
    async def test(h):
        for number in range(5):
            await h.waits("Add_note", {"text": f"Note {number}"})
        assert (await h.call("Add_note", {"text": "One more"}))["reason"] == "project_too_many_waiting" and await h.rows() == 5
        for session in range(2, 5):
            h.world.given_to = {"kdcube_machine_id": "m1", "kdcube_agent_session_id": f"s{session}"}
            for number in range(5):
                await h.waits("Add_note", {"text": f"Note {number}"})
        h.world.given_to = {"kdcube_machine_id": "m1", "kdcube_agent_session_id": "s9"}
        assert (await h.call("Add_note", {"text": "One more"}))["reason"] == "project_too_many_waiting" and await h.rows() == 20
    hall(test)


def test_questions_that_come_at_once_stay_within_the_limit(hall):
    async def test(h):
        other = h.another_server()
        answers = await asyncio.gather(*((h, other)[number % 2].call("Add_note", {"text": f"Note {number}"}) for number in range(12)))
        assert sum(one["reason"] == "project_waits_for_owner" for one in answers) == 5 == await h.rows()
    hall(test)


def test_what_no_window_can_show_never_waits(hall):
    async def test(h):
        answer = await h.call("Add_note", {"text": "Hello\u200b"})
        assert answer["reason"] == "project_call_can_not_be_shown" and await h.rows() == 0 and h.sent == []
    hall(test)


@pytest.mark.parametrize("permitted", [False, True], ids=["without_tick", "with_tick"])
def test_a_legacy_always_after_a_letter_takes_a_place_in_the_hour(hall, permitted):
    async def test(h):
        if not permitted:
            h.world.readers.add("session:m1:s1")
            await h.waits("Add_note", ARGUMENTS)
            assert h.sent == [] and await h.rows() == 1
            assert h.world.unasked == h.world.all == []
            return

        h.world.ticks = {"Add_note": "m1"}
        assert "reason" not in await h.call("Add_note", ARGUMENTS)
        h.world.readers.add("session:m1:s1")
        assert "reason" not in await h.call("Add_note", ARGUMENTS)

        assert h.sent == [("Add_note", ARGUMENTS)] * 2 and await h.rows() == 0
        assert len(h.world.unasked) == len(h.world.all) == 2
        assert h.world.limits == h.world.most

        over = await h.call("Add_note", ARGUMENTS)
        assert over["reason"] == "project_mail_limit_reached"
        assert len(h.sent) == 2 and len(h.world.all) == 2 and await h.rows() == 0
    hall(test, always=("Add_note",))


def test_a_legacy_always_for_reading_still_runs_after_a_letter_without_a_tick(hall):
    async def test(h):
        h.loan["ways"]["search"]["said"] = "reads"
        h.world.readers.add("session:m1:s1")
        assert h.world.ticks == {}
        answer = await h.call("search", ARGUMENTS)
        assert "reason" not in answer, answer
        assert h.sent == [("search", ARGUMENTS)] and await h.rows() == 0
    hall(test, always=("search",))


def test_a_withdrawn_legacy_always_waits_after_a_letter_and_sends_only_after_yes(hall):
    async def test(h):
        h.world.role = replace(h.world.role, removed_ticks=frozenset({"Add_note"}))
        h.world.readers.add("session:m1:s1")

        name = await h.waits("Add_note", ARGUMENTS)
        assert h.sent == [] and not h.world.unasked and not h.world.all
        assert [call["has_read"] for call in await h.waiting("ana")] == [True]
        assert (await h.approve(name, ARGUMENTS))["state"] == "approved"
        assert h.sent == []

        assert "reason" not in await h.call("Add_note", ARGUMENTS, name)
        assert h.sent == [("Add_note", ARGUMENTS)]
        assert not h.world.unasked
    hall(test, always=("Add_note",))


def test_who_waits_hears_of_each_step_and_never_of_the_words(hall):
    async def test(h):
        name = await h.waits("Add_note", ARGUMENTS)
        await h.approve(name, ARGUMENTS)
        await h.call("Add_note", ARGUMENTS, name)
        await h.settled()
        assert h.heard == [(name, "waiting"), (name, "approved"), (name, "sent")]
    hall(test)


def test_what_the_service_refuses_is_failed_and_needs_a_new_yes(hall):
    async def test(h):
        name = await h.waits("Add_note", ARGUMENTS)
        await h.approve(name, ARGUMENTS)
        h.world.server.answer = {"isError": True, "content": [{"type": "text", "text": "no room"}]}
        await h.call("Add_note", ARGUMENTS, name)
        assert await h.state(name) == "failed" and (await h.call("Add_note", ARGUMENTS, name))["reason"] and len(h.sent) == 1
        assert await h.waits("Add_note", ARGUMENTS) != name
    hall(test)


def test_a_service_that_takes_too_long_is_unknown(hall):
    async def test(h):
        name = await h.waits("Add_note", ARGUMENTS)
        await h.approve(name, ARGUMENTS)
        h.world.server.wait = 5.0
        assert (await h.call("Add_note", ARGUMENTS, name))["reason"] == "project_server_too_slow"
        assert await h.state(name) == "unknown" and len(h.sent) == 1
    hall(test)


def test_a_call_with_an_id_that_is_none_goes_nowhere_not_even_under_always(hall):
    async def test(h):
        for name in ("w_" + "x" * 43, "x", "w_'; DROP"):
            assert (await h.call("search", ARGUMENTS, name))["reason"] and h.sent == []
    hall(test)


def _switch(h, change):
    """Something an owner or admin does while a call waits, and how it is taken back."""
    tools, was = h.loan["tools"], (h.world.role, h.world.switch)
    if change == "tool_off":
        h.loan["tools"] = {"search": tools["search"]}
    elif change == "record_ended":
        h.loan["ended_at"] = "now"
    elif change == "owner_no_longer":
        h.world.role = accounts_use.LenderRole(False, "term-1")
    elif change == "tool_changed":
        h.loan["tools"] = {**tools, "Add_note": "0" * 64}
    else:
        h.world.switch = "off"

    def back():
        h.loan["tools"], h.loan["ended_at"] = tools, None
        h.world.role, h.world.switch = was
    return back


@pytest.mark.parametrize("change", ["tool_off", "record_ended", "owner_no_longer", "tool_changed", "agent_off"])
def test_a_yes_to_what_is_switched_off_is_none_and_never_counts_later(hall, change):
    async def test(h):
        name = await h.waits("Add_note", ARGUMENTS)
        mark = (await h.people.look(owner="ana", name=name, arguments=ARGUMENTS))["mark"]
        back = _switch(h, change)
        h.heard.clear()
        seen = await h.people.look(owner="ana", name=name, arguments=ARGUMENTS)
        assert seen["off"] is True and seen["same"] is False and seen["mark"] == ""
        assert [one["id"] for one in await h.waiting("ana")] == [name] and h.heard == [], "a look changes nothing"
        said = await h.people.answer(owner="ana", name=name, answer="approve", mark=mark, arguments=ARGUMENTS)
        assert said == {"ok": True, "state": "off"} and h.heard == [(name, "over")] and await h.waiting("ana") == []
        back()
        assert (await h.call("Add_note", ARGUMENTS, name))["reason"] and h.sent == [], "switched on again: the old yes is none"
        assert await h.waits("Add_note", ARGUMENTS) != name, "and the same call can be asked anew at once"
    hall(test)


def test_switched_on_again_before_an_answer_it_counts_as_before(hall):
    async def test(h):
        name = await h.waits("Add_note", ARGUMENTS)
        back = _switch(h, "tool_off")
        assert (await h.people.look(owner="ana", name=name, arguments=ARGUMENTS))["off"] is True
        back()
        seen = await h.people.look(owner="ana", name=name, arguments=ARGUMENTS)
        assert "off" not in seen and seen["same"] is True
        assert (await h.approve(name, ARGUMENTS))["state"] == "approved"
        assert "reason" not in await h.call("Add_note", ARGUMENTS, name) and len(h.sent) == 1
    hall(test)


def test_a_no_needs_no_look_at_what_is_switched_off(hall):
    async def test(h):
        name = await h.waits("Add_note", ARGUMENTS)
        _switch(h, "tool_off")
        assert (await h.deny(name))["state"] == "denied"
    hall(test)


def test_without_an_answer_whether_it_is_off_the_call_goes_on_waiting(hall):
    async def test(h):
        name = await h.waits("Add_note", ARGUMENTS)
        mark = (await h.people.look(owner="ana", name=name, arguments=ARGUMENTS))["mark"]
        door = h.world.door

        def away():
            made = door()

            async def gone(**_):
                raise RuntimeError("no database")
            made._loans = SimpleNamespace(read=gone)
            return made
        h.world.door = away
        for ask in (lambda: h.people.look(owner="ana", name=name, arguments=ARGUMENTS),
                    lambda: h.people.answer(owner="ana", name=name, answer="approve", mark=mark, arguments=ARGUMENTS)):
            with pytest.raises(accounts_use.ProjectAccountRefused) as refusal:
                await ask()
            assert refusal.value.retryable
        h.world.door = door
        assert [one["id"] for one in await h.waiting("ana")] == [name]
        assert (await h.approve(name, ARGUMENTS))["state"] == "approved"
    hall(test)


def test_while_somebody_rests_the_call_goes_on_waiting(hall):
    """A rest ends by itself, so it is no "off": the page hears until when, and the question is kept."""
    async def test(h):
        name = await h.waits("Add_note", ARGUMENTS)
        mark = (await h.people.look(owner="ana", name=name, arguments=ARGUMENTS))["mark"]
        awake, until = h.world.role, "2027-01-03T00:00:00Z"
        h.world.role = replace(awake, paused_until=until)
        for ask in (lambda: h.people.look(owner="ana", name=name, arguments=ARGUMENTS),
                    lambda: h.people.answer(owner="ana", name=name, answer="approve", mark=mark, arguments=ARGUMENTS)):
            with pytest.raises(accounts_use.ProjectAccountRefused) as refusal:
                await ask()
            assert (refusal.value.reason, refusal.value.paused_until) == ("project_account_paused", until)
        h.world.role = awake
        assert [one["id"] for one in await h.waiting("ana")] == [name]
        assert (await h.approve(name, ARGUMENTS))["state"] == "approved"
    hall(test)


def test_the_question_of_a_suspended_agent_waits_until_it_is_restored_and_can_be_denied(hall):
    """An "off" would end it at the first press of Approve, and the agent would have to ask anew."""
    async def test(h):
        name, other = await h.waits("Add_note", ARGUMENTS), await h.waits("Add_note", {**ARGUMENTS, "text": "another"})
        mark = (await h.people.look(owner="ana", name=name, arguments=ARGUMENTS))["mark"]
        active = h.world.role
        h.world.role = replace(active, agent_suspended=True)
        for ask in (lambda: h.people.look(owner="ana", name=name, arguments=ARGUMENTS),
                    lambda: h.people.answer(owner="ana", name=name, answer="approve", mark=mark, arguments=ARGUMENTS)):
            with pytest.raises(accounts_use.ProjectAccountRefused, match="agent_suspended"):
                await ask()
        assert (await h.people.answer(owner="ana", name=other, answer="deny", mark="", arguments=None))["state"] == "denied"
        h.world.role = active
        assert [one["id"] for one in await h.waiting("ana")] == [name]
        assert (await h.approve(name, ARGUMENTS))["state"] == "approved"
    hall(test)


@pytest.mark.parametrize("read", [frozenset({"letter"}), frozenset({"letter", "text"}), frozenset({"text"}), frozenset()])
@pytest.mark.parametrize("permitted", [False, True], ids=["without_tick", "with_tick"])
def test_an_outside_tool_with_legacy_always_is_counted_whatever_was_read(hall, read, permitted):
    async def test(h):
        if "letter" in read:
            h.world.readers.add("session:m1:s1")
        if "text" in read:
            h.world.texts.add("session:m1:s1")
        if not permitted:
            await h.waits("Add_note", ARGUMENTS)
            assert h.sent == [] and await h.rows() == 1
            assert h.world.unasked == h.world.all == []
            return

        h.world.ticks = {"Add_note": "m1"}
        answer = await h.call("Add_note", ARGUMENTS)
        assert "reason" not in answer, answer
        assert h.sent == [("Add_note", ARGUMENTS)] and await h.rows() == 0
        assert len(h.world.unasked) == len(h.world.all) == 1
    hall(test, always=("Add_note",))
