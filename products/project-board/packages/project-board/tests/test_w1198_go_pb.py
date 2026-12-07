"""W1198: `pb agents` lists this machine's agents per project with the board down, in the Go pb.

The operator, 7 Dec 2026 about 15:20Z (W1198): "suppose board is down (can happen). thats question in overall. can
user locally list all agents that run per project. we will have to make such functioon in pb client (please do all
new developemnt in go if possible). and user must be able to get localy the commands how to connect to that agent
console from temrinal".

The Go pb (products/project-board/pb) ports two rules of this client: whether an agent's program runs
(agent_process.program_runs) and its resume line (resume_command.build_session_resume_command). Both suites read the
same fixtures in pb/testdata, so the two languages can't drift. The relay records the projects each channel attends
in relay-channels.json, written only when they change; the Python pb hands `pb agents` to pb-go.
"""

from __future__ import annotations

import asyncio
import json
import subprocess
import sys
from pathlib import Path
from types import SimpleNamespace

import pytest

from project_board.client import agent_process, go_programs, relay_channel_status
from project_board.client.relay import ProblemBoardHostRelayAdapter
from project_board.client.resume_command import build_session_resume_command
from project_board.contract.errors import DomainError

TESTDATA = Path(__file__).resolve().parents[3] / "pb" / "testdata"


def _cases(name: str) -> list[dict]:
    cases = json.loads((TESTDATA / name).read_text(encoding="utf-8"))["cases"]
    assert len(cases) >= 12
    return cases


@pytest.mark.agent_process_real
@pytest.mark.parametrize("case", _cases("process-cases.json"), ids=lambda case: case["name"])
def test_the_shared_process_cases_hold_for_the_relay(case):
    rows = "\n".join(f"{pid} {args}" for pid, args in case["rows"]) + "\n"
    cwds = {int(pid): folder for pid, folder in case["cwds"].items()}
    got = agent_process.program_runs(
        case["runtime_kind"], case["session_id"], case["workspace"],
        run=lambda argv, **_: subprocess.CompletedProcess(argv, 0, stdout=rows, stderr=""),
        cwd_of=lambda pid: cwds.get(pid, ""))
    assert {True: "running", False: "stopped", None: "unknown"}[got] == case["expected"]


@pytest.mark.parametrize("case", _cases("resume-cases.json"), ids=lambda case: case["name"])
def test_the_shared_resume_cases_hold_for_the_client(case):
    try:
        built = build_session_resume_command(
            runtime_kind=case["runtime_kind"], runtime_session_id=case["session_id"],
            working_directory=case.get("working_directory", ""), launch=case.get("launch"),
            profile=case.get("profile"), kdcube_profile=case.get("kdcube_profile", ""))
    except DomainError as exc:
        assert exc.code == case.get("expected_code"), case["name"]
        return
    assert "expected_code" not in case, case["name"]
    assert built["command"] == case["expected_command"]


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
    supervisor._sessions[channel.worker_name] = _bound_session(host, channel, supervisor, adapter.client, adapter=adapter)

    async def drain(_host_config, _channel, _session):
        return {"claimed": 0}

    supervisor._drain_coordinate_requests = drain
    asyncio.run(supervisor._poll_channel(host, channel))
    record = supervisor._channel_status.take_snapshot()["channels"][channel.worker_name]
    assert record["projects"] == ["work:project:alpha-abcd1234"] and record["projects_read_at"]


def test_pb_go_is_found_from_the_environment_then_path(tmp_path, monkeypatch):
    program = tmp_path / "pb-go"
    program.write_text("#!/bin/sh\n", encoding="utf-8")
    program.chmod(0o755)
    monkeypatch.setenv(go_programs.PB_GO_ENV, str(program))
    assert go_programs.pb_go_program() == str(program)
    monkeypatch.delenv(go_programs.PB_GO_ENV)
    monkeypatch.setenv("PATH", str(tmp_path))
    monkeypatch.setitem(sys.modules, "pb_go", None)   # no wheel installed
    assert go_programs.pb_go_program() == str(program)


def test_without_pb_go_the_command_says_so_in_both_formats(monkeypatch, capsys):
    monkeypatch.setattr(go_programs, "pb_go_program", lambda: "")
    assert go_programs.exec_go(["agents"]) == 1
    assert capsys.readouterr().out.startswith("ERROR pb_go_missing\n")
    assert go_programs.exec_go(["agents", "--format", "json"]) == 1
    assert json.loads(capsys.readouterr().out)["error"]["code"] == "pb_go_missing"


def test_the_entry_point_hands_pb_agents_to_pb_go_before_the_python_cli(monkeypatch):
    from project_board.client import entrypoint

    monkeypatch.setattr(sys, "argv", ["pb", "agents", "--format", "json"])
    monkeypatch.setattr(entrypoint, "_selected_command", lambda argv, **_: None)
    handed = []
    monkeypatch.setattr(entrypoint, "exec_go", lambda argv: handed.append(list(argv)) or 0)
    monkeypatch.setattr(entrypoint.cli, "main", lambda *a, **k: pytest.fail("the Python CLI ran for pb agents"))
    assert entrypoint.main() == 0
    assert handed == [["agents", "--format", "json"]]
