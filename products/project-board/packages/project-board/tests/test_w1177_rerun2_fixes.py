"""W1177: the client fixes from the end-to-end rerun 2 on dev-main (7 Dec 2026, about 04:20Z to 04:32Z).

(1) Claude Code's folder-trust question stopped Run's start before any board terminal existed; (2) the first prompt,
written after the variadic --disallowedTools, became deny rules; (3) the terminal refused an agent Run started after
the relay's terminal host was made (work_agent_terminal_agent_unknown); (4) Stop and the terminal said "not running"
because tmux names the wrapper shell, not the agent; (6) pb told an approved second person they still wait.
"""

from __future__ import annotations

import json
import os
import shlex
import subprocess
import sys
import time
from pathlib import Path
from types import SimpleNamespace

import pytest

from project_board.client import connect, machine_agents, machine_terminal


# --- (2) the first prompt after "--" ------------------------------------------------------------------------------

def test_the_first_prompt_follows_double_dash_so_no_option_swallows_it():
    line = machine_agents.run_script("claude-code")
    assert "--disallowedTools AskUserQuestion -- '" in line
    # Board Run adds scrollback and the first prompt to the dialog's manual launch line.
    quoted = "'" + machine_agents.RUN_PROMPT.replace("`", "\\`") + "'"
    expected = machine_agents.CLAUDE_TMUX.replace(
        " claude --add-dir", " CLAUDE_CODE_DISABLE_ALTERNATE_SCREEN=1 claude --add-dir", 1
    )
    assert line.replace(f" -- {quoted};", ";", 1) == expected


def test_claudes_argv_ends_options_before_the_prompt():
    # The tmux command's inner shell line, split as the shell would: the prompt is the word after "--".
    line = machine_agents.run_script("claude-code")
    inner = shlex.split(line)[-1]
    words = shlex.split(inner.split("&& env ", 1)[1].split(";", 1)[0])
    flags_end = words.index("--")
    assert words[flags_end - 2:flags_end] == ["--disallowedTools", "AskUserQuestion"]
    # shlex keeps the \\` the outer double quotes need; the shell itself turns it back into a backtick
    assert words[flags_end + 1].replace("\\`", "`") == machine_agents.RUN_PROMPT


# --- (1) folder trust recorded before the start -------------------------------------------------------------------

def test_run_records_the_agents_workspace_root_and_nothing_wider(tmp_path, monkeypatch):
    home = tmp_path / "home"
    account = home / ".claude-accounts" / "ana@example.com"
    root = home / ".kdcube" / "pb" / "workspaces"
    root.mkdir(parents=True)
    account.mkdir(parents=True)
    monkeypatch.setattr(Path, "home", classmethod(lambda cls: home))
    machine_agents.AgentRunner._accept_trust(account, str(root))
    projects = json.loads((account / ".claude.json").read_text(encoding="utf-8"))["projects"]
    assert projects[str(root)]["hasTrustDialogAccepted"] is True
    assert str(home / ".kdcube") not in projects          # review of #1259: never the whole ~/.kdcube
    from project_board.client.claude_settings import _trusted
    assert _trusted(projects, root / "ana-claude") == str(root)   # the new agent's own folder is covered
    assert _trusted(projects, home / ".kdcube" / "backups") == ""


def test_a_folder_its_person_marked_not_trusted_stays_so(tmp_path, monkeypatch):
    home = tmp_path / "home"
    account = home / ".claude-accounts" / "ana@example.com"
    root = home / ".kdcube" / "pb" / "workspaces"
    root.mkdir(parents=True)
    account.mkdir(parents=True)
    (account / ".claude.json").write_text(json.dumps(
        {"projects": {str(root): {"hasTrustDialogAccepted": False}}}), encoding="utf-8")
    monkeypatch.setattr(Path, "home", classmethod(lambda cls: home))
    machine_agents.AgentRunner._accept_trust(account, str(root))
    projects = json.loads((account / ".claude.json").read_text(encoding="utf-8"))["projects"]
    assert projects[str(root)]["hasTrustDialogAccepted"] is False


# --- (4) the agent found in the pane's process tree ---------------------------------------------------------------

def _fake_ps(table: str, pane_pid: int, current: str = "sh"):
    def run(argv):
        if argv[:2] == ["tmux", "list-panes"] and "#{pane_current_command}" in argv:
            return subprocess.CompletedProcess(argv, 0, f"{current}\n", "")
        if argv[:2] == ["tmux", "list-panes"] and "#{pane_pid}" in argv:
            return subprocess.CompletedProcess(argv, 0, f"{pane_pid}\n", "")
        if argv[0] == "ps":
            return subprocess.CompletedProcess(argv, 0, table, "")
        return subprocess.CompletedProcess(argv, 1, "", "")
    return run


def test_the_agent_under_the_wrapper_shell_is_found_in_the_process_tree():
    table = ("  100     1 sh -c mkdir -p x && cd x && env CLAUDE_CONFIG_DIR=a claude --add-dir y; exec $SHELL -l\n"
             "  101   100 /home/p/.local/bin/claude --add-dir /home/p/.kdcube --dangerously-skip-permissions\n"
             "  200     1 claude unrelated\n")
    tmux = machine_agents.Tmux(_fake_ps(table, 100))
    assert tmux.runs("$1", "claude") is True
    assert tmux.runs("$1", "codex") is False


def test_a_node_run_claude_counts_and_an_unrelated_claude_does_not():
    table = ("  100     1 zsh -l\n"
             "  101   100 node /usr/lib/node_modules/claude --resume x\n"
             "  300     1 claude elsewhere\n")
    assert machine_agents.Tmux(_fake_ps(table, 100, current="zsh")).runs("$1", "claude") is True
    table_without = "  100     1 zsh -l\n  300     1 claude elsewhere\n"
    assert machine_agents.Tmux(_fake_ps(table_without, 100, current="zsh")).runs("$1", "claude") is False


def test_a_real_process_tree_on_this_machine(tmp_path):
    # A real wrapper shell running a program named like the agent, found through ps from the shell's pid.
    # A link named like the agent, so argv[0] is the link's path, as for ~/.local/bin/claude; a link (never a copy)
    # keeps macOS's signature intact (a copied signed binary is killed at launch; review of #1259). Its target depends
    # on the platform, because each candidate refuses on one of them:
    # - macOS: the system sleep. A framework Python re-execs into Python.app, so ps would not show "claude".
    # - elsewhere: this test's own Python running a sleep. uutils' multi-call coreutils (GitHub's runner) refuses to
    #   run as "claude" ("Security violation: Requested utility `claude` does not match executable name": pb 0614).
    import shutil
    program = tmp_path / "claude"
    if sys.platform == "darwin":
        program.symlink_to(shutil.which("sleep"))
        command = f"{program} 30; exec sleep 30"
    else:
        program.symlink_to(sys.executable)
        command = f"{program} -c 'import time; time.sleep(30)'; exec sleep 30"
    wrapper = subprocess.Popen(["/bin/sh", "-c", command])
    try:
        for _ in range(50):
            ps = subprocess.run(["ps", "-A", "-o", "pid=,ppid=,args="], capture_output=True, text=True).stdout
            if any(str(program) in line and line.split()[1] == str(wrapper.pid) for line in ps.splitlines()):
                break
            time.sleep(0.1)

        def run(argv):
            if argv[:2] == ["tmux", "list-panes"] and "#{pane_current_command}" in argv:
                return subprocess.CompletedProcess(argv, 0, "sh\n", "")
            if argv[:2] == ["tmux", "list-panes"]:
                return subprocess.CompletedProcess(argv, 0, f"{wrapper.pid}\n", "")
            return subprocess.run(argv, capture_output=True, text=True)

        assert machine_agents.Tmux(run).runs("$1", "claude") is True
    finally:
        subprocess.run(["pkill", "-P", str(wrapper.pid)], check=False)
        wrapper.kill()
        wrapper.wait()


def test_stop_ends_an_agent_running_under_the_wrapper_shell(tmp_path):
    host = SimpleNamespace(field_root=str(tmp_path), allowed_roots=[str(tmp_path)],
                           workers=[SimpleNamespace(worker_name="claude-w", state="enabled", runtime_kind="claude-code",
                                                    working_directory=str(tmp_path), worker_alias="w")])

    class Shelled(machine_agents.Tmux):
        def __init__(self):
            self.alive, self.sent = True, []

        def has_session(self, target):
            return self.alive

        def name_of(self, session_id):
            return "w"

        def commands(self, session_id):
            return ["sh"]                      # what tmux names under the board's start lines

        def runs(self, session_id, program):
            return program == "claude"         # the process tree has it

        def send_exit(self, session_id, text):
            self.sent.append(text)
            self.alive = False

    tmux = Shelled()
    runner = machine_agents.AgentRunner(host, tmux=tmux, sleep=lambda s: None)
    runner.record.put("claude-w", {"session_id": "$3", "name": "w", "program": "claude", "folder": str(tmp_path)})
    request = machine_agents.request_from({"request_id": "req_stop1", "action": "stop", "worker_name": "claude-w"})
    assert runner.stop(request)["state"] in ("stopped", "ended")
    assert tmux.sent


# --- (3) the terminal host follows the relay's current config -----------------------------------------------------

def test_an_agent_enrolled_after_the_terminal_host_was_made_is_known_to_it(tmp_path):
    first = SimpleNamespace(field_root=str(tmp_path), allowed_roots=[str(tmp_path)], workers=[])
    terminals = machine_terminal.TerminalHost(first, lambda name: None)
    from project_board.contract.errors import DomainError
    with pytest.raises(DomainError):
        terminals.runner._channel("claude-new")
    later = SimpleNamespace(field_root=str(tmp_path), allowed_roots=[str(tmp_path)],
                            workers=[SimpleNamespace(worker_name="claude-new", state="enabled",
                                                     runtime_kind="claude-code")])
    terminals.use(later)
    assert terminals.runner._channel("claude-new").worker_name == "claude-new"


# --- (6) the second account is told it works, and about the shared login (W1301) -----------------------------------

def test_the_second_accounts_sentence_says_it_works_and_names_the_shared_login():
    from test_w1147_connect import FakeMachine
    from test_w1177_many_users import OLD, _join, _machine_with

    m = _machine_with(FakeMachine(targets=OLD), cards=[{"profile": "first", "host_id": "mint-box"}],
                      registered=[], withdrawn=[])

    async def register(config, join_id, slot_host=""):
        return {"machine": {"waiting_for_owner": False}, "projects": ["work:project:showcase"],
                "project_titles": ["Showcase"]}

    m.register = register
    result, said = _join(m)
    assert said[-2:] == ["Approved. This machine works on Showcase.", connect.SHARED_LOGIN]
    assert "Nothing runs for you" not in " ".join(said) and result["joined"] is True
