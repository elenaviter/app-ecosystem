"""W1177: a terminal belongs to the agent, not to one project (the operator's live test, 7 Dec 2026 11:00Z).

Opening claude-app-eg's terminal from Quickstart was refused on dev-main with work_agent_terminal_wrong_project, and the
page showed "The agent's machine didn't answer": claude-app-eg attends more than one project, and the relay compared the
push's project with its channel's first project only.
"""

from __future__ import annotations

import asyncio
from types import SimpleNamespace

from project_board.client import machine_terminal as mt
from project_board.client import relay
from test_w1183_machine_terminal import TID, push

OWN, FURTHER, ELSEWHERE = "work:project:p1", "work:project:quickstart", "work:project:not-attended"


def _adapter(attended):
    adapter = relay.ProblemBoardHostRelayAdapter.__new__(relay.ProblemBoardHostRelayAdapter)
    adapter.config = SimpleNamespace(worker_name="claude-w1183", project_id="p1")
    adapter._attendance_cache = {"items": [{"project_ref": ref} for ref in attended]}
    seen = []
    adapter.terminal_input = lambda worker, project, event: seen.append(project) or True
    return adapter, seen


def _event(project_ref):
    return _with_project(push("open", 1, worker_name="claude-w1183"), project_ref)   # the push's data.refs


def _with_project(event, project_ref):
    def walk(value):
        if isinstance(value, dict):
            return {k: (project_ref if k == "project_ref" else walk(v)) for k, v in value.items()}
        return value
    return walk(event)


def test_a_push_for_a_further_project_the_agent_attends_goes_through_for_that_project():
    adapter, seen = _adapter([OWN, FURTHER])
    assert adapter._on_terminal_input(_event(FURTHER)) is True
    assert seen == [FURTHER]
    assert mt.pushed_project(_event(FURTHER)) == FURTHER


def test_a_push_for_its_own_project_is_unchanged_and_one_for_a_project_it_doesnt_attend_stays_its_own():
    adapter, seen = _adapter([OWN, FURTHER])
    adapter._on_terminal_input(_event(OWN))
    adapter._on_terminal_input(_event(ELSEWHERE))
    assert seen == [OWN, OWN]          # the terminal host then refuses ELSEWHERE as the wrong project


def test_a_push_for_a_project_the_agent_doesnt_attend_is_refused_and_said_to_the_board():
    told = []

    async def publish(project_ref, action, payload):
        told.append((project_ref, action, dict(payload)))

    host = mt.TerminalHost(SimpleNamespace(field_root="/nonexistent", allowed_roots=[], workers=[]),
                           lambda name: publish if name == "claude-w1183" else None)

    async def go():
        assert host.on_input("claude-w1183", OWN, _event(ELSEWHERE)) is True
        await asyncio.sleep(0.05)
        await host.aclose()

    asyncio.run(go())
    assert told == [(ELSEWHERE, mt.SCREEN_ACTION,
                     {"terminal_id": TID, "state": "refused", "code": "work_agent_terminal_wrong_project"})]
