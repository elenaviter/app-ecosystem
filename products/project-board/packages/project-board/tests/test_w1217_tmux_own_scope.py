"""W1217: a board-started agent's tmux server lives outside the relay's systemd control group.

8 Dec 2026 about 00:52Z on Mint: switching pb restarted the relay's systemd user unit, systemd stopped the unit's
whole control group (KillMode=control-group), which held the tmux server the relay had started, and the board-started
claude-test died with it. A tmux call that may start the server now runs in a transient scope of its own; a server
already inside the relay's cgroup is moved out; macOS and a relay outside systemd are unchanged.
"""

from __future__ import annotations

import subprocess

from project_board.client import machine_agents as ma

SERVICE = "/user.slice/user-1001.slice/user@1001.service/app.slice/kdcube-problem-board-relay-4efa1fc75d76.service"
CGROUP_TEXT = f"0::{SERVICE}\n"


class Calls:
    def __init__(self, answers=None):
        self.argv, self.answers = [], list(answers or [])

    def __call__(self, argv):
        self.argv.append(list(argv))
        if self.answers:
            code, out, err = self.answers.pop(0)
        else:
            code, out, err = 0, "$7\n", ""
        return subprocess.CompletedProcess(list(argv), code, stdout=out, stderr=err)


def _tmux(calls, *, cgroup=SERVICE, systemd_run="/usr/bin/systemd-run", probe=True):
    ma._scope_probe = probe
    tmux = ma.Tmux(run=calls)
    tmux._cgroup = lambda: cgroup
    tmux._which = lambda name: systemd_run if name == "systemd-run" else None
    return tmux


def test_the_service_cgroup_is_read_from_proc_self():
    assert ma._own_service_cgroup(lambda path: CGROUP_TEXT) == SERVICE
    assert ma._own_service_cgroup(lambda path: "0::/user.slice/user-1001.slice/session-2.scope\n") == ""
    assert ma._own_service_cgroup(lambda path: (_ for _ in ()).throw(OSError("macOS"))) == ""


def test_a_session_start_runs_in_its_own_scope_under_a_systemd_relay():
    calls = Calls()
    assert _tmux(calls).start("claude-one", "/w", ["claude", "--resume", "s"]) == "$7"
    argv = calls.argv[0]
    assert argv[:5] == ["systemd-run", "--user", "--scope", "--quiet", "--collect"]
    assert argv[5].startswith("--unit=pb-tmux-session-") and argv[6] == "--"
    assert argv[7:10] == ["tmux", "new-session", "-d"]


def test_the_boards_start_lines_run_in_their_own_scope_too():
    calls = Calls([(0, "", ""), (0, "$9\n", "")])
    assert _tmux(calls).start_shell("claude-one", "tmux new-session -d -s \"$ALIAS\" claude", {"ALIAS": "claude-one"}) == "$9"
    assert calls.argv[0][0] == "systemd-run" and calls.argv[0][7:9] == ["env", "ALIAS=claude-one"]
    assert calls.argv[1][:2] == ["tmux", "display-message"]          # reading the id needs no scope


def test_outside_systemd_or_without_systemd_run_nothing_changes():
    for tmux in (_tmux(Calls(), cgroup=""), _tmux(Calls(), systemd_run=None)):
        tmux.start("claude-one", "/w", ["claude"])
        assert tmux._run.argv[0][:2] == ["tmux", "new-session"]


def test_when_no_scope_can_be_made_tmux_runs_as_before_and_it_is_said_once(caplog):
    """claude-e-main's review of #1314: systemd-run's own errors never name it, so a probe decides, once."""

    ma._scope_probe = None
    calls = Calls([(1, "", "Failed to connect to user scope bus via local transport: No such file or directory"),
                   (0, "$4\n", ""), (0, "$5\n", "")])
    caplog.set_level("WARNING", logger=ma.logger.name)
    tmux = _tmux(calls, probe=None)
    assert tmux.start("claude-one", "/w", ["claude"]) == "$4"
    assert tmux.start("claude-two", "/w", ["claude"]) == "$5"
    assert calls.argv[0] == ["systemd-run", "--user", "--scope", "--quiet", "--collect", "--", "true"]   # the probe, once
    assert calls.argv[1][:2] == ["tmux", "new-session"] and calls.argv[2][:2] == ["tmux", "new-session"]
    assert [r.getMessage() for r in caplog.records if "scope_unavailable" in r.getMessage()] == [
        "Problem Board machine agent outcome=scope_unavailable code=work_agent_tmux_scope_failed step=probe"]


def test_a_working_probe_is_made_once_and_every_start_is_scoped():
    calls = Calls([(0, "", ""), (0, "$4\n", ""), (0, "$5\n", "")])
    tmux = _tmux(calls, probe=None)
    tmux.start("claude-one", "/w", ["claude"])
    tmux.start("claude-two", "/w", ["claude"])
    assert calls.argv[0][-1] == "true" and calls.argv[1][0] == "systemd-run" and calls.argv[2][0] == "systemd-run"
    assert len(calls.argv) == 3


def test_a_tmux_failure_inside_the_scope_is_not_retried_outside_it():
    calls = Calls([(1, "", "duplicate session: claude-one")])
    try:
        _tmux(calls).start("claude-one", "/w", ["claude"])
    except Exception as exc:  # noqa: BLE001
        assert getattr(exc, "code", "") == "work_agent_run_tmux_failed"
    assert len(calls.argv) == 1


def test_a_server_inside_the_relays_cgroup_is_moved_into_a_scope():
    calls = Calls([(0, "1036652\n", "")])
    busctl = Calls([(0, "o \"/org/freedesktop/systemd1/job/1\"\n", "")])
    outcome = _tmux(calls).rescue_server(busctl=busctl, read=lambda path: CGROUP_TEXT)
    assert outcome == "moved"
    argv = busctl.argv[0]
    assert argv[:7] == ["busctl", "--user", "call", "org.freedesktop.systemd1", "/org/freedesktop/systemd1",
                        "org.freedesktop.systemd1.Manager", "StartTransientUnit"]
    assert argv[8].startswith("pb-tmux-server-") and argv[8].endswith(".scope")
    assert argv[-3:] == ["1", "1036652", "0"]


def test_a_server_elsewhere_or_no_server_is_left_alone():
    elsewhere = "0::/user.slice/user-1001.slice/user@1001.service/app.slice/tmux-spawn-1.scope\n"
    busctl = Calls()
    assert _tmux(Calls([(0, "77\n", "")])).rescue_server(busctl=busctl, read=lambda path: elsewhere) == "not_ours"
    assert _tmux(Calls([(1, "", "no server running")])).rescue_server(busctl=busctl) == ""
    assert _tmux(Calls(), cgroup="").rescue_server(busctl=busctl) == ""
    assert busctl.argv == []
