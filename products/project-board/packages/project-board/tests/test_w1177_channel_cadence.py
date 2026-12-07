"""W1177, the relay's idle cost: each channel turns on its own time, not whenever any channel is due or any push lands.

On dev-main (7 Dec 2026, about 17:15Z) the relay used about 28 CPU-seconds a minute with no terminal open, and every
channel turned about every 8 s although each asked for its next poll in 30 s: the cycle turned every channel whenever
it woke, and it woke for the soonest channel's heartbeat and for any push to any session.
"""

from __future__ import annotations

import asyncio

from relay_helpers import (
    Attendance,
    supervisor_with_fake_channels,
    two_channel_host,
)


class _Every30(Attendance):
    """Each channel's turn asks for its next poll in 30 s, as a linked channel's heartbeat does."""

    async def poll(self, worker_name: str) -> dict:
        self.polls[worker_name] = self.polls.get(worker_name, 0) + 1
        return {"worker_name": worker_name, "state": "attending", "next_poll_seconds": 30}


def _rows(result: dict) -> dict[str, dict]:
    return {row["worker_name"]: row for row in result["workers"]}


def test_a_channel_does_not_turn_again_before_its_own_time(tmp_path):
    host, fast, slow = two_channel_host(tmp_path)

    async def scenario():
        attendance = _Every30(slow.worker_name)
        supervisor, _opened = supervisor_with_fake_channels(host, attendance)
        try:
            first = await asyncio.wait_for(supervisor.poll_once(), timeout=2)
            second = await asyncio.wait_for(supervisor.poll_once(), timeout=2)
            third = await asyncio.wait_for(supervisor.poll_once(), timeout=2)
        finally:
            await supervisor.aclose()
        return first, second, third, attendance.polls

    first, second, third, polls = asyncio.run(scenario())
    assert polls == {fast.worker_name: 1, slow.worker_name: 1}, polls   # was one turn per channel per cycle
    for result in (second, third):
        rows = _rows(result)
        assert rows[fast.worker_name]["reason"] == "not_due" and rows[slow.worker_name]["reason"] == "not_due"
        assert 25 <= result["next_poll_seconds"] <= 30          # the cycle sleeps until the soonest channel's own time


def test_a_push_turns_only_the_channel_it_reached_and_local_work_turns_all(tmp_path):
    host, fast, slow = two_channel_host(tmp_path)

    async def scenario():
        attendance = _Every30(slow.worker_name)
        supervisor, _opened = supervisor_with_fake_channels(host, attendance)
        try:
            await asyncio.wait_for(supervisor.poll_once(), timeout=2)
            supervisor._channel_next_at.pop(fast.worker_name, None)   # what a push to the fast channel does
            await asyncio.wait_for(supervisor.poll_once(), timeout=2)
            after_push = dict(attendance.polls)
            supervisor._channel_next_at.clear()                  # local work (an operator action, an agent's send)
            await asyncio.wait_for(supervisor.poll_once(), timeout=2)
            after_local = dict(attendance.polls)
        finally:
            await supervisor.aclose()
        return after_push, after_local

    after_push, after_local = asyncio.run(scenario())
    assert after_push == {fast.worker_name: 2, slow.worker_name: 1}, after_push
    assert after_local == {fast.worker_name: 3, slow.worker_name: 2}, after_local


def test_the_wakeup_marks_due_only_the_channel_whose_session_got_the_push(tmp_path):
    host, fast, slow = two_channel_host(tmp_path)

    async def scenario():
        attendance = _Every30(slow.worker_name)
        supervisor, _opened = supervisor_with_fake_channels(host, attendance)
        try:
            await asyncio.wait_for(supervisor.poll_once(), timeout=2)
            assert set(supervisor._channel_next_at) == {fast.worker_name, slow.worker_name}
            client = supervisor._sessions[fast.worker_name].adapter.client
            pushed = asyncio.get_running_loop().create_future()
            pushed.set_result({"data": {"kind": "control.available", "refs": {}}})

            async def one_push(timeout):
                return await pushed

            client.wait_for_event = one_push
            await asyncio.wait_for(supervisor.wait_for_wakeup(5.0), timeout=3)
            due = set(supervisor._channel_next_at)
        finally:
            await supervisor.aclose()
        return due

    due = asyncio.run(scenario())
    assert due == {slow.worker_name}, "only the pushed channel lost its time; the other keeps it"
