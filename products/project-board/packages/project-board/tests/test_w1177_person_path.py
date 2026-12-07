"""W1177: the relay finds the person's programs as their login shell would (dev-main, 7 Dec 2026).

A launchd or systemd relay has only the system folders on PATH, so Run and the terminal refused with
work_agent_run_runtime_missing although Claude Code was in ~/.local/bin and tmux in /opt/homebrew/bin. These tests put
the programs in folders outside the relay's PATH, as on that machine.
"""

from __future__ import annotations

import asyncio
import os
import shutil
import stat
import subprocess
import sys
from pathlib import Path
from types import SimpleNamespace

import pytest

from project_board.client import machine, machine_agents, machine_terminal, person_path
from project_board.contract.errors import DomainError

BARE = "/usr/bin:/bin"


def _program(folder: Path, name: str, body: str = "exit 0") -> Path:
    folder.mkdir(parents=True, exist_ok=True)
    path = folder / name
    path.write_text(f"#!/bin/sh\n{body}\n", encoding="utf-8")
    path.chmod(path.stat().st_mode | stat.S_IXUSR | stat.S_IXGRP | stat.S_IXOTH)
    return path


def _login_shell(tmp_path: Path, path_value: str, banner: str = "Welcome back!") -> Path:
    """A login shell whose profile sets PATH and prints a banner, as a person's zsh or bash may."""

    return _program(tmp_path / "shells", "personsh",
                    f'echo "{banner}"\nPATH="{path_value}"\nexport PATH\n'
                    'while [ "$#" -gt 1 ]; do shift; done\neval "$1"')


@pytest.fixture(autouse=True)
def _fresh_cache():
    person_path._cache.clear()
    yield
    person_path._cache.clear()


def test_the_login_shells_path_is_read_between_its_markers_whatever_it_prints(tmp_path):
    local = tmp_path / "home" / ".local" / "bin"
    shell = _login_shell(tmp_path, f"{local}:/opt/homebrew/bin:/usr/bin:/bin")
    assert person_path.login_shell_path(str(shell), environ={"PATH": BARE}) == f"{local}:/opt/homebrew/bin:/usr/bin:/bin"


def test_claude_and_tmux_outside_the_relays_path_are_found_through_the_login_shell(tmp_path):
    home = tmp_path / "home"
    local, brew = home / ".local" / "bin", tmp_path / "opt" / "homebrew" / "bin"
    _program(local, "claude")
    _program(brew, "tmux")
    shell = _login_shell(tmp_path, f"{local}:{brew}:/usr/bin:/bin")
    env = {"PATH": BARE, "HOME": str(home)}
    assert shutil.which("claude", path=BARE) is None and shutil.which("tmux", path=BARE) in (None, shutil.which("tmux"))
    value = person_path.person_path(shell=str(shell), environ=env)
    assert shutil.which("claude", path=value) == str(local / "claude")
    assert shutil.which("tmux", path=value) == str(brew / "tmux")
    assert value.split(os.pathsep)[:2] == [str(local), str(brew)]          # the login shell's order first


def test_a_shell_that_does_not_answer_falls_back_to_the_known_install_folders(tmp_path):
    home = tmp_path / "home"
    local = home / ".local" / "bin"
    _program(local, "claude")

    def silent(argv, **kwargs):
        raise subprocess.TimeoutExpired(argv, kwargs.get("timeout", 10))

    value = person_path.person_path(run=silent, shell="/bin/sh", environ={"PATH": BARE, "HOME": str(home)})
    assert value.split(os.pathsep)[:2] == ["/usr/bin", "/bin"]
    assert str(local) in value.split(os.pathsep)
    assert shutil.which("claude", path=value) == str(local / "claude")


def test_folders_are_absolute_and_kept_once():
    assert person_path.merge("/a:relative:/b", "/b:/c", "") == os.pathsep.join(["/a", "/b", "/c"])


def test_the_runner_finds_the_program_with_the_persons_path(tmp_path, monkeypatch):
    local = tmp_path / "home" / ".local" / "bin"
    claude = _program(local, "claude")
    monkeypatch.setattr(machine_agents, "person_path", lambda **kw: f"{local}{os.pathsep}{BARE}")
    monkeypatch.setenv("PATH", BARE)
    runner = machine_agents.AgentRunner(SimpleNamespace(field_root=str(tmp_path), workers=[], allowed_roots=[]))
    assert runner._resolve_program(["claude", "--resume", "x"], "claude-code") == [str(claude), "--resume", "x"]


def test_without_the_persons_path_the_runner_still_refuses_a_missing_program(tmp_path, monkeypatch):
    monkeypatch.setattr(machine_agents, "person_path", lambda **kw: BARE)
    runner = machine_agents.AgentRunner(SimpleNamespace(field_root=str(tmp_path), workers=[], allowed_roots=[]))
    with pytest.raises(DomainError) as refused:
        runner._resolve_program(["claude"], "claude-code")
    assert refused.value.code == "work_agent_run_runtime_missing"


@pytest.mark.parametrize("make", [machine_agents.Tmux, machine_terminal.TerminalTmux])
def test_tmux_runs_with_the_persons_path(make, monkeypatch):
    seen = []
    monkeypatch.setattr(person_path, "person_path", lambda: "/home/p/.local/bin:/opt/homebrew/bin:/usr/bin:/bin")
    monkeypatch.setattr(subprocess, "run", lambda argv, **kw: seen.append((argv, kw.get("env"))) or
                        subprocess.CompletedProcess(argv, 0, "tmux 3.4\n", ""))
    assert make().available()
    argv, env = seen[-1]
    assert argv[0] == "tmux" and env["PATH"] == "/home/p/.local/bin:/opt/homebrew/bin:/usr/bin:/bin"


def test_run_gives_the_agent_the_persons_path_after_the_programs_own_folder(tmp_path, monkeypatch):
    words = {}
    monkeypatch.setattr(machine_agents, "person_path", lambda **kw: "/opt/homebrew/bin:/usr/bin:/bin")
    # the PATH Run hands the board's start lines: the program's folder first, then the person's PATH, each once
    assert machine_agents.merge("/home/p/.local/bin", "/opt/homebrew/bin:/usr/bin:/bin:/home/p/.local/bin") == \
        "/home/p/.local/bin:/opt/homebrew/bin:/usr/bin:/bin"


def _presence_world(tmp_path, monkeypatch, refused_profile):
    from test_w1177_many_users import _config

    config = _config(tmp_path)
    machine.add_user(config, profile="second", host_id="mint-box-2")
    withdrawn = []

    async def withdraw(config_path, *, slot_host):
        withdrawn.append(slot_host)
        machine.remove_user(config_path, host_id=slot_host)

    monkeypatch.setattr(machine, "withdraw_machine_profile", withdraw)

    async def call(host, channel, action, object_ref, payload):
        if channel.profile == refused_profile:
            raise DomainError("work_machine_removed", "This machine was removed from the board.")
        return {"ok": True, "result": {"projects": [], "agent_requests": []}}

    return config, withdrawn, call


def test_a_second_persons_card_the_board_removed_is_withdrawn_from_the_machine(tmp_path, monkeypatch):
    config, withdrawn, call = _presence_world(tmp_path, monkeypatch, "second")
    presence = machine.Presence(clock=lambda: 1000.0)

    async def tick():
        await presence.tick(object(), config, call)

    asyncio.run(tick())
    assert withdrawn == ["mint-box-2"]
    assert [u["host_id"] for u in machine.read_users(config)] == []


def test_the_first_persons_card_is_never_withdrawn_by_presence(tmp_path, monkeypatch):
    config, withdrawn, call = _presence_world(tmp_path, monkeypatch, "first")
    presence = machine.Presence(clock=lambda: 1000.0)

    async def tick():
        await presence.tick(object(), config, call)

    asyncio.run(tick())
    assert withdrawn == []
    assert [u["host_id"] for u in machine.read_users(config)] == ["mint-box-2"]


def test_a_shell_that_times_out_leaves_nothing_it_started_behind(tmp_path, monkeypatch):
    # review of #1254: a slow startup file that starts a child must not leave it on the relay after the timeout
    marker = tmp_path / "child.pid"
    shell = _program(tmp_path / "shells", "slowsh", f'sleep 300 &\necho $! > "{marker}"\nsleep 300')
    monkeypatch.setattr(person_path, "SHELL_SECONDS", 1)
    assert person_path.login_shell_path(str(shell), environ={"PATH": BARE}) == ""
    child = int(marker.read_text().strip())
    import time
    for _ in range(50):
        try:
            os.kill(child, 0)
        except ProcessLookupError:
            break
        time.sleep(0.1)
    else:
        os.kill(child, 9)
        raise AssertionError("the shell's child outlived the timeout")


def test_a_program_installed_after_the_first_read_is_found_after_one_fresh_read(tmp_path, monkeypatch):
    local = tmp_path / "home" / ".local" / "bin"
    claude = _program(local, "claude")
    reads = []

    cached = {"value": BARE}   # the relay's first read, before claude was installed

    def path(refresh=False, **kw):
        reads.append(refresh)
        if refresh:   # a fresh read replaces the cached value, as person_path does
            cached["value"] = f"{local}{os.pathsep}{BARE}"
        return cached["value"]

    monkeypatch.setattr(machine_agents, "person_path", path)
    runner = machine_agents.AgentRunner(SimpleNamespace(field_root=str(tmp_path), workers=[], allowed_roots=[]))
    assert runner._resolve_program(["claude"], "claude-code") == [str(claude)]
    assert reads.count(True) == 1
