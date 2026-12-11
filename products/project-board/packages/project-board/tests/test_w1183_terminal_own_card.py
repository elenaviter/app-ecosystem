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

PROJECT = "work:project:alpha-abc"
OTHER = "work:project:other-project-abc"


class _Client:
    def __init__(self, name, connected=True):
        self.name, self.connected, self.sent = name, connected, []

    async def action(self, *, object_ref, action, payload):
        self.sent.append((object_ref, action, payload))
        return {"ok": True}


def _call(project_profiles, project_clients, own, *, channel_profiles=None):
    session = SimpleNamespace(project_clients=project_clients, project_profiles=project_profiles,
                              adapter=SimpleNamespace(config=SimpleNamespace(project_id="attendance"),
                                                      own_client=own, client=own))
    supervisor = SimpleNamespace(_sessions={"claude-code-keeper": session})
    # the lookup the stream and the terminal's room share
    supervisor._terminal_live_client = lambda worker, project: ProblemBoardRelaySupervisor._terminal_live_client(
        supervisor, worker, project)
    channel = SimpleNamespace(worker_name="claude-code-keeper",
                              project_profiles=project_profiles if channel_profiles is None else channel_profiles)
    return ProblemBoardRelaySupervisor._terminal_stream_call(supervisor, None, channel)


def test_an_agent_without_a_project_card_streams_on_its_base_card():
    own = _Client("own")
    call = _call({}, {}, own)
    asyncio.run(call(PROJECT, "machine.agent.terminal.screen", {"terminal_id": "t1"}))
    assert own.sent == [(PROJECT, "machine.agent.terminal.screen", {"terminal_id": "t1"})]


def test_a_project_with_its_own_card_uses_that_card_and_never_the_base():
    own, project = _Client("own"), _Client("project")
    call = _call({PROJECT: "profile-p"}, {PROJECT: project}, own)
    asyncio.run(call(PROJECT, "screen", {}))
    assert project.sent and not own.sent


def test_a_project_card_not_connected_refuses_instead_of_using_the_base():
    own = _Client("own")
    call = _call({PROJECT: "profile-p"}, {}, own)
    with pytest.raises(DomainError) as refused:
        asyncio.run(call(PROJECT, "screen", {}))
    assert refused.value.code == "work_agent_terminal_stream_no_socket" and not own.sent
    down = _call({PROJECT: "profile-p"}, {PROJECT: _Client("project", connected=False)}, own)
    with pytest.raises(DomainError):
        asyncio.run(down(PROJECT, "screen", {}))


def test_the_base_card_down_or_no_session_refuses():
    call = _call({}, {}, _Client("own", connected=False))
    with pytest.raises(DomainError):
        asyncio.run(call(OTHER, "screen", {}))
    supervisor = SimpleNamespace(_sessions={})
    supervisor._terminal_live_client = lambda worker, project: ProblemBoardRelaySupervisor._terminal_live_client(
        supervisor, worker, project)
    gone = ProblemBoardRelaySupervisor._terminal_stream_call(
        supervisor, None, SimpleNamespace(worker_name="claude-code-keeper", project_profiles={}))
    with pytest.raises(DomainError):
        asyncio.run(gone(PROJECT, "screen", {}))



def test_the_sessions_own_profiles_decide_not_a_channel_captured_before_a_reopen():
    """The session's clients and profiles are one snapshot (claude-app-eg's review of #1306)."""
    own = _Client("own")
    # The channel still names a project Card the reopened session no longer has: the base Card serves.
    call = _call({}, {}, own, channel_profiles={PROJECT: "project-profile"})
    asyncio.run(call(PROJECT, "machine.agent.terminal.screen", {"terminal_id": "t1"}))
    assert own.sent and own.sent[0][0] == PROJECT
