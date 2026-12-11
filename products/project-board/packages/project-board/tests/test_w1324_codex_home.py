"""A manual Codex setup installs and checks the worker skill in the selected account home."""

from __future__ import annotations

from pathlib import Path

import pytest

from project_board.client.cli import build_parser
from project_board.client.procedures import install_agent_procedure, verify_agent_procedure
from project_board.contract.errors import DomainError


def test_codex_account_home_is_the_only_install_and_verify_destination(tmp_path: Path) -> None:
    home = tmp_path / "home"
    account = home / ".codex-accounts" / "second@example.com"
    [installed] = install_agent_procedure(["codex"], home=home, codex_home=account)

    assert installed["path"] == str(account / "skills" / "problem-board-worker" / "SKILL.md")
    assert installed["state"] == "installed"
    assert not (home / ".codex" / "skills").exists()
    assert verify_agent_procedure(["codex"], home=home, codex_home=account)[0]["state"] == "current"
    assert verify_agent_procedure(["codex"], home=home)[0]["state"] != "current"


def test_codex_home_is_absolute_and_available_on_all_procedure_commands(tmp_path: Path) -> None:
    for command in ("install", "verify", "show"):
        args = build_parser().parse_args([
            "procedure", command, "--target", "codex", "--codex-home", str(tmp_path / "second")
        ])
        assert args.codex_home == str(tmp_path / "second")

    with pytest.raises(DomainError) as refused:
        verify_agent_procedure(["codex"], home=tmp_path, codex_home="relative/home")
    assert refused.value.code == "work_agent_procedure_path_invalid"


def test_a_codex_session_checks_the_home_it_started_in(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    account = tmp_path / ".codex-accounts" / "second@example.com"
    monkeypatch.setenv("CODEX_HOME", str(account))

    [installed] = install_agent_procedure(["codex"])
    assert installed["path"] == str(account / "skills" / "problem-board-worker" / "SKILL.md")
    assert verify_agent_procedure(["codex"])[0]["state"] == "current"
