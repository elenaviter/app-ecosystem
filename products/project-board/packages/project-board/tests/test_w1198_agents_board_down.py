"""W1198: `pb agents` lists this machine's agents per project with the board down.

The operator, 7 Dec 2026 about 15:20Z (W1198): "suppose board is down (can happen). thats question in overall. can
user locally list all agents that run per project. we will have to make such functioon in pb client [...] and user
must be able to get localy the commands how to connect to that agent console from temrinal".

Two halves live here. The relay records the projects each channel attends in relay-channels.json, written only when
they change, so the list can name them with the board down. And pb hands `pb agents` to the installed
project-board-client program before any network or keyring work.
"""

from __future__ import annotations

import asyncio
import json
import sys
from types import SimpleNamespace

import pytest

from project_board.client import client_program, relay_channel_status
from project_board.client.relay import ProblemBoardHostRelayAdapter


def test_projects_are_recorded_only_when_they_change_and_refreshed_rarely():
    now = [1000.0]
    book = relay_channel_status.ChannelStatusBook(clock=lambda: now[0])
    book.note_projects("w", ["work:project:b", "work:project:a", "work:project:a"])
    assert book.due()
    first = book.take_snapshot()["channels"]["w"]
    assert first["projects"] == ["work:project:a", "work:project:b"] and first["projects_read_at"]
    now[0] += 60
    book.note_projects("w", ["work:project:a", "work:project:b"])
    now[0] += relay_channel_status.WRITE_INTERVAL_SECONDS
    assert not book.due(), "an unchanged set within the refresh interval writes nothing"
    book.note_projects("w", ["work:project:a"])
    assert book.due(), "a changed set is written"
    assert book.take_snapshot()["channels"]["w"]["projects"] == ["work:project:a"]
    now[0] += relay_channel_status.PROJECTS_READ_REFRESH_SECONDS
    book.note_projects("w", ["work:project:a"])
    assert book.due(), "the read time is refreshed after the interval, so the list shows how fresh it is"


def test_a_channel_never_read_writes_an_empty_list_without_a_time():
    book = relay_channel_status.ChannelStatusBook(clock=lambda: 5.0)
    book.note_attendance_poll("w")
    record = book.take_snapshot()["channels"]["w"]
    assert record["projects"] == [] and record["projects_read_at"] == ""


def test_the_adapter_answers_its_attended_projects_only_after_a_read():
    before = SimpleNamespace(_attendance_cache={"initialized": False, "items": []})
    assert ProblemBoardHostRelayAdapter.attended_project_refs(before) is None
    after = SimpleNamespace(_attendance_cache={"initialized": True, "items": [
        {"project_ref": "work:project:b"}, {"project_ref": "work:project:a"}, {"other": 1}, "junk"]})
    assert ProblemBoardHostRelayAdapter.attended_project_refs(after) == ["work:project:a", "work:project:b"]


def test_the_relay_cycle_records_the_projects_after_an_attendance_read(tmp_path):
    from relay_helpers import StableClient, make_host, make_supervisor
    from test_relay_coordinate_beside_cycle import _bound_session

    host, _identity, channel = make_host(tmp_path)
    supervisor = make_supervisor(host)

    async def poll_attendances_once():
        return {"ok": True}

    adapter = SimpleNamespace(client=StableClient(), poll_attendances_once=poll_attendances_once,
                              attended_project_refs=lambda: ["work:project:alpha-abcd1234"])
    session = _bound_session(host, channel, supervisor, adapter.client, adapter=adapter)
    supervisor._sessions[channel.worker_name] = session

    async def drain(_host_config, _channel, _session):
        return {"claimed": 0}

    supervisor._drain_coordinate_requests = drain
    asyncio.run(supervisor._poll_channel(host, channel))
    record = supervisor._channel_status.take_snapshot()["channels"][channel.worker_name]
    assert record["projects"] == ["work:project:alpha-abcd1234"] and record["projects_read_at"]


def test_the_program_is_found_from_the_environment_then_path(tmp_path, monkeypatch):
    program = tmp_path / client_program.PROGRAM
    program.write_text("#!/bin/sh\n", encoding="utf-8")
    program.chmod(0o755)
    monkeypatch.setenv(client_program.PROGRAM_ENV, str(program))
    assert client_program.client_program() == str(program)
    monkeypatch.delenv(client_program.PROGRAM_ENV)
    monkeypatch.setenv("PATH", str(tmp_path))
    monkeypatch.setitem(sys.modules, "project_board_client", None)   # no package installed
    assert client_program.client_program() == str(program)


def test_without_the_program_the_command_says_so_in_both_formats(monkeypatch, capsys):
    monkeypatch.setattr(client_program, "client_program", lambda: "")
    assert client_program.run_client(["agents"]) == 1
    assert capsys.readouterr().out.startswith("ERROR project_board_client_missing\n")
    assert client_program.run_client(["agents", "--format", "json"]) == 1
    assert json.loads(capsys.readouterr().out)["error"]["code"] == "project_board_client_missing"


def test_the_entry_point_hands_pb_agents_over_before_the_python_cli(monkeypatch):
    from project_board.client import entrypoint

    monkeypatch.setattr(sys, "argv", ["pb", "agents", "--format", "json"])
    monkeypatch.setattr(entrypoint, "_selected_command", lambda argv, **_: None)
    handed = []
    monkeypatch.setattr(entrypoint, "run_client", lambda argv: handed.append(list(argv)) or 0)
    monkeypatch.setattr(entrypoint.cli, "main", lambda *a, **k: pytest.fail("the Python CLI ran for pb agents"))
    assert entrypoint.main() == 0
    assert handed == [["agents", "--format", "json"]]



def test_a_relay_restarted_while_the_board_is_down_keeps_what_it_knew_of_the_projects(tmp_path):
    """claude-test's review of #1297: the first snapshot after a restart wrote projects [] until a read succeeded."""
    from project_board.client import relay_channel_status as rcs

    config = tmp_path / "relay.json"
    clock = [1_765_000_000.0]
    first = rcs.ChannelStatusBook(clock=lambda: clock[0])
    first.note_projects("claude-a", ["work:project:b", "work:project:a"])
    first.note_projects("claude-never", [])
    rcs.write_channel_status(config, first.take_snapshot())
    restarted = rcs.ChannelStatusBook(clock=lambda: clock[0] + 60)
    assert restarted.seed_projects(config) == 2
    after = restarted.take_snapshot()["channels"]
    assert after["claude-a"]["projects"] == ["work:project:a", "work:project:b"]
    assert after["claude-a"]["projects_read_at"] != ""                  # still the old read's time, not "unread"
    restarted.note_projects("claude-a", ["work:project:c"])              # the first successful read replaces it
    assert restarted.take_snapshot()["channels"]["claude-a"]["projects"] == ["work:project:c"]
    assert rcs.ChannelStatusBook().seed_projects(tmp_path / "none" / "relay.json") == 0
