"""W1177: Add a machine checks tmux, so Run works on a machine added with nothing set by hand.

The operator, 6 Dec 2026, relayed by the coordinator: "this is onboarding stuff. how new user will get this". Agents
started from the board run in tmux. On a Mac with Homebrew the person is offered the install in their own terminal; on
Linux they get the install line and nothing runs sudo. The machine connects either way, and Run says what is missing.
"""
from __future__ import annotations

import logging

from project_board.client import connect


def _machine(*, system, have=(), answer=False, installs=None, os_release=""):
    present = set(have)
    calls = installs if installs is not None else []

    def install(argv):
        calls.append(list(argv))
        if argv == ["brew", "install", "tmux"] and "brew-works" in present:
            present.add("tmux")
            return 0
        return 1

    asked = []
    machine = connect.Machine(pb=None, targets=lambda: [], channel_profile=lambda _c: "", authorize=None,
                              complete=None, session=lambda: None, hostname=lambda: "Box",
                              system=lambda: system, which=lambda name: f"/bin/{name}" if name in present else None,
                              ask=lambda question: asked.append(question) or answer, install=install,
                              os_release=lambda: os_release)
    return machine, calls, asked


def _run(machine):
    said = []
    connect._tmux_ready(machine, said.append, "-")
    return said


def test_nothing_is_said_or_run_when_tmux_is_there():
    machine, calls, asked = _machine(system="Darwin", have={"tmux", "brew"})
    assert _run(machine) == [] and calls == [] and asked == []


def test_a_mac_with_homebrew_installs_it_when_the_person_says_yes(caplog):
    caplog.set_level(logging.INFO, logger="project_board.relay.connect")
    machine, calls, asked = _machine(system="Darwin", have={"brew", "brew-works"}, answer=True)
    assert _run(machine) == [connect.TMUX_INSTALLED]
    assert calls == [["brew", "install", "tmux"]] and asked == [connect.TMUX_ASK]
    assert "outcome=installed" in caplog.text and "step=tmux" in caplog.text


def test_a_mac_installs_nothing_without_a_yes_and_says_the_line():
    machine, calls, _asked = _machine(system="Darwin", have={"brew"}, answer=False)
    assert _run(machine) == [connect.TMUX_MAC] and calls == []


def test_a_failed_install_is_logged_and_the_line_is_said(caplog):
    caplog.set_level(logging.INFO, logger="project_board.relay.connect")
    machine, calls, _asked = _machine(system="Darwin", have={"brew"}, answer=True)
    assert _run(machine) == [connect.TMUX_MAC] and calls == [["brew", "install", "tmux"]]
    assert "code=work_connect_tmux_install_failed" in caplog.text


def test_a_mac_without_homebrew_is_not_asked():
    machine, calls, asked = _machine(system="Darwin", have=set(), answer=True)
    assert _run(machine) == [connect.TMUX_MAC] and calls == [] and asked == []


def test_linux_gets_its_install_line_and_nothing_runs():
    machine, calls, asked = _machine(system="Linux", answer=True, os_release="ID=ubuntu\n")
    assert _run(machine) == ["Agents started from the board need tmux. Install it with: sudo apt install -y tmux"]
    assert calls == [] and asked == []
    other, _calls, _asked = _machine(system="Linux", os_release="ID=arch\n")
    assert "with this system's package manager" in _run(other)[0]


def test_no_one_is_asked_when_the_line_came_on_standard_input(monkeypatch):
    class _Pipe:
        def isatty(self):
            return False

    monkeypatch.setattr(connect.sys, "stdin", _Pipe())
    assert connect._ask_yes(connect.TMUX_ASK) is False
