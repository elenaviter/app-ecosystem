"""W1175: each heartbeat carries how many messages a person typed into the agent's console.

The operator, 6 Dec 2026: "right but this never included how many messages i wrote to the agents in consoles and i
write to them in consoles. others may do other way around." The count is read from the agent's own transcript on its
machine, at most once per interval per session, off the loop; a beat never waits for it.
"""

from __future__ import annotations

import asyncio
import datetime as dt
import logging

from project_board.client import relay
from project_board.client.console_messages import ConsoleMessageCounts
from test_attendance_materializes_project import Board, _fresh_host

NOW = dt.datetime(2026, 12, 6, 15, 0, tzinfo=dt.timezone.utc)


class Clock:
    def __init__(self) -> None:
        self.now = 1000.0

    def __call__(self) -> float:
        return self.now


def _beats(board):
    return [c["payload"] for c in board.calls
            if c["action"] == "worker.heartbeat" and c["payload"].get("project_ref")]


def test_a_rebuilt_adapter_every_poll_counts_once_per_interval_and_each_beat_carries_the_last_count(tmp_path):
    host, identity, field, config = _fresh_host(tmp_path)
    clock = Clock()
    calls = []

    def count(runtime_kind, session_id, *, now):
        calls.append((runtime_kind, session_id, now))
        return {"last_hour": 2, "last_day": 9}

    counts = ConsoleMessageCounts(count=count, clock=clock, now=lambda: NOW)
    board = Board(identity.worker_name)

    async def polls():
        for _ in range(4):
            adapter = relay.ProblemBoardHostRelayAdapter(
                config=config, field=field, client=board, monotonic=clock, console_message_counts=counts)
            await adapter.poll_attendances_once()
            for _ in range(5):
                await asyncio.sleep(0)  # the scheduled count runs
            clock.now += 120  # past the heartbeat wait, inside the 300 s interval

    asyncio.run(polls())

    assert len(calls) == 2, "four polls over 480 s: one count at the start, one after 300 s"
    assert calls[0][:2] == (config.runtime_kind, config.runtime_session_id)
    beats = [b for b in _beats(board) if "console_messages" in b]
    assert beats, "a beat after the first count carries it"
    assert beats[-1]["console_messages"] == {"last_hour": 2, "last_day": 9, "measured_at": "2026-12-06T15:00:00Z"}


def test_no_transcript_sends_nothing_and_is_logged_once(caplog):
    clock = Clock()
    counts = ConsoleMessageCounts(count=lambda kind, session, *, now: None, clock=clock, now=lambda: NOW)

    async def run():
        for _ in range(3):
            task = counts.schedule("claude-code", "s1", worker_name="w1")
            if task:
                await task
            clock.now += 400

    with caplog.at_level(logging.INFO):
        asyncio.run(run())
    assert counts.last("claude-code", "s1") is None, "unknown, never zero"
    assert caplog.text.count("code=work_relay_console_transcript_not_found worker=w1") == 1


def test_a_failed_count_is_logged_with_its_code_and_the_next_one_recovers(caplog):
    clock = Clock()
    answers = [OSError("unreadable"), {"last_hour": 0, "last_day": 3}]

    def count(kind, session, *, now):
        answer = answers.pop(0)
        if isinstance(answer, Exception):
            raise answer
        return answer

    counts = ConsoleMessageCounts(count=count, clock=clock, now=lambda: NOW)

    async def run():
        await counts.schedule("codex", "s2", worker_name="w2")
        clock.now += 301
        await counts.schedule("codex", "s2", worker_name="w2")

    with caplog.at_level(logging.INFO):
        asyncio.run(run())
    assert "outcome=unknown code=work_relay_console_messages_unread worker=w2 error=OSError" in caplog.text
    assert "unreadable" not in caplog.text
    assert "outcome=counted code=console_messages_counted worker=w2" in caplog.text
    assert counts.last("codex", "s2")["last_day"] == 3


def test_a_session_without_an_id_is_never_counted():
    counts = ConsoleMessageCounts(count=lambda *a, **k: {"last_hour": 1, "last_day": 1})

    async def run():
        return counts.schedule("claude-code", "")

    assert asyncio.run(run()) is None


def test_the_counter_runs_on_its_own_thread_never_the_channels_store_thread(tmp_path):
    import threading

    host, identity, field, config = _fresh_host(tmp_path)
    threads = []

    def count(kind, session, *, now):
        threads.append(threading.current_thread().name)
        return {"last_hour": 1, "last_day": 1}

    counts = ConsoleMessageCounts(count=count, now=lambda: NOW)
    board = Board(identity.worker_name)

    async def poll():
        adapter = relay.ProblemBoardHostRelayAdapter(
            config=config, field=field, client=board, console_message_counts=counts)
        await adapter.poll_attendances_once()
        for _ in range(50):
            if threads:
                break
            await asyncio.sleep(0.01)

    try:
        asyncio.run(poll())
    finally:
        counts.close()
    assert threads and all(name.startswith("problem-board-console-messages") for name in threads)


def test_a_count_past_its_budget_is_dropped_logged_once_and_tried_next_interval(caplog):
    import threading

    clock = Clock()
    release = threading.Event()
    calls = []

    def count(kind, session, *, now):
        calls.append(1)
        if len(calls) == 1:
            release.wait(5)
        return {"last_hour": 4, "last_day": 4}

    counts = ConsoleMessageCounts(count=count, clock=clock, now=lambda: NOW, budget_seconds=0.05)

    async def run():
        await counts.schedule("claude-code", "s3", worker_name="w3")
        assert counts.last("claude-code", "s3") is None
        release.set()
        clock.now += 301
        await counts.schedule("claude-code", "s3", worker_name="w3")

    with caplog.at_level(logging.INFO):
        try:
            asyncio.run(run())
        finally:
            counts.close()
    assert caplog.text.count("code=work_relay_console_messages_slow worker=w3") == 1
    assert counts.last("claude-code", "s3")["last_hour"] == 4


def test_the_hours_ride_on_the_beat_as_integers_and_the_heartbeat_accepts_the_field():
    from project_board.contract.operation_shapes import _ACCEPTED_UNDESCRIBED_FIELDS

    clock = Clock()
    counts = ConsoleMessageCounts(count=lambda kind, session, *, now: {
        "last_hour": 1, "last_day": 3, "hours": {"2026-12-06T13": 2, "2026-12-06T14": "1"}}, clock=clock, now=lambda: NOW)

    async def run():
        await counts.schedule("claude-code", "s4", worker_name="w4")

    asyncio.run(run())
    assert counts.last("claude-code", "s4") == {"last_hour": 1, "last_day": 3, "measured_at": "2026-12-06T15:00:00Z",
                                                "hours": {"2026-12-06T13": 2, "2026-12-06T14": 1}}
    assert "console_messages" in _ACCEPTED_UNDESCRIBED_FIELDS["worker.heartbeat"]
