"""W1177, the missing Stop, the relay half: every agent heartbeat carries this relay's durable record of the running
session it started (``board_start``: ``{session_name, started_at}``, or ``{}``), so the board shows Stop even when a
Resume's report could not be sent. It is reported only while that session runs, with Stop's own identity checks, so an
agent that ended outside the board shows Resume (claude-app-eg's review of #1303). The board half reads it before the
request history (kdcube/applications #1943)."""

from __future__ import annotations

import asyncio
import inspect
import json
from pathlib import Path
from types import SimpleNamespace

from project_board.client import machine_agents, relay


class _Tmux:
    """tmux's answer per session id: (name, created epoch), or absent when the session is gone."""

    def __init__(self, sessions: dict):
        self.sessions, self.asked, self.dead = sessions, [], set()

    def name_and_created(self, session_id):
        self.asked.append(session_id)
        return self.sessions.get(session_id)

    def dead_session(self, session_id):
        return session_id if session_id in self.dead else ""


def _record(tmp_path: Path, rows: dict) -> Path:
    path = tmp_path / "machine-agents.json"
    path.write_text(json.dumps(rows), encoding="utf-8")
    return path


ROW = {"session_id": "$3", "name": "agent-a@mac", "program": "claude", "started_at": "2026-12-07T16:14:50Z"}


def test_a_running_session_this_relay_started_is_sent_with_its_time(tmp_path):
    path = _record(tmp_path, {"claude-code-a": ROW})
    value = machine_agents.board_start(path, "claude-code-a", tmux=_Tmux({"$3": ("agent-a@mac", 1765124090)}))
    assert value == {"session_name": "agent-a@mac", "started_at": "2026-12-07T16:14:50Z"}


def test_a_session_that_ended_outside_the_board_is_not_sent(tmp_path):
    path = _record(tmp_path, {"claude-code-a": ROW})
    assert machine_agents.board_start(path, "claude-code-a", tmux=_Tmux({})) == {}            # exited, crashed
    reused = _Tmux({"$3": ("someone-elses-session", 1765124090)})                              # id reused after a reboot
    assert machine_agents.board_start(path, "claude-code-a", tmux=reused) == {}


def test_no_record_or_a_bad_one_is_an_empty_object_and_asks_tmux_nothing(tmp_path):
    tmux = _Tmux({"$3": ("agent-a@mac", 1)})
    path = _record(tmp_path, {"claude-code-a": ROW, "claude-code-b": {"name": "two\nlines", "session_id": "$4"},
                              "claude-code-c": {"name": "x" * 129, "session_id": "$5"},
                              "claude-code-d": {"name": "agent-d@mac", "session_id": "not-an-id"}})
    for name in ("claude-code-other", "claude-code-b", "claude-code-c", "claude-code-d"):
        assert machine_agents.board_start(path, name, tmux=tmux) == {}, name
    assert machine_agents.board_start(tmp_path / "absent.json", "claude-code-a", tmux=tmux) == {}
    assert tmux.asked == []


def test_a_run_started_agent_is_found_by_its_folder_and_an_old_record_takes_tmuxs_own_start(tmp_path):
    path = _record(tmp_path, {"run:new-agent@mac": {"session_id": "$9", "name": "new-agent@mac",
                                                    "folder": "/w/new-agent@mac"}})
    tmux = _Tmux({"$9": ("new-agent@mac", 1765123200)})
    value = machine_agents.board_start(path, "claude-code-new", "/w/new-agent@mac", tmux=tmux)
    assert value == {"session_name": "new-agent@mac", "started_at": "2025-12-07T16:00:00Z"}
    again = machine_agents.board_start(path, "claude-code-new", "/w/new-agent@mac", tmux=tmux)
    assert again == value, "the time never moves between heartbeats"
    assert machine_agents.board_start(path, "claude-code-new", "/w/someone-else", tmux=tmux) == {}


def test_every_heartbeat_carries_it(tmp_path, monkeypatch):
    path = _record(tmp_path, {"claude-code-a": ROW})
    monkeypatch.setattr(machine_agents, "Tmux", lambda: _Tmux({"$3": ("agent-a@mac", 1765124090)}))
    adapter = SimpleNamespace(field=SimpleNamespace(root=path.parent),
                              config=SimpleNamespace(worker_name="claude-code-a", working_directory=""))
    payload: dict = {}
    asyncio.run(relay.ProblemBoardHostRelayAdapter._add_board_start(adapter, payload))
    assert payload == {"board_start": {"session_name": "agent-a@mac", "started_at": "2026-12-07T16:14:50Z"}}
    other = SimpleNamespace(field=SimpleNamespace(root=path.parent),
                            config=SimpleNamespace(worker_name="claude-code-b", working_directory=""))
    payload = {}
    asyncio.run(relay.ProblemBoardHostRelayAdapter._add_board_start(other, payload))
    assert payload == {"board_start": {}}             # it started none: the board drops its Stop


def test_a_start_records_its_time_and_tmux_gives_name_and_creation_in_one_call():
    source = inspect.getsource(machine_agents.AgentRunner._start)
    assert '"started_at": datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")' in source
    calls = []
    tmux = machine_agents.Tmux(run=lambda argv: calls.append(argv) or SimpleNamespace(returncode=0,
                                                                                      stdout="agent-a@mac\t1765124090\n"))
    assert tmux.name_and_created("$3") == ("agent-a@mac", 1765124090)
    assert calls == [["tmux", "display-message", "-p", "-t", "$3", "#{session_name}\t#{session_created}"]]
    gone = machine_agents.Tmux(run=lambda argv: SimpleNamespace(returncode=1, stdout=""))
    assert gone.name_and_created("$3") is None


def test_a_session_whose_program_ended_and_only_its_pane_is_left_is_not_sent(tmp_path):
    """W1356: a pane kept after its program ended holds no agent, so the board offers Resume, never Stop."""
    path = _record(tmp_path, {"claude-code-a": {"name": "agent-a@mac", "session_id": "$4",
                                                "started_at": "2026-12-07T16:14:50Z"}})
    tmux = _Tmux({"$4": ("agent-a@mac", 1)})
    tmux.dead.add("$4")
    assert machine_agents.board_start(path, "claude-code-a", tmux=tmux) == {}
