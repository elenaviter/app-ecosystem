"""W1177: the cost of the terminal's foreground check (claude-e-main's review of #1270, 7 Dec 2026).

in_front read the whole process table on every screen tick and every input: about 55 ms with 989 processes on dev-main,
some 1/6 of a core per open terminal. It now keeps a "yes" while the pane's terminal has the same foreground group
(the pane process's tpgid: /proc on Linux, one small ps on macOS) and the agent's process is still in it, for at most
FRONT_RECHECK_SECONDS, and reads the table again otherwise. A "no" is never kept, so a password prompt or an exited
agent is seen at the next tick. Where /proc is missing (macOS) one ``ps -o tpgid= -p`` (about 2 ms) reads the group.
"""

from __future__ import annotations

import subprocess

import pytest

from project_board.client import machine_terminal, person_path


def _own_runner(argv, stdin=None):
    # Never the default runner: it reads the person's PATH and caches it for the process, and later tests stub tmux
    # through PATH (claude-e-main's return of #1272 at 1d0f5307: 6 Run tests failed after this file on macOS).
    return subprocess.run(list(argv), capture_output=True, text=True)


@pytest.fixture(autouse=True)
def _person_path_untouched():
    before = dict(person_path._cache)
    yield
    person_path._cache.clear()
    person_path._cache.update(before)

#        pid  ppid  pgid tpgid args
RUN = ("  100     1   100   100 sh -c env CLAUDE_CONFIG_DIR=a claude --add-dir y; exec $SHELL -l\n"
       "  101   100   100   100 /home/p/.local/bin/claude --add-dir /home/p/.kdcube\n")


class World:
    def __init__(self, table: str = RUN, front: int = 100):
        self.table, self.front, self.ps, self.now = table, front, 0, 1000.0
        self.groups = {100: 100, 101: 100}
        self.tmux = machine_terminal.TerminalTmux(self.run)
        self.tmux.clock = lambda: self.now
        self.tmux._front_group = lambda pid: self.front if pid == 100 else -1
        self.tmux._group_of = lambda pid: self.groups.get(pid, -1)

    def run(self, argv, stdin=None):
        if argv[:2] == ["tmux", "display-message"]:
            return subprocess.CompletedProcess(argv, 0, "100\n", "")
        if argv[0] == "ps":
            self.ps += 1
            return subprocess.CompletedProcess(argv, 0, self.table, "")
        return subprocess.CompletedProcess(argv, 1, "", "")


def test_a_live_agent_reads_the_process_table_once_not_every_tick():
    world = World()
    assert all(world.tmux.in_front("$1", "claude") for _ in range(30))
    assert world.ps == 1


def test_a_password_prompt_taking_the_foreground_pauses_at_the_next_tick():
    world = World()
    assert world.tmux.in_front("$1", "claude") is True
    world.table = RUN.replace("   100 sh", "   150 sh").replace("   100 /home", "   150 /home") \
        + "  150   101   150   150 sudo -S whoami\n"
    world.front = 150                                 # the prompt's own group owns the terminal
    assert world.tmux.in_front("$1", "claude") is False
    assert world.ps == 2


def test_no_is_never_kept():
    world = World(front=150, table=RUN + "  150   101   150   150 sudo -S whoami\n")
    assert world.tmux.in_front("$1", "claude") is False
    assert world.tmux.in_front("$1", "claude") is False
    assert world.ps == 2


def test_an_agent_that_exits_is_seen_at_the_next_tick_though_the_group_stays():
    # Run's start lines exec a login shell when the agent ends; it may lead the same group, so tcgetpgrp alone can't
    # tell: the remembered agent pid has left the group.
    world = World()
    assert world.tmux.in_front("$1", "claude") is True
    del world.groups[101]
    world.table = "  100     1   100   100 zsh -l\n"
    assert world.tmux.in_front("$1", "claude") is False


def test_the_table_is_read_again_after_the_recheck_time():
    world = World()
    world.tmux.in_front("$1", "claude")
    world.now += machine_terminal.FRONT_RECHECK_SECONDS + 0.1
    assert world.tmux.in_front("$1", "claude") is True
    assert world.ps == 2


def test_an_unreadable_terminal_reads_the_table_every_time():
    world = World()
    world.tmux._front_group = lambda pid: -1
    assert world.tmux.in_front("$1", "claude") and world.tmux.in_front("$1", "claude")
    assert world.ps == 2


def test_the_real_foreground_group_reader():
    import os
    import sys

    assert machine_terminal.TerminalTmux(_own_runner)._front_group(2 ** 22 + 12345) == -1   # no such process
    if not sys.platform.startswith("linux"):
        pytest.skip("/proc is Linux's")
    # the same number ps -o tpgid gives for this process (-1 under a runner without a terminal)
    ps = subprocess.run(["ps", "-o", "tpgid=", "-p", str(os.getpid())], capture_output=True, text=True).stdout.strip()
    assert machine_terminal.TerminalTmux(_own_runner)._front_group(os.getpid()) == int(ps)


def test_without_proc_one_small_ps_reads_the_group_and_the_cache_holds(tmp_path, monkeypatch):
    # macOS (dev-main): no /proc, so ps -o tpgid= -p <pane pid> reads the group; the whole table is read once.
    monkeypatch.setattr(machine_terminal, "PROC_ROOT", tmp_path / "no-proc")
    calls = []

    def run(argv, stdin=None):
        calls.append(argv)
        if argv[:2] == ["tmux", "display-message"]:
            return subprocess.CompletedProcess(argv, 0, "100\n", "")
        if argv == ["ps", "-o", "tpgid=", "-p", "100"]:
            return subprocess.CompletedProcess(argv, 0, "  100\n", "")
        if argv[0] == "ps":
            return subprocess.CompletedProcess(argv, 0, RUN, "")
        return subprocess.CompletedProcess(argv, 1, "", "")

    tmux = machine_terminal.TerminalTmux(run)
    tmux._group_of = lambda pid: 100 if pid in (100, 101) else -1
    assert all(tmux.in_front("$1", "claude") for _ in range(10))
    assert sum(1 for argv in calls if argv[:2] == ["ps", "-A"]) == 1
    assert sum(1 for argv in calls if argv[:3] == ["ps", "-o", "tpgid="]) == 10


def test_the_real_small_ps_gives_this_processs_group(tmp_path, monkeypatch):
    import os

    monkeypatch.setattr(machine_terminal, "PROC_ROOT", tmp_path / "no-proc")
    ps = subprocess.run(["ps", "-o", "tpgid=", "-p", str(os.getpid())], capture_output=True, text=True).stdout.strip()
    assert machine_terminal.TerminalTmux(_own_runner)._front_group(os.getpid()) == int(ps)
