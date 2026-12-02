"""W1060: moving an agent's first project into <alias>/<project>/, with real Git worktrees.

The move takes the project's clones, wt/, rv/ and scratch/, repairs every moved
worktree link (also for a clone that stays in the common folder), and takes the
project's files block out of the common AGENTS.md. Without apply it only plans;
it refuses whole while a worktree has uncommitted changes.
"""

from __future__ import annotations

import subprocess
from pathlib import Path

import pytest

from project_board.client.workspace_instructions import BEGIN, END
from project_board.client.workspace_migration import apply_migration, migration_plan
from project_board.contract.errors import DomainError

PROJECT = "work:project:alpha"


def _git(cwd: Path, *args: str) -> str:
    return subprocess.run(["git", *args], cwd=str(cwd), check=True, capture_output=True, text=True,
                          env={"GIT_AUTHOR_NAME": "t", "GIT_AUTHOR_EMAIL": "t@example.test",
                               "GIT_COMMITTER_NAME": "t", "GIT_COMMITTER_EMAIL": "t@example.test",
                               "HOME": str(cwd), "PATH": "/usr/bin:/bin"}).stdout


def _clone(path: Path) -> Path:
    path.mkdir(parents=True)
    _git(path, "init", "-q", "-b", "main")
    (path / "README").write_text("x\n")
    _git(path, "add", "README")
    _git(path, "commit", "-q", "-m", "first")
    return path


@pytest.fixture
def common(tmp_path: Path) -> Path:
    root = tmp_path / "ops"
    app = _clone(root / "app")
    _git(app, "worktree", "add", "-q", "-b", "w1", str(root / "wt" / "w1"))
    other = _clone(root / "other")  # a repository this project does not list
    _git(other, "worktree", "add", "-q", "-b", "o1", str(root / "wt" / "o1"))
    (root / "scratch" / "run").mkdir(parents=True)
    (root / "AGENTS.md").write_text(f"my own notes\n\n{BEGIN} project=alpha files_revision=1 -->\nblock\n{END}\n")
    return root


def test_the_plan_moves_nothing_and_lists_what_would_move(common):
    plan = migration_plan(common, PROJECT, ["app", "missing"])
    assert plan["moves"] == ["app", "wt", "scratch"] and plan["refusals"] == []
    assert plan["project_folder"] == str(common / "alpha")
    assert (common / "app").is_dir() and not (common / "alpha").exists()


def test_apply_moves_the_project_and_keeps_every_worktree_working(common):
    result = apply_migration(common, PROJECT, ["app"])
    folder = common / "alpha"
    assert result["applied"] is True
    assert (folder / "app").is_dir() and (folder / "wt" / "w1").is_dir() and (folder / "scratch" / "run").is_dir()
    assert not (common / "app").exists() and not (common / "wt").exists()
    # The moved clone and its moved worktree know each other at their new paths.
    assert str(folder / "wt" / "w1") in _git(folder / "app", "worktree", "list")
    assert _git(folder / "wt" / "w1", "rev-parse", "--abbrev-ref", "HEAD").strip() == "w1"
    # A clone that stays behind still finds its worktree, now under the project folder.
    assert (common / "other").is_dir()
    assert str(folder / "wt" / "o1") in _git(common / "other", "worktree", "list")
    assert _git(folder / "wt" / "o1", "rev-parse", "--abbrev-ref", "HEAD").strip() == "o1"
    # The common folder keeps the person's own text, not the project's block.
    assert (common / "AGENTS.md").read_text() == "my own notes\n"


def test_work_in_progress_refuses_the_whole_move(common):
    (common / "wt" / "w1" / "README").write_text("changed\n")
    plan = migration_plan(common, PROJECT, ["app"])
    assert {"path": str(common / "wt" / "w1"), "reason": "uncommitted_changes"} in plan["refusals"]
    with pytest.raises(DomainError) as refused:
        apply_migration(common, PROJECT, ["app"])
    assert refused.value.code == "work_relay_workspace_migration_refused"
    assert (common / "app").is_dir() and not (common / "alpha").exists()  # nothing moved


def test_a_name_already_in_the_project_folder_refuses(common):
    (common / "alpha" / "scratch").mkdir(parents=True)
    plan = migration_plan(common, PROJECT, ["app"])
    assert {"path": "scratch", "reason": "exists_in_project_folder"} in plan["refusals"]


def test_a_failed_repair_records_the_layout_and_a_rerun_completes_it(common, monkeypatch):
    """Review F2: everything moved, a repair failed; the same command run again repairs it."""

    from project_board.client import workspace_migration

    real = workspace_migration._git
    calls = {"fail": True}

    def flaky(*args, cwd):
        if args[:2] == ("worktree", "repair") and calls["fail"]:
            raise subprocess.CalledProcessError(1, ["git", *args], stderr="fatal: simulated")
        return real(*args, cwd=cwd)

    monkeypatch.setattr(workspace_migration, "_git", flaky)
    recorded = []
    with pytest.raises(DomainError) as incomplete:
        apply_migration(common, PROJECT, ["app"], record_layout=lambda: recorded.append("per_project"))
    assert incomplete.value.code == "work_relay_workspace_migration_incomplete"
    assert recorded == ["per_project"]  # context follows the clones already
    folder = common / "alpha"
    assert (folder / "app").is_dir() and (folder / "wt" / "w1").is_dir()
    assert str(folder / "wt" / "w1") not in _git(folder / "app", "worktree", "list")  # still the old link
    # The rerun finds nothing to move and repairs the clones already in the project folder.
    calls["fail"] = False
    rerun = apply_migration(common, PROJECT, ["app"], record_layout=lambda: recorded.append("per_project"))
    assert rerun["moves"] == []
    assert str(folder / "wt" / "w1") in _git(folder / "app", "worktree", "list")
    assert _git(folder / "wt" / "w1", "rev-parse", "--abbrev-ref", "HEAD").strip() == "w1"
    assert str(folder / "wt" / "o1") in _git(common / "other", "worktree", "list")


def test_a_failed_move_puts_back_what_moved(common, monkeypatch):
    from project_board.client import workspace_migration

    real = workspace_migration.os.replace

    def failing(src, dst):
        if Path(src).name == "scratch":
            raise OSError(13, "denied", str(src))
        return real(src, dst)

    monkeypatch.setattr(workspace_migration.os, "replace", failing)
    recorded = []
    with pytest.raises(DomainError) as refused:
        apply_migration(common, PROJECT, ["app"], record_layout=lambda: recorded.append("x"))
    assert refused.value.code == "work_relay_workspace_migration_refused"
    assert (common / "app").is_dir() and (common / "wt" / "w1").is_dir() and (common / "scratch").is_dir()
    assert not (common / "alpha" / "app").exists() and recorded == []


@pytest.mark.skipif(not Path("/proc/self/cwd").exists(), reason="reads /proc")
def test_a_live_process_in_a_moved_path_refuses(common):
    process = subprocess.Popen(["sleep", "30"], cwd=str(common / "wt" / "w1"))
    try:
        plan = migration_plan(common, PROJECT, ["app"])
        live = [item for item in plan["refusals"] if item["reason"] == "live_process_inside"]
        assert live and live[0]["path"] == f"pid {process.pid} (sleep)"
        with pytest.raises(DomainError):
            apply_migration(common, PROJECT, ["app"])
        assert (common / "app").is_dir()
    finally:
        process.kill()
        process.wait()
