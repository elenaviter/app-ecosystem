"""A pb worker line the client program answers gets one refusal when it reaches pb instead.

workspace (declare, --list, --end, --clear), scratch and claude-profile are the project-board-client program's. pb
keeps their parsers, so help and usage errors are unchanged, and answers any line of theirs that reaches it with
work_client_program_required: the program is missing or too old to list the family in `project-board-client
capabilities`, or it declined the line (an argparse prefix, an option given twice). workspace --sweep and
--pin/--unpin/--generated, and every backup line, are still answered here.
"""

from __future__ import annotations

import json

import pytest

from project_board.client import cli
from project_board.client.claude_settings import INVOKED_PB_ENV

SESSION = ["--runtime-kind", "codex", "--runtime-session-id", "s1"]


def _error(capsys):
    """The refusal pb printed: JSON errors go to stderr, the brief form to stdout."""

    captured = capsys.readouterr()
    return json.loads(captured.err or captured.out)["error"]


@pytest.fixture(autouse=True)
def bare_machine(tmp_path, monkeypatch):
    """No host configuration and no client program: what a machine with an old program sees."""

    monkeypatch.setenv("HOME", str(tmp_path))
    monkeypatch.setenv("PROJECT_BOARD_CLIENT_PROGRAM", str(tmp_path / "absent"))
    monkeypatch.delenv(INVOKED_PB_ENV, raising=False)
    monkeypatch.delenv("PB_FORMAT", raising=False)


@pytest.mark.parametrize(
    ("family", "line"),
    [
        ("workspace", ["worker", "workspace", *SESSION, "--list"]),
        ("workspace", ["worker", "workspace", *SESSION, "--end", "--path", "/tmp/x"]),
        ("workspace", ["worker", "workspace", *SESSION, "--clear", "--assignment-ref", "work:assignment:a"]),
        ("workspace", ["worker", "workspace", *SESSION, "--assignment-ref", "work:assignment:a",
                       "--repository", "repo:x", "--path", "/tmp/x"]),
        ("scratch", ["worker", "scratch", *SESSION, "--list"]),
        ("scratch", ["worker", "scratch", *SESSION, "--new", "--item", "W1", "--purpose", "probe"]),
        ("claude-profile", ["worker", "claude-profile", "status"]),
        ("claude-profile", ["worker", "claude-profile", "bind", "--runtime-session-id", "s1", "--email", "a@b.c"]),
        ("claude-profile", ["worker", "claude-profile", "migrate", "--runtime-session-id", "s1"]),
        ("claude-profile", ["worker", "claude-profile", "rollback", "--runtime-session-id", "s1"]),
        ("claude-profile", ["worker", "claude-profile", "unattended", "--config-dir", "/tmp", "--on"]),
    ],
)
def test_a_line_the_program_answers_is_refused_here_naming_the_program(family, line, capsys):
    assert cli.main(["--format", "json", *line]) == 1

    error = _error(capsys)
    assert error["code"] == "work_client_program_required"
    assert error["details"] == {"command": f"worker {family}", "program": "project-board-client"}
    assert error["message"].startswith(f"pb worker {family} is answered by the project-board-client program: update pb")


def test_the_brief_refusal_is_one_error_line(capsys):
    assert cli.main(["--format", "brief", "worker", "scratch", *SESSION, "--list"]) == 1

    out = capsys.readouterr().out
    assert "work_client_program_required" in out and "project-board-client" in out


@pytest.mark.parametrize(
    "line",
    [
        ["worker", "workspace", *SESSION, "--sweep"],
        ["worker", "workspace", *SESSION, "--pin", "/tmp/x"],
        ["worker", "backup", *SESSION, "--project-ref", "work:project:demo-abcd1234"],
    ],
)
def test_the_lines_pb_still_answers_are_not_refused(line, capsys):
    cli.main(["--format", "json", *line])

    # No host configuration here, so the line reaches its handler and stops at the configuration it needs.
    assert _error(capsys)["code"] != "work_client_program_required"


@pytest.mark.parametrize(
    "line",
    [
        ["worker", "workspace", "--help"],
        ["worker", "scratch", "--help"],
        ["worker", "backup", "--help"],
        ["worker", "claude-profile", "--help"],
        ["worker", "claude-profile", "bind", "--help"],
    ],
)
def test_help_still_prints_the_usage(line, capsys):
    with pytest.raises(SystemExit) as done:
        cli.main(line)

    assert done.value.code == 0
    assert capsys.readouterr().out.startswith(f"usage: problem-board {' '.join(line[:-1])}")


def test_a_usage_error_is_still_argparse_s(capsys):
    with pytest.raises(SystemExit) as done:
        cli.main(["worker", "scratch", *SESSION])   # no mode: the parser requires one

    assert done.value.code == 2
    assert "one of the arguments --new --record --close --list is required" in capsys.readouterr().err
