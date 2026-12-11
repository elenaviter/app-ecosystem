"""W1236: pb keyring unlock, without a real keyring daemon (every system call is a recorded fake)."""

from __future__ import annotations

import subprocess
from types import SimpleNamespace

import pytest

from project_board.client import keyring_unlock
from project_board.client.prerequisites import Probes
from project_board.contract.errors import DomainError

SECRET = "correct horse battery staple"


def _probes(states, *, system="Linux", desktop=False, daemon=True):
    states = list(states)

    def run(command, *args, **kwargs):   # loginctl for the desktop check
        if command[:2] == ["loginctl", "show-user"]:
            return SimpleNamespace(returncode=0, stdout="c1" if desktop else "")
        if command[:2] == ["loginctl", "show-session"]:
            return SimpleNamespace(returncode=0, stdout="Type=wayland\nActive=yes\nUser=1000")
        return SimpleNamespace(returncode=1, stdout="")

    return Probes(system=lambda: system, keyring_state=lambda: states.pop(0) if len(states) > 1 else states[0],
                  uid=lambda: 1000, run=run, which=lambda name: f"/usr/bin/{name}" if daemon else None)


class Calls:
    def __init__(self):
        self.commands, self.inputs, self.killed, self.kwargs = [], [], [], []

    def run(self, command, *args, **kwargs):
        self.commands.append(list(command))
        self.inputs.append(kwargs.get("input"))
        self.kwargs.append(kwargs)
        if command[0] == "pgrep":
            return SimpleNamespace(returncode=0, stdout="4242\n4243\n")
        return SimpleNamespace(returncode=0, stdout="", stderr=b"")

    def kill(self, pid, sig):
        self.killed.append(pid)


def _unlock(probes, calls, *, password=SECRET, restart=lambda: {"restarted": True}):
    now = [0.0]

    def sleep(seconds):   # the wait advances its own clock, so a store that never opens ends at the deadline
        now[0] += seconds

    return keyring_unlock.unlock(restart_relay=restart, probes=probes, read_password=lambda prompt: password,
                                 run=calls.run, kill=calls.kill, sleep=sleep, clock=lambda: now[0])


def test_a_locked_store_is_unlocked_in_its_own_session_with_the_password_only_on_stdin(caplog):
    calls = Calls()
    caplog.set_level("INFO")
    result = _unlock(_probes([(False, "the store is locked"), (True, "usable")]), calls)
    assert result["state"] == "unlocked" and result["relay"] == "restarted"
    start = next(c for c in calls.commands if "--unlock" in c)
    assert start[:2] == ["setsid", "-f"] and SECRET not in " ".join(start)          # never on a command line
    assert calls.inputs[calls.commands.index(start)] == SECRET.encode()            # only on its standard input
    kwargs = calls.kwargs[calls.commands.index(start)]
    assert kwargs["stdout"] is subprocess.DEVNULL and kwargs["stderr"] is subprocess.DEVNULL   # no pipes to wait on
    assert calls.killed == [4242, 4243]                                            # leftover daemons by exact PID
    assert ["systemctl", "--user", "stop", *keyring_unlock.UNITS] in calls.commands
    assert SECRET not in caplog.text and SECRET not in str(result)                 # never logged or returned


def test_an_already_usable_store_and_an_empty_password_change_nothing():
    calls = Calls()
    assert _unlock(_probes([(True, "usable")]), calls)["state"] == "already_usable"
    assert _unlock(_probes([(False, "locked")]), calls, password="")["state"] == "nothing_changed"
    assert calls.commands == []


def test_a_desktop_session_is_never_replaced():
    calls = Calls()
    with pytest.raises(DomainError) as refused:
        _unlock(_probes([(False, "locked")], desktop=True), calls)
    assert refused.value.code == "keyring_unlock_desktop_session" and calls.commands == []


def test_a_wrong_password_says_so_and_resets_nothing():
    calls = Calls()
    with pytest.raises(DomainError) as refused:
        _unlock(_probes([(False, "locked")]), calls)
    assert refused.value.code == "keyring_unlock_still_locked"
    assert "nothing was reset" in str(refused.value)
    assert not any("reset" in " ".join(c) or "rm" == c[0] for c in calls.commands)


def test_no_relay_service_or_a_failed_restart_still_reports_the_unlock():
    calls = Calls()
    alone = _unlock(_probes([(False, "locked"), (True, "usable")]), calls, restart=None)
    assert alone["relay"] == "not_installed" and "start the relay" in alone["message"]

    def fails():
        raise DomainError("work_relay_service_not_installed", "no unit")

    failed = _unlock(_probes([(False, "locked"), (True, "usable")]), calls, restart=fails)
    assert failed["relay"] == "restart_failed" and "pb relay-service restart" in failed["message"]


def test_not_linux_has_nothing_to_unlock():
    calls = Calls()
    assert _unlock(_probes([(False, "locked")], system="Darwin"), calls)["state"] == "not_needed"
    assert calls.commands == []


def test_the_command_is_registered():
    from project_board.client import cli

    parser = cli.build_parser() if hasattr(cli, "build_parser") else None
    if parser is None:
        pytest.skip("no parser factory to inspect")
    args = parser.parse_args(["keyring", "unlock"])
    assert args.command == "keyring" and args.keyring_command == "unlock"


def test_a_linux_machine_reports_the_one_line_that_unlocks_it_from_another_computer():
    from pathlib import Path

    from project_board.client import pb_report

    line = pb_report.unlock_command(system="Linux", user="elena", host="spark1.local",
                                    launcher=Path("/home/elena/.local/bin/pb"))
    assert line == "ssh -t elena@spark1 /home/elena/.local/bin/pb keyring unlock"
    assert pb_report.unlock_command(system="Darwin", user="elena", host="mac") == ""
    # never quoted: a quoted part could carry an ssh option that runs a command on the person's own computer
    for user, host, launcher in (("a b", "h", "/x/pb"), ("-oProxyCommand=sh", "h", "/x/pb"), ("u", "h;rm", "/x/pb"),
                                 ("u", "h", "/x y/pb"), ("u", "-oX", "/x/pb"), ("u", "h", "x/pb"), ("u=1", "h", "/x/pb")):
        assert pb_report.unlock_command(system="Linux", user=user, host=host, launcher=Path(launcher)) == "", user



def test_the_person_reads_one_sentence_not_an_envelope(monkeypatch, capsys):
    from project_board.client import cli

    monkeypatch.delenv("PB_FORMAT", raising=False)
    monkeypatch.setattr(cli, "_keyring_command", lambda args: {"state": "unlocked", "message": "The store is unlocked."})
    assert cli.main(["keyring", "unlock"]) == 0
    assert capsys.readouterr().out == "The store is unlocked.\n"

    def refuses(args):
        raise DomainError("keyring_unlock_still_locked", "The store is still locked; nothing was reset.")

    monkeypatch.setattr(cli, "_keyring_command", refuses)
    assert cli.main(["keyring", "unlock"]) == 1
    out = capsys.readouterr()
    assert out.out == "" and out.err == "The store is still locked; nothing was reset.\n"
