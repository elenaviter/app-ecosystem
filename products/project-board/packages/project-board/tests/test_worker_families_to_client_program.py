"""pb hands the pb worker families the project-board-client program carries to it, and takes back what it declines.

workspace, scratch, backup, claude-profile, report, info, busy-until and attachment-read are answered by the program byte for byte with this client. The entry
point hands such a line over only when its subcommand is certain (read as the program's routeWorker reads it), the
program is installed and lists that subcommand in `project-board-client capabilities`, and there is a pb for the
program to send a declined line back to (PB_PYTHON_CLIENT). A program from before `capabilities` declares nothing. The
program marks a line it sends back with PB_GO_FALLBACK; pb then answers it itself and never hands it over again. The
Python handlers stay, so a machine without the program answers as before.
"""

from __future__ import annotations

import os
import sys

import pytest

from project_board.client import client_program, entrypoint
from project_board.client.claude_settings import INVOKED_PB_ENV


@pytest.mark.parametrize(
    ("argv", "expected"),
    [
        (["worker", "workspace", "status"], "workspace"),
        (["worker", "claude-profile", "list"], "claude-profile"),
        (["--format", "brief", "worker", "scratch"], "scratch"),
        (["--format=json", "worker", "--format", "brief", "backup", "run"], "backup"),
        (["worker", "--format=brief", "claude-profile"], "claude-profile"),
        (["worker", "--config", "x", "workspace"], ""),   # another option could take the next word: not certain
        (["worker", "--", "workspace"], ""),
        (["worker"], ""),
        (["worker", "--format"], ""),
        (["agents"], ""),
        (["procedure", "worker", "workspace"], ""),
    ],
)
def test_the_subcommand_is_read_only_when_certain(argv, expected):
    assert client_program.worker_subcommand(argv) == expected

CAPABLE = (
    'if [ "$1" = capabilities ]; then echo \'{"ok":true,"capabilities":2,'
    '"worker_commands":["attachment-read","backup","busy-until","claude-profile","idle","info","renew","report",'
    '"scratch","settle","watch","workspace"],'
    '"commands":["coordinate"]}\'; exit 0; fi'
)
BEFORE_CAPABILITIES = (   # what 2026.12.08.1135 prints for any command it doesn't have
    'echo "ERROR project_board_client_command_unknown"; exit 1'
)


def _program(path, body):
    path.write_text(f"#!/bin/sh\n{body}\n", encoding="utf-8")
    path.chmod(0o755)


@pytest.fixture
def installed(tmp_path, monkeypatch):
    """A program and a launcher pb on this machine, and no fall-back marker."""

    program = tmp_path / client_program.PROGRAM
    launcher = tmp_path / "pb"
    _program(program, CAPABLE)
    launcher.write_text("#!/bin/sh\n", encoding="utf-8")
    launcher.chmod(0o755)
    monkeypatch.setenv(client_program.PROGRAM_ENV, str(program))
    monkeypatch.setattr(sys, "argv", [str(launcher)])
    monkeypatch.delenv(client_program.FALLBACK_ENV, raising=False)
    monkeypatch.delenv(client_program.PYTHON_CLIENT_ENV, raising=False)
    monkeypatch.delenv(INVOKED_PB_ENV, raising=False)   # a snapshot's launcher, which other tests may leave set
    return program, launcher


# By name, not from CLIENT_WORKER_COMMANDS: a family dropped from that set must fail here.
CARRIED = ("attachment-read", "backup", "busy-until", "claude-profile", "idle", "info", "renew", "report", "scratch",
           "settle", "workspace")


@pytest.mark.parametrize("family", CARRIED)
def test_each_carried_family_is_handed_over(installed, family):
    assert client_program.hand_worker_over(["worker", family, "--format", "brief"])


@pytest.mark.parametrize("argv", [["worker", "send"], ["worker", "watch"], ["worker"], ["agents"], ["status"]])
def test_other_lines_stay_with_python(installed, argv):
    assert not client_program.hand_worker_over(argv)


def test_a_line_the_program_sent_back_is_answered_here_and_the_marker_dropped(installed, monkeypatch):
    monkeypatch.setenv(client_program.FALLBACK_ENV, "1234:abcd")
    assert not client_program.hand_worker_over(["worker", "workspace", "--help"])
    assert client_program.FALLBACK_ENV not in os.environ, "a child pb starts afresh"


def test_without_the_program_python_answers(installed, monkeypatch):
    monkeypatch.setattr(client_program, "client_program", lambda: "")
    assert not client_program.hand_worker_over(["worker", "claude-profile", "list"])


def test_without_a_pb_to_send_back_to_python_answers(installed, monkeypatch, tmp_path):
    monkeypatch.setattr(sys, "argv", [str(tmp_path / "pb_entry.py")])   # a script, not a runnable pb
    assert client_program.python_client() == ""
    assert not client_program.hand_worker_over(["worker", "scratch"])


def test_the_launcher_a_snapshot_was_started_from_is_the_fall_back(installed, monkeypatch, tmp_path):
    _, launcher = installed
    monkeypatch.setattr(sys, "argv", [str(tmp_path / "release" / "pb.py")])
    monkeypatch.setenv(INVOKED_PB_ENV, str(launcher))
    assert client_program.python_client() == str(launcher)


def test_the_program_runs_with_this_pb_as_its_fall_back(installed, monkeypatch):
    _, launcher = installed
    ran = []
    monkeypatch.setattr(client_program, "run_client", lambda argv: ran.append(list(argv)) or 0)
    assert client_program.run_worker_client(["worker", "backup"]) == 0
    assert ran == [["worker", "backup"]]
    assert os.environ[client_program.PYTHON_CLIENT_ENV] == str(launcher)


def test_the_entry_point_hands_a_carried_family_over_before_the_python_cli(installed, monkeypatch):
    _, launcher = installed
    monkeypatch.setattr(sys, "argv", [str(launcher), "worker", "claude-profile", "list"])
    monkeypatch.setattr(entrypoint, "_selected_command", lambda argv, **_: None)
    handed = []
    monkeypatch.setattr(entrypoint, "run_worker_client", lambda argv: handed.append(list(argv)) or 0)
    monkeypatch.setattr(entrypoint.cli, "main", lambda *a, **k: pytest.fail("the Python CLI ran a carried family"))
    assert entrypoint.main() == 0
    assert handed == [["worker", "claude-profile", "list"]]


def test_the_entry_point_answers_a_sent_back_line_itself(installed, monkeypatch):
    _, launcher = installed
    monkeypatch.setattr(sys, "argv", [str(launcher), "worker", "workspace", "--help"])
    monkeypatch.setenv(client_program.FALLBACK_ENV, "1234:abcd")
    monkeypatch.setattr(entrypoint, "_selected_command", lambda argv, **_: None)
    monkeypatch.setattr(entrypoint, "run_worker_client", lambda argv: pytest.fail("handed over a second time"))
    monkeypatch.setattr(entrypoint.cli, "main", lambda *a, **k: 7)
    assert entrypoint.main() == 7


def test_a_program_from_before_capabilities_gets_nothing(installed):
    program, _ = installed
    _program(program, BEFORE_CAPABILITIES)
    for family in CARRIED:
        assert not client_program.hand_worker_over(["worker", family])


def test_newly_carried_families_stay_with_python_until_the_program_lists_them(installed):
    """A program built before it carried report, info, busy-until and attachment-read lists the other families only: pb answers those itself."""

    program, _ = installed
    _program(program, 'echo \'{"ok": true, "capabilities": 1, "worker_commands": '
                      '["backup", "claude-profile", "scratch", "watch", "workspace"]}\'')
    assert client_program.hand_worker_over(["worker", "workspace", "status"])
    assert not client_program.hand_worker_over(["worker", "report", "--project-ref", "work:project:p"])
    assert not client_program.hand_worker_over(["worker", "info", "show"])
    assert not client_program.hand_worker_over(["worker", "busy-until", "--clear"])
    assert not client_program.hand_worker_over(["worker", "attachment-read", "--file-ref", "pbfile:x"])


def test_only_the_families_the_program_lists_are_handed_over(installed):
    program, _ = installed
    _program(program, 'echo \'{"ok": true, "capabilities": 1, "worker_commands": ["scratch"]}\'')
    assert client_program.hand_worker_over(["worker", "scratch"])
    assert not client_program.hand_worker_over(["worker", "claude-profile"])


@pytest.mark.parametrize(
    "body",
    [
        "exit 0",                                                   # prints nothing
        "echo not json",
        'echo \'{"ok": false, "worker_commands": ["scratch"]}\'',
        'echo \'{"ok": true, "worker_commands": "scratch"}\'',
        'echo \'["scratch"]\'',
        'echo \'{"ok": true, "worker_commands": ["scratch"]}\'; exit 3',
    ],
)
def test_a_program_that_cannot_say_declares_nothing(installed, body):
    program, _ = installed
    _program(program, body)
    assert client_program.declared_worker_commands(str(program)) == frozenset()
    assert not client_program.hand_worker_over(["worker", "scratch"])


def test_a_program_that_hangs_declares_nothing(installed, monkeypatch):
    program, _ = installed
    _program(program, "sleep 5")
    monkeypatch.setattr(client_program, "CAPABILITIES_TIMEOUT_SECONDS", 0.2)
    assert client_program.declared_worker_commands(str(program)) == frozenset()


def test_a_program_that_cannot_run_declares_nothing(tmp_path):
    assert client_program.declared_worker_commands(str(tmp_path / "missing")) == frozenset()


@pytest.mark.parametrize("argv", [
    ["coordinate", "worker.retire"],
    ["--format", "brief", "coordinate", "plan.item.get", "--object-ref", "work:item:x"],
    ["--brief", "coordinate", "worker.retire"],
])
def test_a_handed_top_level_command_goes_to_a_program_that_lists_it(installed, argv):
    assert client_program.handed_command(argv) == "coordinate"
    assert client_program.hand_worker_over(argv)


def test_a_program_that_lists_no_top_level_commands_leaves_coordinate_with_python(installed):
    """A version-1 program lists worker families only: pb keeps every coordinate line."""

    program, _ = installed
    _program(program, 'echo \'{"ok": true, "capabilities": 1, "worker_commands": ["scratch"]}\'')
    assert client_program.hand_worker_over(["worker", "scratch"])
    assert not client_program.hand_worker_over(["coordinate", "worker.retire"])
    assert client_program.declared_commands(str(program)) == frozenset()


@pytest.mark.parametrize("argv", [["plan", "list"], ["worker", "coordinate"], ["--config", "x", "coordinate"]])
def test_only_the_command_word_itself_is_handed_over(installed, argv):
    """A line whose command word is not coordinate (an option's value read as the word, as the program reads it, too)
    stays with Python."""

    assert not client_program.hand_worker_over(argv)


def test_idle_stays_with_python_until_the_program_lists_it(installed):
    """A program from before idle lists the other families only: pb keeps every idle line."""

    program, _ = installed
    _program(program, 'echo \'{"ok": true, "capabilities": 2, "worker_commands": ["attachment-read", "backup", '
                      '"busy-until", "claude-profile", "info", "report", "scratch", "watch", "workspace"], '
                      '"commands": ["coordinate"]}\'')
    idle = ["worker", "idle", "--reason", "finished", "--project-ref", "work:project:p"]
    assert not client_program.hand_worker_over(idle)
    assert client_program.hand_worker_over(["worker", "info", "show"])


def test_settle_and_renew_stay_with_python_until_the_program_lists_them(installed):
    """A program from before settle and renew lists the other families only: pb keeps every such line."""

    program, _ = installed
    _program(program, 'echo \'{"ok": true, "capabilities": 2, "worker_commands": ["attachment-read", "backup", '
                      '"busy-until", "claude-profile", "idle", "info", "report", "scratch", "watch", "workspace"], '
                      '"commands": ["coordinate"]}\'')
    settle = ["worker", "settle", "--message-ref", "work:mail:x", "--lease-id", "l", "--outcome", "acknowledged"]
    assert not client_program.hand_worker_over(settle)
    renew = ["worker", "renew", "--message-ref", "work:mail:x", "--lease-id", "l"]
    assert not client_program.hand_worker_over(renew)
    assert client_program.hand_worker_over(["worker", "idle", "--reason", "finished"])
