"""A slow heartbeat answer never delays the next heartbeat; a slow turn names the stage inside the poll.

Field, 4 Dec 2026: on a busy board the worker.heartbeat call took 5-60 s (three workers on one machine finished theirs
at the same millisecond after 11.4 s). The next heartbeat was timed from when the answer ARRIVED, so the board saw
the interval plus that latency between heartbeats and showed a live machine as "not connected". The slow-turn
warning said only stage=attendance.poll, the stage that encloses all the others.
"""

from __future__ import annotations

import asyncio

from project_board.client import relay
from project_board.client.relay_trace import RelayActivityTrace


def _adapter(now):
    adapter = relay.ProblemBoardHostRelayAdapter.__new__(relay.ProblemBoardHostRelayAdapter)
    adapter._heartbeat_sent_at = {}  # noqa: SLF001
    adapter._monotonic = lambda: now[0]  # noqa: SLF001
    return adapter


def test_the_next_heartbeat_is_timed_from_when_the_last_one_started():
    now = [1000.0]
    adapter = _adapter(now)
    started = now[0]
    now[0] += 14.9                                   # the board answered after 14.9 s
    adapter._record_project_heartbeat("work:project:p", started_at=started)  # noqa: SLF001
    now[0] = started + 30.0
    wait = adapter._project_heartbeat_wait(project_ref="work:project:p", sessions=(), interval_seconds=30)  # noqa: SLF001
    assert wait == 0.0, "due one interval after it started, not one interval after the slow answer"


def test_without_a_start_the_answer_time_still_counts():
    now = [50.0]
    adapter = _adapter(now)
    adapter._record_project_heartbeat("work:project:p")  # noqa: SLF001
    assert adapter._project_heartbeat_wait(project_ref="work:project:p", sessions=(), interval_seconds=30) == 30.0  # noqa: SLF001


def test_the_slow_stage_named_is_the_one_inside_the_poll():
    now = [100.0]
    trace = RelayActivityTrace(monotonic=lambda: now[0], wall_clock=lambda: now[0])

    async def turn():
        state = trace.begin_turn("worker-a")
        try:
            with trace.stage("attendance.poll", channel="worker-a", operation="attendance.reconcile"):
                now[0] += 0.5
                with trace.stage("attendance.heartbeat", channel="worker-a", operation="worker.heartbeat"):
                    now[0] += 11.4
                now[0] += 0.3
            return (trace.slowest_turn_stage(enclosing=frozenset({"attendance.poll"})),
                    trace.slowest_turn_stage())
        finally:
            trace.end_turn(state, "succeeded")

    inner, plain = asyncio.run(turn())
    assert inner[0] == "attendance.heartbeat" and round(inner[1], 1) == 11.4
    assert plain[0] == "attendance.poll", "without enclosing, the old answer stays"
