"""W1177: rerun 5 on pb 2026.12.07.0901 (7 Dec 2026). A Claude Code session resumed from the board had no mail watch
(its Monitor ended with the old process) and nothing restarted it, so it didn't wake for board mail. Board Resume now
gives Claude Code one short line to restart the watch; Codex gets none (the relay's queue wake reaches it).
"""

from __future__ import annotations

from project_board.client import machine_agents
from test_w1177_machine_agents import FakeTmux, _host, _runner


def _resumed(tmp_path, runtime, profile=None):
    host, channel, program = _host(tmp_path, runtime=runtime, profile=profile)
    tmux = FakeTmux()
    report = _runner(host, tmux, program).handle(
        {"request_id": "r1", "action": "resume", "worker_name": channel.worker_name})
    assert report["state"] == "running"
    [session] = tmux.sessions.values()
    return session["argv"]


def test_a_claude_resume_ends_with_one_line_that_restarts_the_watch(tmp_path):
    argv = _resumed(tmp_path, "claude-code", {"config_dir": str(tmp_path / "acct"),
                                              "executable": str(tmp_path / "bin" / "claude")})
    assert argv[-2:] == ["--", machine_agents.RESUME_PROMPT]
    assert argv.count(machine_agents.RESUME_PROMPT) == 1 and machine_agents.RUN_PROMPT not in argv
    assert "watch" in machine_agents.RESUME_PROMPT and "receive" in machine_agents.RESUME_PROMPT


def test_a_codex_resume_gets_no_line(tmp_path):
    argv = _resumed(tmp_path, "codex")
    assert machine_agents.RESUME_PROMPT not in argv and "--" not in argv


def test_the_printed_resume_line_a_person_types_is_unchanged(tmp_path):
    # Only board Resume adds the line; the resume line pb prints for a person stays the plain resume.
    from project_board.client.resume_command import build_session_resume_command

    built = build_session_resume_command(
        runtime_kind="claude-code", runtime_session_id="0f0c1a2b-3c4d-4e5f-8a9b-0c1d2e3f4a5b", working_directory="/w",
        launch={"argv": ["claude", "--dangerously-skip-permissions"], "cwd": "/w"}, kdcube_profile="",
        profile={"config_dir": "/home/ana/.claude-accounts/ana@example.com", "executable": "/home/ana/.local/bin/claude"})
    assert machine_agents.RESUME_PROMPT not in built["argv"]
