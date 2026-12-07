"""W1177: rerun 5 on pb 2026.12.07.1953 (7 Dec 2026).

(1) A Claude Code session resumed from the board had no mail watch (its Monitor ended with the old process) and nothing
restarted it, so it didn't wake for board mail. Board Resume now gives Claude Code one short line to restart the watch;
Codex gets none (the relay's queue wake reaches it).
(2) The coordinator's decision after #1264: the terminal's screen and keys pause when the active pane's foreground
process group doesn't hold the agent, so a sudo or ssh password prompt the agent starts is never shown or typed into;
Tmux.runs (the whole tree) stays for Stop.
"""

from __future__ import annotations

import subprocess

from project_board.client import machine_agents, machine_terminal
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


# --- (2) the screen and keys follow the pane's foreground process group --------------------------------------------

def _tmux(table: str, pane_pid: int = 100):
    def run(argv, stdin=None):
        if argv[:2] == ["tmux", "display-message"] and argv[-1] == "#{pane_pid}":
            return subprocess.CompletedProcess(argv, 0, f"{pane_pid}\n", "")
        if argv[0] == "ps":
            return subprocess.CompletedProcess(argv, 0, table, "")
        return subprocess.CompletedProcess(argv, 1, "", "")
    tmux = machine_terminal.TerminalTmux(run)
    tmux._front_group = lambda pid: -1               # these fake tables aren't in /proc: ps's tpgid decides
    return tmux


#        pid  ppid  pgid tpgid args
RUN = ("  100     1   100   100 sh -c mkdir -p x && cd x && env CLAUDE_CONFIG_DIR=a claude --add-dir y; exec $SHELL -l\n"
       "  101   100   100   100 /home/p/.local/bin/claude --add-dir /home/p/.kdcube --dangerously-skip-permissions\n")


def test_the_wrapper_shell_and_the_agent_in_one_group_are_live():
    assert _tmux(RUN).in_front("$1", "claude") is True


def test_resumes_version_named_binary_leading_the_group_is_live():
    table = ("  100     1   100   100 /home/p/.local/share/claude/versions/2.1.337 --resume s\n"
             "  140   100   140   100 /bin/bash -c git status\n")    # a tool command in its own background group
    assert _tmux(table).in_front("$1", "2.1.337") is True
    table = ("  100     1   100   100 /home/p/.local/bin/claude --resume s --dangerously-skip-permissions\n"
             "  140   100   140   100 /bin/bash -c git status\n")
    assert _tmux(table).in_front("$1", "claude") is True


def _prompt(pid: int, args: str) -> str:
    """Run's two processes, and a child of the agent in a foreground group of its own that owns the terminal."""
    return (f"  100     1   100   {pid} sh -c env CLAUDE_CONFIG_DIR=a claude --add-dir y; exec $SHELL -l\n"
            f"  101   100   100   {pid} /home/p/.local/bin/claude --add-dir /home/p/.kdcube\n"
            f"  {pid}   101   {pid}   {pid} {args}\n")


def test_a_child_in_its_own_foreground_group_pauses_it():
    assert _tmux(_prompt(150, "sudo -S whoami")).in_front("$1", "claude") is False
    assert _tmux(_prompt(151, "ssh build-host")).in_front("$1", "claude") is False


def test_an_agent_outside_the_active_panes_tree_does_not_count():
    table = ("  100     1   100   100 zsh -l\n"
             "  300     1   100   100 claude elsewhere\n")        # same numbers, not a child of the pane
    assert _tmux(table).in_front("$1", "claude") is False


def test_no_pane_or_no_terminal_group_is_not_in_front():
    assert _tmux(RUN, pane_pid=999).in_front("$1", "claude") is False
    no_terminal = ("  100     1   100    -1 sh -c claude --add-dir y\n"
                   "  101   100   100    -1 /home/p/.local/bin/claude --add-dir y\n")
    assert _tmux(no_terminal).in_front("$1", "claude") is False


def test_stop_still_finds_the_agent_anywhere_in_the_tree():
    # Stop keeps Tmux.runs: a password prompt in front doesn't hide the agent from Stop.
    table = _prompt(150, "sudo -S whoami")
    plain = "\n".join(" ".join([*line.split(None, 4)[:2], line.split(None, 4)[4]]) for line in table.splitlines())

    def run(argv):
        if argv[:2] == ["tmux", "list-panes"] and "#{pane_current_command}" in argv:
            return subprocess.CompletedProcess(argv, 0, "sudo\n", "")
        if argv[:2] == ["tmux", "list-panes"]:
            return subprocess.CompletedProcess(argv, 0, "100\n", "")
        return subprocess.CompletedProcess(argv, 0, plain + "\n", "")
    assert machine_agents.Tmux(run).runs("$1", "claude") is True


# --- the operator's live Resume (10:55Z): the folders of the recorded line are trusted first ------------------------

def test_resume_trusts_exactly_the_folders_its_recorded_line_names(tmp_path, monkeypatch):
    trusted = []
    monkeypatch.setattr(machine_agents.AgentRunner, "_accept_trust",
                        staticmethod(lambda account, folder: trusted.append((str(account), folder))))
    runner = machine_agents.AgentRunner.__new__(machine_agents.AgentRunner)
    argv = ["env", "CLAUDE_CONFIG_DIR=/home/ana/.claude-accounts/ana", "/home/ana/.local/bin/claude", "--resume", "s",
            "--add-dir", "/home/ana/.kdcube/pb/workspaces/one", "--add-dir", "/home/ana/.kdcube",
            "--add-dir", "relative/ignored", "--dangerously-skip-permissions"]
    runner._trust_resume_folders(argv, "/home/ana/.kdcube/pb/workspaces/one", {})
    assert trusted == [("/home/ana/.claude-accounts/ana", "/home/ana/.kdcube/pb/workspaces/one"),
                       ("/home/ana/.claude-accounts/ana", "/home/ana/.kdcube")]


def test_resume_without_an_account_folder_trusts_nothing(monkeypatch):
    trusted = []
    monkeypatch.setattr(machine_agents.AgentRunner, "_accept_trust",
                        staticmethod(lambda account, folder: trusted.append(folder)))
    runner = machine_agents.AgentRunner.__new__(machine_agents.AgentRunner)
    runner._trust_resume_folders(["claude", "--resume", "s", "--add-dir", "/x"], "/w", {})
    assert trusted == []
    runner._trust_resume_folders(["claude", "--add-dir", "/x"], "/w", {"CLAUDE_CONFIG_DIR": "/acct"})
    assert trusted == ["/w", "/x"]


def test_resume_never_trusts_a_folder_that_contains_home(tmp_path, monkeypatch):
    # Review of #1279: '--add-dir /' or '/Users' would trust the whole disk, or every user's home, in that account.
    home = tmp_path / "Users" / "ana"
    (home / ".kdcube").mkdir(parents=True)
    monkeypatch.setattr(machine_agents.Path, "home", classmethod(lambda cls: home))
    trusted = []
    monkeypatch.setattr(machine_agents.AgentRunner, "_accept_trust",
                        staticmethod(lambda account, folder: trusted.append(folder)))
    runner = machine_agents.AgentRunner.__new__(machine_agents.AgentRunner)
    runner._trust_resume_folders(["claude", "--add-dir", "/", "--add-dir", str(tmp_path / "Users"),
                                  "--add-dir", str(home), "--add-dir", str(home / ".kdcube")],
                                 str(home / ".kdcube"), {"CLAUDE_CONFIG_DIR": "/acct"})
    assert trusted == [str(home / ".kdcube")]
