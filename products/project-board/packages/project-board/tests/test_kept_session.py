"""The kept governed session (p1, 5 Dec 2026): one MCP session reused across a resident's governed calls."""

from __future__ import annotations

import asyncio
import contextlib
import logging

import pytest

from project_board.client.kept_session import KeptGovernedSession
from project_board.contract.errors import DomainError


class Opener:
    """Records opens and closes, and that each session closes in the task that opened it."""

    def __init__(self, behaviour=None):
        self.opened = 0
        self.closed = 0
        self.wrong_task = 0
        self.calls: list[tuple[int, str]] = []
        self.behaviour = behaviour or (lambda generation, action: {"ok": action})

    def __call__(self):
        outer = self

        @contextlib.asynccontextmanager
        async def session():
            outer.opened += 1
            generation = outer.opened
            entered = asyncio.current_task()

            class Client:
                async def action(self, *, object_ref, action, payload):
                    outer.calls.append((generation, action))
                    await asyncio.sleep(0)
                    return outer.behaviour(generation, action)

            try:
                yield Client()
            finally:
                outer.closed += 1
                if asyncio.current_task() is not entered:
                    outer.wrong_task += 1

        return session()


def run(coro):
    return asyncio.run(coro)


def test_one_session_serves_many_calls_and_several_at_once():
    opener = Opener()

    async def scenario():
        kept = KeptGovernedSession(opener, label="p")
        await kept.action(object_ref="o", action="a", payload={})
        await asyncio.gather(*(kept.action(object_ref="o", action=f"c{i}", payload={}) for i in range(6)))
        await kept.aclose()

    run(scenario())
    assert opener.opened == 1 and opener.closed == 1 and opener.wrong_task == 0
    assert len(opener.calls) == 7


def test_a_board_refusal_keeps_the_session():
    def behaviour(generation, action):
        if action == "refused":
            raise DomainError("work_refused", "No.", status=409)
        return {}

    opener = Opener(behaviour)

    async def scenario():
        kept = KeptGovernedSession(opener)
        with pytest.raises(DomainError):
            await kept.action(object_ref="o", action="refused", payload={})
        await kept.action(object_ref="o", action="next", payload={})
        await kept.aclose()

    run(scenario())
    assert opener.opened == 1


def test_a_transport_failure_drops_the_session_never_resends_and_the_next_call_reopens(caplog):
    caplog.set_level(logging.INFO)

    def behaviour(generation, action):
        if generation == 1 and action == "broken":
            raise ConnectionError("gone")
        return {}

    opener = Opener(behaviour)

    async def scenario():
        kept = KeptGovernedSession(opener, label="prof")
        await kept.action(object_ref="o", action="first", payload={})
        with pytest.raises(ConnectionError):
            await kept.action(object_ref="o", action="broken", payload={})
        await kept.action(object_ref="o", action="after", payload={})
        await kept.aclose()

    run(scenario())
    assert [a for _, a in opener.calls].count("broken") == 1, "a failed call was resent"
    assert opener.calls[-1] == (2, "after") and opener.opened == 2 and opener.closed == 2
    assert opener.wrong_task == 0
    assert "outcome=dropped code=ConnectionError step=call profile=prof" in caplog.text


def test_an_old_session_retires_after_its_calls_in_flight():
    now = [0.0]
    gate: dict[str, asyncio.Event] = {}

    opener = Opener()

    async def slow_call(kept):
        return await kept.action(object_ref="o", action="slow", payload={})

    async def scenario():
        gate["slow"] = asyncio.Event()

        @contextlib.asynccontextmanager
        async def session():
            async with Opener.__call__(opener) as client:
                class Wrapped:
                    async def action(self, *, object_ref, action, payload):
                        if action == "slow":
                            await gate["slow"].wait()
                        return await client.action(object_ref=object_ref, action=action, payload=payload)
                yield Wrapped()

        kept = KeptGovernedSession(session, max_age_seconds=10, clock=lambda: now[0])
        slow = asyncio.ensure_future(slow_call(kept))
        await asyncio.sleep(0.01)
        now[0] = 11.0
        await kept.action(object_ref="o", action="fresh", payload={})
        assert opener.opened == 2 and opener.closed == 0, "the retired session closed under a call in flight"
        gate["slow"].set()
        await slow
        await asyncio.sleep(0.01)
        assert opener.closed == 1
        await kept.aclose()

    run(scenario())
    assert opener.closed == 2 and opener.wrong_task == 0


def test_a_failed_open_is_reported_and_retried_on_the_next_call(caplog):
    attempts = {"n": 0}

    def opener():
        attempts["n"] += 1

        @contextlib.asynccontextmanager
        async def session():
            if attempts["n"] == 1:
                raise DomainError("connection_hub_unreachable", "No hub.", status=503)

            class Client:
                async def action(self, **_):
                    return {"ok": True}

            yield Client()

        return session()

    async def scenario():
        kept = KeptGovernedSession(opener, label="prof")
        with pytest.raises(DomainError):
            await kept.action(object_ref="o", action="a", payload={})
        assert await kept.action(object_ref="o", action="a", payload={}) == {"ok": True}
        await kept.aclose()

    run(scenario())
    assert attempts["n"] == 2
    assert "outcome=failed code=connection_hub_unreachable step=open profile=prof" in caplog.text


def test_a_closed_session_refuses_with_a_code():
    async def scenario():
        kept = KeptGovernedSession(Opener())
        await kept.aclose()
        with pytest.raises(DomainError) as refused:
            await kept.action(object_ref="o", action="a", payload={})
        return refused.value.code

    assert run(scenario()) == "work_session_closed"


def test_a_timed_out_call_drops_the_session_so_a_stall_costs_one_answer(caplog):
    """claude-e-main's review: the resident's own time limit cancels a stalled call; the next call must not reuse the
    stalled session (before the kept session, a stall cost one answer, not every answer for 5 minutes)."""

    caplog.set_level(logging.INFO)
    stall = asyncio.Event()

    def behaviour(generation, action):
        return {"generation": generation}

    opener = Opener(behaviour)

    def stalling():
        cm = opener()

        @contextlib.asynccontextmanager
        async def session():
            async with cm as client:
                class Stalling:
                    async def action(self, *, object_ref, action, payload):
                        if action == "stalls":
                            await stall.wait()
                        return await client.action(object_ref=object_ref, action=action, payload=payload)
                yield Stalling()

        return session()

    async def scenario():
        kept = KeptGovernedSession(stalling, label="prof")
        with pytest.raises(asyncio.TimeoutError):
            await asyncio.wait_for(kept.action(object_ref="o", action="stalls", payload={}), 0.05)
        answer = await kept.action(object_ref="o", action="after", payload={})
        await asyncio.sleep(0.01)
        closed_before_close = opener.closed
        await kept.aclose()
        return answer, closed_before_close

    answer, closed_before_close = run(scenario())
    assert answer == {"generation": 2} and opener.opened == 2
    assert closed_before_close == 1, "the stalled session was not closed"
    assert opener.wrong_task == 0
    assert "outcome=dropped code=cancelled step=call profile=prof" in caplog.text
