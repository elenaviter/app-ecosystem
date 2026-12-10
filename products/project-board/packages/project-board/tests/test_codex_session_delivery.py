"""Codex wake delivery resolves the executable installed by host setup."""

from __future__ import annotations

import os
from pathlib import Path

from project_board.client import session_delivery


def test_relay_finds_the_documented_user_node_codex_install(
    tmp_path: Path, monkeypatch
) -> None:
    home = tmp_path / "home"
    executable = home / ".local" / "node" / "bin" / "codex"
    executable.parent.mkdir(parents=True)
    executable.write_text("#!/bin/sh\n", encoding="utf-8")
    executable.chmod(0o755)
    monkeypatch.setenv("HOME", str(home))
    monkeypatch.setenv("PATH", str(tmp_path / "service-path-without-codex"))
    real_is_file = Path.is_file
    monkeypatch.setattr(
        Path,
        "is_file",
        lambda path: real_is_file(path) if path == executable else False,
    )

    assert session_delivery._codex_executable() == executable

    command_path = session_delivery._command_environment(executable)["PATH"]
    assert command_path.split(os.pathsep)[0] == str(executable.parent)


THREAD = "01a25f07-f9c9-7503-8cbb-035c0d5b9e2d"


def _rollout(codex_home: Path, thread_id: str = THREAD) -> None:
    day = codex_home / "sessions" / "2026" / "12" / "10"
    day.mkdir(parents=True)
    (day / f"rollout-2026-12-10T09-18-07-{thread_id}.jsonl").write_text("{}\n", encoding="utf-8")


def test_a_thread_on_a_per_account_home_is_reached_in_that_home(tmp_path: Path, monkeypatch) -> None:
    """An agent the board's Run started keeps its thread under ~/.codex-accounts/<email>: the queue, its
    reconciliation and the quota read run with that CODEX_HOME, or the app-server can't find the thread."""

    home = tmp_path / "home"
    account = home / ".codex-accounts" / "ana@example.com"
    _rollout(account)
    (home / ".codex").mkdir(parents=True)
    monkeypatch.setenv("HOME", str(home))
    monkeypatch.delenv("CODEX_HOME", raising=False)
    executable = tmp_path / "codex"

    assert session_delivery._command_environment(executable, THREAD)["CODEX_HOME"] == str(account)


def test_the_relays_own_home_comes_first_and_an_unknown_thread_changes_nothing(tmp_path: Path, monkeypatch) -> None:
    home = tmp_path / "home"
    _rollout(home / ".codex")
    _rollout(home / ".codex-accounts" / "ana@example.com")
    monkeypatch.setenv("HOME", str(home))
    monkeypatch.delenv("CODEX_HOME", raising=False)
    executable = tmp_path / "codex"

    assert session_delivery._command_environment(executable, THREAD)["CODEX_HOME"] == str(home / ".codex")
    other = "0b0b0b0b-0000-4000-8000-000000000000"
    assert "CODEX_HOME" not in session_delivery._command_environment(executable, other)
    assert "CODEX_HOME" not in session_delivery._command_environment(executable)


def test_a_thread_id_is_never_a_pattern_and_a_linked_account_is_never_searched(tmp_path: Path, monkeypatch) -> None:
    home = tmp_path / "home"
    elsewhere = tmp_path / "elsewhere"
    _rollout(elsewhere)
    (home / ".codex-accounts").mkdir(parents=True)
    (home / ".codex-accounts" / "linked@example.com").symlink_to(elsewhere)
    monkeypatch.setenv("HOME", str(home))
    monkeypatch.delenv("CODEX_HOME", raising=False)
    executable = tmp_path / "codex"

    assert "CODEX_HOME" not in session_delivery._command_environment(executable, THREAD)
    assert "CODEX_HOME" not in session_delivery._command_environment(executable, "*")
    assert "CODEX_HOME" not in session_delivery._command_environment(executable, "../*/x")


def test_a_linked_account_root_is_never_searched(tmp_path: Path, monkeypatch) -> None:
    home = tmp_path / "home"
    elsewhere = tmp_path / "elsewhere"
    _rollout(elsewhere / "ana@example.com")
    home.mkdir()
    (home / ".codex-accounts").symlink_to(elsewhere)
    monkeypatch.setenv("HOME", str(home))
    monkeypatch.delenv("CODEX_HOME", raising=False)

    assert "CODEX_HOME" not in session_delivery._command_environment(tmp_path / "codex", THREAD)
