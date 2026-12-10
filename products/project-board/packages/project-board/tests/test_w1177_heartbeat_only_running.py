"""W1177: the relay heartbeats a channel only while its agent program runs (7 Dec 2026, the operator live on it).

The coordinator, about 10:32Z: "an agent quit by hand never shows Stopped/Resume. The relay heartbeats every channel it
serves (problem_board_workers.heartbeat_at) whether or not the agent's program runs". claude-app-eg@e-home, quit about
10:29Z, still had a heartbeat 27 s old at 10:31:39Z, so the board never offered Resume.
"""

from __future__ import annotations

import os
import subprocess
import sys
from types import SimpleNamespace

import pytest

from project_board.client import agent_process

pytestmark = pytest.mark.agent_process_real

SID = "8bf3f513-fc39-4615-a411-c960586d6875"
WS = "/home/p/.kdcube/pb/workspaces/claude-one"


def _table(*rows):
    text = "".join(f"{pid:>7} {args}\n" for pid, args in rows)
    return lambda argv, **kw: subprocess.CompletedProcess(argv, 0, text, "")


def _runs(rows, runtime="claude-code", sid=SID, ws=WS, cwds=None):
    return agent_process.program_runs(runtime, sid, ws, run=_table(*rows),
                                      cwd_of=lambda pid: (cwds or {}).get(pid, "/elsewhere"))


# --- the program check --------------------------------------------------------------------------------------------

def test_a_claude_resumed_by_its_session_id_runs():
    assert _runs([(10, "tmux new -s claude-one -c " + WS), (11, f"claude --resume {SID} --add-dir {WS}")]) is True


def test_a_claude_in_the_agents_workspace_runs_though_it_names_no_session():
    # Run starts a fresh session: no --resume, but its working directory is the agent's workspace.
    assert _runs([(11, "/home/p/.local/bin/claude --add-dir x -- 'Join the project'")], cwds={11: WS}) is True


def test_a_versioned_claude_binary_and_a_node_run_claude_count():
    assert _runs([(11, f"/home/p/.local/share/claude/versions/2.1.337 --resume {SID}")]) is True
    assert _runs([(11, f"node /usr/lib/node_modules/claude --resume {SID}")]) is True


def test_no_process_of_the_agent_means_gone():
    # The live case: claude-app-eg quit; other agents' claude processes and the tmux line naming the folder remain.
    rows = [(10, "tmux new -s claude-one -c " + WS), (12, "claude --resume 046f3cb9-0000-4000-8000-000000000000")]
    assert _runs(rows) is False
    assert _runs([(10, "zsh -l")]) is False


def test_another_agents_claude_in_another_folder_doesnt_count():
    assert _runs([(12, "claude --resume someone-else")], cwds={12: "/home/p/other"}) is False


def test_codex_by_its_session_or_its_folder():
    assert _runs([(20, f"codex resume {SID} --search")], runtime="codex") is True
    assert _runs([(20, f"codex -C {WS} --sandbox danger-full-access")], runtime="codex") is True
    assert _runs([(20, "codex -C /elsewhere")], runtime="codex") is False


def test_an_agent_started_from_a_folder_inside_its_workspace_runs():
    # claude-e-main's review of #1276: an agent launched from <workspace>/applications must read running.
    assert _runs([(11, "claude --add-dir x")], cwds={11: WS + "/applications"}) is True
    assert _runs([(20, f"codex -C {WS}/applications")], runtime="codex") is True
    # a sibling whose name only starts like the workspace is not inside it
    assert _runs([(11, "claude --add-dir x")], cwds={11: WS + "-other"}) is False


def test_the_codex_clis_background_server_is_no_agent():
    """People could not start agents from the board (9 Dec 2026). Codex CLI 0.175 starts its own
    background server (`codex app-server --managed-daemon`, and `codex app-server daemon pid-update-loop` watching it);
    counted as the Codex app's server it made every Codex agent on the machine unknown, so an agent with no process kept
    its heartbeat and read "Running in a terminal" with no Start."""
    daemon = [(30, "/u/.codex/packages/app-server-daemon/releases/0.175.0/bin/codex app-server daemon pid-update-loop"),
              (31, "/u/.codex/packages/app-server-daemon/releases/0.175.0/bin/codex app-server --listen unix:// "
                   "--analytics-default-enabled --managed-daemon")]
    assert _runs(daemon, runtime="codex", cwds={30: WS, 31: WS}) is False     # even started from its folder
    other = (40, "/usr/local/bin/codex resume 01a2-other -C /elsewhere/agent")
    assert _runs([*daemon, other], runtime="codex") is False
    assert _runs([*daemon, other, (41, f"codex resume {SID} -C {WS}")], runtime="codex") is True
    # this client's own quota and wake probe is no agent either (it runs for a moment, often)
    probe = (50, "/usr/local/lib/node_modules/@openai/codex/vendor/bin/codex app-server --stdio")
    assert _runs([*daemon, probe, other], runtime="codex") is False
    # the Codex app's own server still can't be told apart from this agent (unknown keeps the heartbeat)
    assert _runs([*daemon, (20, "codex app-server")], runtime="codex", cwds={20: "/"}) is None


def test_a_codex_app_server_naming_no_folder_is_unknown_not_gone():
    # claude-e-main's review of #1276: an app's single server process may be this agent; never show Resume for it.
    assert _runs([(20, "codex app-server")], runtime="codex", cwds={20: "/"}) is None
    assert _runs([(20, "codex app-server"), (21, f"codex resume {SID}")], runtime="codex") is True


def test_lsof_answers_are_kept_with_the_table(monkeypatch, tmp_path):
    # Where /proc is missing: lsof runs once per table for the candidates, not once per channel (review of #1276).
    agent_process.forget()
    calls = []

    def fake_run(argv, **kw):
        calls.append(argv[0])
        if argv[0] == "ps":
            return subprocess.CompletedProcess(argv, 0, "   11 claude --add-dir x\n", "")
        return subprocess.CompletedProcess(argv, 0, f"p11\nn{WS}\n", "")

    monkeypatch.setattr(agent_process, "Path", lambda value: tmp_path / "no-proc" if value == "/proc" else value)
    monkeypatch.setattr(agent_process.subprocess, "run", fake_run)
    try:
        for _ in range(5):
            assert agent_process.program_runs("claude-code", "s", WS) is True
            assert agent_process.program_runs("claude-code", "s", "/home/p/other") is False
        assert calls.count("ps") == 1 and calls.count("lsof") == 1
    finally:
        agent_process.forget()


def test_an_unreadable_table_is_unknown_never_gone():
    failed = lambda argv, **kw: subprocess.CompletedProcess(argv, 1, "", "ps: no")
    assert agent_process.program_runs("claude-code", SID, WS, run=failed) is None
    assert agent_process.program_runs("other-runtime", SID, WS, run=_table()) is None


def test_this_test_process_seen_through_the_real_table():
    # A real process named like the agent through a link, found by its working directory.
    import shutil
    import tempfile
    import time

    with tempfile.TemporaryDirectory() as folder:
        link = os.path.join(folder, "claude")
        # The stand-in by platform, as #1259's: on macOS a link to sleep keeps its signature (a Python link re-execs
        # into Python.app, review of #1276); elsewhere a link to this Python (uutils' sleep refuses a link).
        if sys.platform == "darwin":
            os.symlink(shutil.which("sleep"), link)
            argv = [link, "30"]
        else:
            os.symlink(sys.executable, link)
            argv = [link, "-c", "import time; time.sleep(30)"]
        child = subprocess.Popen(argv, cwd=folder)
        try:
            for _ in range(50):
                if agent_process.program_runs("claude-code", "no-such-session", folder,
                                              run=lambda argv, **kw: subprocess.run(argv, **kw)):
                    break
                time.sleep(0.1)
            assert agent_process.program_runs("claude-code", "no-such-session", folder,
                                              run=lambda argv, **kw: subprocess.run(argv, **kw)) is True
        finally:
            child.kill()
            child.wait()
        assert agent_process.program_runs("claude-code", "no-such-session", folder,
                                          run=lambda argv, **kw: subprocess.run(argv, **kw)) is False


# --- the relay's heartbeat gate -------------------------------------------------------------------------------------

def _adapter(monkeypatch, answer):
    from project_board.client import relay

    monkeypatch.setattr(agent_process, "program_runs", lambda *args, **kwargs: answer)
    adapter = relay.ProblemBoardHostRelayAdapter.__new__(relay.ProblemBoardHostRelayAdapter)
    adapter.config = SimpleNamespace(runtime_kind="claude-code", runtime_session_id=SID, workspace=WS,
                                     working_directory="", worker_name="claude-code-" + SID)
    return adapter


@pytest.mark.parametrize(("answer", "gone"), [(False, True), (True, False), (None, False)])
def test_the_gate_skips_the_heartbeat_only_when_the_program_is_clearly_gone(monkeypatch, answer, gone):
    assert _adapter(monkeypatch, answer)._program_gone() is gone


@pytest.mark.parametrize("answer", [False, None])
def test_a_channel_whose_program_is_gone_prepares_no_heartbeat_even_a_forced_one(monkeypatch, answer):
    adapter = _adapter(monkeypatch, answer)
    for name, value in {"_session_report_delta": (None, "s"), "_assignment_files_delta": (None, "f"),
                        "_store_reads_delta": (None, "r"), "_worker_info": ({}, False),
                        "_alias_request": ({}, False), "_workspace_report": ({}, False)}.items():
        setattr(adapter, name, lambda *args, _value=value, **kwargs: _value)
    adapter._assignment_files_signatures = {}
    adapter._project_heartbeat_wait = lambda **kwargs: 0       # due now
    adapter._heartbeat_sent_at, adapter._monotonic = {}, lambda: 0.0
    if answer is False:
        prepared = adapter._prepare_project_heartbeat(project_ref="work:project:p1", agent_sessions=[],
                                                      force_heartbeat=True)
        assert prepared["heartbeat_sent"] is False and prepared["heartbeat_payload"] == {}
    else:
        # unknown: the gate stays out of the way and the heartbeat goes on to be built as before
        adapter._heartbeat_teams = lambda: (_ for _ in ()).throw(RuntimeError("built"))
        with pytest.raises(RuntimeError, match="built"):
            adapter._prepare_project_heartbeat(project_ref="work:project:p1", agent_sessions=[], force_heartbeat=True)


def test_a_skipped_heartbeat_still_waits_its_interval_never_a_one_second_loop(monkeypatch):
    """dev-main, 7 Dec 2026 about 14:35Z: about one core. A skipped heartbeat left the wait at 0, so the channel of an
    agent that quit ran a whole cycle every second (next_heartbeat_seconds = 1)."""

    adapter = _adapter(monkeypatch, False)
    for name, value in {"_session_report_delta": (None, "s"), "_assignment_files_delta": (None, "f"),
                        "_store_reads_delta": (None, "r"), "_worker_info": ({}, False),
                        "_alias_request": ({}, False), "_workspace_report": ({}, False)}.items():
        setattr(adapter, name, lambda *args, _value=value, **kwargs: _value)
    adapter._assignment_files_signatures = {}
    adapter._heartbeat_sent_at = {}
    clock = [1000.0]
    adapter._monotonic = lambda: clock[0]
    adapter._active_poll_interval = lambda sessions: 30
    ref = "work:project:p1"
    assert adapter._next_project_heartbeat_seconds(project_ref=ref, sessions=[]) == 1     # due now
    prepared = adapter._prepare_project_heartbeat(project_ref=ref, agent_sessions=[], force_heartbeat=False)
    assert prepared["heartbeat_sent"] is False
    assert adapter._next_project_heartbeat_seconds(project_ref=ref, sessions=[]) == 30    # the full interval
    clock[0] += 30
    assert adapter._next_project_heartbeat_seconds(project_ref=ref, sessions=[]) == 1     # due again, once


def _not_due_adapter(monkeypatch, projected, previous):
    adapter = _adapter(monkeypatch, True)
    for name, value in {"_session_report_delta": (projected, "s"), "_assignment_files_delta": (None, "f"),
                        "_store_reads_delta": (None, "r"), "_worker_info": ({}, False),
                        "_alias_request": ({}, False), "_workspace_report": ({}, False)}.items():
        setattr(adapter, name, lambda *args, _value=value, **kwargs: _value)
    adapter._assignment_files_signatures = {}
    adapter._project_heartbeat_wait = lambda **kwargs: 20.0          # not due for another 20 s
    adapter._compact_baselines = {("sessions", "work:project:p1"): previous}
    adapter._heartbeat_teams = lambda: (_ for _ in ()).throw(RuntimeError("built"))
    return adapter


ROW = {"session_id": SID, "state": "waiting", "presence": "available", "heartbeat_at": "2026-12-07T14:00:00Z",
       "last_inbox_check_at": "2026-12-07T14:00:00Z"}


def test_a_times_only_session_change_rides_the_next_heartbeat(monkeypatch):
    """dev-main, 7 Dec 2026: an agent's watch (or a Codex wake check) refreshes heartbeat_at and last_inbox_check_at
    every few seconds; each such change forced a whole cycle (Codex channels about every 7 s, against 30 s)."""

    newer = {**ROW, "heartbeat_at": "2026-12-07T14:00:07Z", "last_inbox_check_at": "2026-12-07T14:00:07Z"}
    adapter = _not_due_adapter(monkeypatch, [newer], [dict(ROW)])
    prepared = adapter._prepare_project_heartbeat(project_ref="work:project:p1", agent_sessions=[newer],
                                                  force_heartbeat=False)
    assert prepared["heartbeat_sent"] is False


@pytest.mark.parametrize("change", [{"state": "working"}, {"presence": "away"}, {"session_id": "other"}])
def test_any_other_session_change_still_forces_the_heartbeat(monkeypatch, change):
    adapter = _not_due_adapter(monkeypatch, [{**ROW, **change}], [dict(ROW)])
    with pytest.raises(RuntimeError, match="built"):
        adapter._prepare_project_heartbeat(project_ref="work:project:p1", agent_sessions=[{**ROW, **change}],
                                           force_heartbeat=False)


def test_without_an_acknowledged_baseline_a_session_change_forces_as_before(monkeypatch):
    adapter = _not_due_adapter(monkeypatch, [dict(ROW)], None)
    with pytest.raises(RuntimeError, match="built"):
        adapter._prepare_project_heartbeat(project_ref="work:project:p1", agent_sessions=[dict(ROW)],
                                           force_heartbeat=False)
