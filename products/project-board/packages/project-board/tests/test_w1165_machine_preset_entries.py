"""W1165 4c-1, pb's half: a journal entry of the repository preset may name a folder on a machine.

The board lets the journal entry be ``host:<machine id>`` with an absolute or ``~/`` path instead of a remote. That
entry is not a repository. pb keeps it as declared, logs it once per revision, and reads it apart from the
repositories (``machine_places``). So no reader of the preset clones, fetches, keys, pushes or reports it:
connect-project, workspace-report, the GitHub key and push, and the repository map.
"""

from __future__ import annotations

import asyncio
import functools
import logging
import shutil
from typing import Any

import pytest

from project_board.client import cli, github_key, project_connect, relay
from project_board.client.journals import RepositoryMap
from project_board.contract.portable_refs import is_machine_place_entry
from test_commit_identity import IdentityBoard, _host
from test_project_connect import GitHub
from test_workspace_report import _cli, _heartbeats, _remote

pytestmark = pytest.mark.skipif(
    not all(shutil.which(tool) for tool in ("git", "ssh", "ssh-keygen")), reason="needs git, ssh and ssh-keygen"
)

MACHINE_JOURNAL = {"alias": "steuer-journal", "url": "host:dev-main", "role": "journal", "path": "~/steuer/journals"}
PROJECT_ID = "demo-project-0a1b2c3d"


class MachineJournalBoard(IdentityBoard):
    """The project card lists a local work remote, a GitHub work repository and a journal kept on a machine."""

    async def action(self, *, object_ref: str, action: str, payload: dict[str, Any] | None = None) -> dict[str, Any]:
        answer = await super().action(object_ref=object_ref, action=action, payload=payload)
        if action == "worker.heartbeat" and (payload or {}).get("project_ref"):
            answer["object"]["assignment_project"]["repositories"] = [
                {"alias": "applications", "url": str(self.remote), "role": "work"},
                {"alias": "kdcube", "url": "git@github.com:kdcube/kdcube.git", "role": "work"},
                dict(MACHINE_JOURNAL),
            ]
        return answer


def _connected_host(tmp_path, monkeypatch):
    monkeypatch.setenv("GIT_CONFIG_GLOBAL", str(tmp_path / "no-global"))
    monkeypatch.setenv("GIT_CONFIG_NOSYSTEM", "1")
    identity, field, config, workspace = _host(tmp_path, monkeypatch)
    remote = _remote(tmp_path / "remotes", "applications")
    github = GitHub({"kdcube/kdcube": _remote(tmp_path / "remotes", "kdcube")})
    calls: list[list[str]] = []

    def runner(argv, cwd, timeout, env):
        calls.append(list(argv))
        return github(argv, cwd, timeout, env)

    monkeypatch.setattr(project_connect, "_run", runner)
    monkeypatch.setattr(cli, "build_workspace_report", functools.partial(
        cli.build_workspace_report, git=lambda args, cwd, timeout: runner(["git", *args], cwd, timeout, None)))
    board = MachineJournalBoard(identity.worker_name, remote)
    adapter = relay.ProblemBoardHostRelayAdapter(config=config, field=field, client=board)
    return identity, field, workspace, board, adapter, calls


def test_the_predicate_names_a_machine_entry_only():
    assert is_machine_place_entry(MACHINE_JOURNAL)
    assert not is_machine_place_entry({"alias": "a", "url": "git@github.com:o/r.git", "role": "journal"})
    assert not is_machine_place_entry({"alias": "a", "url": "/srv/git/r", "role": "work"})
    assert not is_machine_place_entry("host:dev-main")


def test_the_entry_is_kept_logged_once_and_read_apart_from_the_repositories(tmp_path, monkeypatch, caplog):
    identity, field, _, _, adapter, _ = _connected_host(tmp_path, monkeypatch)
    with caplog.at_level(logging.INFO, logger="problem_board.local.store"):
        asyncio.run(adapter.poll_attendances_once())
        asyncio.run(adapter.poll_attendances_once())
    record = field.read_project_repositories(PROJECT_ID)
    assert [row["alias"] for row in record["repositories"]] == ["applications", "kdcube"]
    assert [row["alias"] for row in record["machine_places"]] == ["steuer-journal"]
    logged = [entry.getMessage() for entry in caplog.records if "a journal kept on a machine" in entry.getMessage()]
    assert len(logged) == 1 and "machine=dev-main" in logged[0] and "steuer" not in logged[0].split("alias=")[0]
    assert "~/steuer/journals" not in logged[0]


def test_connect_project_and_the_workspace_report_never_touch_it(tmp_path, monkeypatch):
    identity, _, workspace, board, adapter, calls = _connected_host(tmp_path, monkeypatch)
    asyncio.run(adapter.poll_attendances_once())
    result = _cli(identity, "connect-project", "--ssh-dir", str(tmp_path / "ssh"))
    assert [row["alias"] for row in result["connected"]] == ["applications", "kdcube"]
    assert [row["alias"] for row in result["workspace_report"]["repositories"]] == ["applications", "kdcube"]
    assert not (workspace / "steuer-journal").exists()
    # the repository map has no working tree under the entry's alias
    assert not RepositoryMap.for_workspace(workspace).clone("steuer-journal").exists()
    assert not any("host:dev-main" in " ".join(call) or "steuer" in " ".join(call) for call in calls)
    reported = _cli(identity, "workspace-report")
    assert [row["alias"] for row in reported["repositories"]] == ["applications", "kdcube"]
    asyncio.run(adapter.poll_attendances_once())
    carried = _heartbeats(board)[-1]["workspace_report"]
    assert "steuer-journal" not in {row["alias"] for row in carried["repositories"]}


def test_the_github_key_and_push_never_name_it():
    # The key is chosen by the repository a remote names; a machine entry names none, so no key is ever asked for it.
    assert github_key.repository_name("host:dev-main") == ""
    assert github_key.repository_name(MACHINE_JOURNAL["url"]) == ""
