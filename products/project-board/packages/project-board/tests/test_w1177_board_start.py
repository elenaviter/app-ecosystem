"""W1177, the missing Stop, the relay half: every agent heartbeat carries this relay's durable record of the running
session it started (``board_start``: ``{session_name, started_at}``, or ``{}``), so the board shows Stop even when a
Resume's report could not be sent. The board half reads it before the request history (kdcube/applications #1943)."""

from __future__ import annotations

import asyncio
import json
import re
from pathlib import Path
from types import SimpleNamespace

from project_board.client import machine_agents, relay

ISO_Z = re.compile(r"^\d{4}-\d{2}-\d{2}T\d{2}:\d{2}:\d{2}Z$")


def _record(tmp_path: Path, rows: dict) -> Path:
    path = tmp_path / "machine-agents.json"
    path.write_text(json.dumps(rows), encoding="utf-8")
    return path


def test_the_record_of_a_session_this_relay_started_is_sent_with_its_time(tmp_path):
    path = _record(tmp_path, {"claude-code-a": {"session_id": "$3", "name": "agent-a@mac", "program": "claude",
                                                "started_at": "2026-12-07T16:14:50Z"}})
    assert machine_agents.board_start(path, "claude-code-a") == {"session_name": "agent-a@mac",
                                                                 "started_at": "2026-12-07T16:14:50Z"}


def test_no_record_is_an_empty_object_never_a_missing_field(tmp_path):
    path = _record(tmp_path, {"claude-code-a": {"session_id": "$3", "name": "agent-a@mac"}})
    assert machine_agents.board_start(path, "claude-code-other") == {}
    assert machine_agents.board_start(tmp_path / "absent.json", "claude-code-a") == {}


def test_a_run_started_agent_is_found_by_its_folder_and_an_old_record_takes_the_file_time(tmp_path):
    path = _record(tmp_path, {"run:new-agent@mac": {"session_id": "$9", "name": "new-agent@mac",
                                                    "folder": "/w/new-agent@mac"}})
    value = machine_agents.board_start(path, "claude-code-new", "/w/new-agent@mac")
    assert value["session_name"] == "new-agent@mac" and ISO_Z.match(value["started_at"])
    assert machine_agents.board_start(path, "claude-code-new", "/w/someone-else") == {}


def test_a_name_the_board_would_refuse_is_never_sent(tmp_path):
    path = _record(tmp_path, {"claude-code-a": {"name": "two\nlines"}, "claude-code-b": {"name": "x" * 129}})
    assert machine_agents.board_start(path, "claude-code-a") == {}
    assert machine_agents.board_start(path, "claude-code-b") == {}


def test_every_heartbeat_carries_it(tmp_path):
    path = _record(tmp_path, {"claude-code-a": {"name": "agent-a@mac", "started_at": "2026-12-07T16:14:50Z"}})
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


def test_a_start_records_its_time(tmp_path, monkeypatch):
    """The runner writes started_at with every session it starts (the board's validator needs a time with its zone)."""

    import inspect

    source = inspect.getsource(machine_agents.AgentRunner._start)
    assert '"started_at": datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")' in source
