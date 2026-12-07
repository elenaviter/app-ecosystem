"""W1183 fix (the keeper's terminal, 7 Dec 2026, during the operator's film): an agent whose base Card serves the
project (no per-project Card) had no live connection for its terminal. The stream looked for the project in the
session's per-project clients, else compared it with the base session's project id, which is "attendance", so it
never matched and every send refused with work_agent_terminal_stream_no_socket. The stream now chooses as the outbox
does: the project's own Card when it has one (refused while that Card isn't connected), else the base Card."""

from __future__ import annotations

import asyncio
from types import SimpleNamespace

import pytest

from project_board.contract.errors import DomainError
from project_board.client.relay import ProblemBoardRelaySupervisor

QUICKSTART = "work:project:quickstart-works-mttfmgqu"
OTHER = "work:project:other-project-abc"


class _Client:
    def __init__(self, name, connected=True):
        self.name, self.connected, self.sent = name, connected, []

    async def action(self, *, object_ref, action, payload):
        self.sent.append((object_ref, action, payload))
        return {"ok": True}


def _call(project_profiles, project_clients, own):
    session = SimpleNamespace(project_clients=project_clients,
                              adapter=SimpleNamespace(config=SimpleNamespace(project_id="attendance"),
                                                      own_client=own, client=own))
    supervisor = SimpleNamespace(_sessions={"claude-code-keeper": session})
    channel = SimpleNamespace(worker_name="claude-code-keeper", project_profiles=project_profiles)
    return ProblemBoardRelaySupervisor._terminal_stream_call(supervisor, None, channel)


def test_an_agent_without_a_project_card_streams_on_its_base_card():
    own = _Client("own")
    call = _call({}, {}, own)
    asyncio.run(call(QUICKSTART, "machine.agent.terminal.screen", {"terminal_id": "t1"}))
    assert own.sent == [(QUICKSTART, "machine.agent.terminal.screen", {"terminal_id": "t1"})]


def test_a_project_with_its_own_card_uses_that_card_and_never_the_base():
    own, project = _Client("own"), _Client("project")
    call = _call({QUICKSTART: "profile-p"}, {QUICKSTART: project}, own)
    asyncio.run(call(QUICKSTART, "screen", {}))
    assert project.sent and not own.sent


def test_a_project_card_not_connected_refuses_instead_of_using_the_base():
    own = _Client("own")
    call = _call({QUICKSTART: "profile-p"}, {}, own)
    with pytest.raises(DomainError) as refused:
        asyncio.run(call(QUICKSTART, "screen", {}))
    assert refused.value.code == "work_agent_terminal_stream_no_socket" and not own.sent
    down = _call({QUICKSTART: "profile-p"}, {QUICKSTART: _Client("project", connected=False)}, own)
    with pytest.raises(DomainError):
        asyncio.run(down(QUICKSTART, "screen", {}))


def test_the_base_card_down_or_no_session_refuses():
    call = _call({}, {}, _Client("own", connected=False))
    with pytest.raises(DomainError):
        asyncio.run(call(OTHER, "screen", {}))
    supervisor = SimpleNamespace(_sessions={})
    gone = ProblemBoardRelaySupervisor._terminal_stream_call(
        supervisor, None, SimpleNamespace(worker_name="claude-code-keeper", project_profiles={}))
    with pytest.raises(DomainError):
        asyncio.run(gone(QUICKSTART, "screen", {}))
