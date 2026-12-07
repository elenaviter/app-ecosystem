"""W1177: Retire stops a session the relay started for the agent before removing it (the coordinator, 7 Dec 2026:
claude-e2e5 was retired at 11:12Z and its tmux session still ran until it was ended by hand)."""

from __future__ import annotations

import asyncio
import json

import pytest

from project_board.client import machine_agents
from project_board.contract.errors import DomainError
from relay_helpers import make_host, make_supervisor


def _retire(tmp_path, monkeypatch, stop):
    host, identity, channel = make_host(tmp_path)
    supervisor = make_supervisor(host)
    stops = []

    def fake_stop(self, request):
        stops.append((request.action, request.worker_name))
        return stop(request)

    monkeypatch.setattr(machine_agents.AgentRunner, "stop", fake_stop)
    result = asyncio.run(supervisor._retire_channel(host, channel, reason="test"))
    rows = json.loads(host.path.read_text(encoding="utf-8")).get("workers") or []
    return result, stops, rows, channel


def test_retire_stops_the_session_the_relay_started_then_removes_the_agent(tmp_path, monkeypatch):
    result, stops, rows, channel = _retire(tmp_path, monkeypatch,
                                           lambda request: {"state": "stopped", "worker_name": request.worker_name})
    assert stops == [("stop", channel.worker_name)]
    assert result["state"] == "retired" and result["session"] == "stopped"
    assert not [r for r in rows if r.get("worker_name") == channel.worker_name]


def test_an_agent_with_no_session_of_the_boards_is_retired_untouched(tmp_path, monkeypatch):
    # Started by hand, or not running: Stop refuses work_agent_not_running and nothing is ended.
    def refuse(request):
        raise DomainError("work_agent_not_running", "not the board's")

    result, stops, rows, channel = _retire(tmp_path, monkeypatch, refuse)
    assert result["state"] == "retired" and result["session"] == "none"
    assert not [r for r in rows if r.get("worker_name") == channel.worker_name]


@pytest.mark.parametrize("failure", [DomainError("work_agent_stop_timed_out", "no"), RuntimeError("boom")])
def test_a_failed_stop_never_blocks_the_retirement_and_is_said(tmp_path, monkeypatch, failure):
    def fail(request):
        raise failure

    result, stops, rows, channel = _retire(tmp_path, monkeypatch, fail)
    assert result["state"] == "retired"
    assert result["session"] in {"work_agent_stop_timed_out", "RuntimeError"}
    assert not [r for r in rows if r.get("worker_name") == channel.worker_name]
