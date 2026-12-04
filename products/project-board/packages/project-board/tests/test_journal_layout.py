"""A journal home in a PM Center journals node keeps its entries flat and its plan export in data/plan.

A classic journal home keeps ``<home>/journal`` and ``<home>/plan``. A home at
``<project>/data/journals/<tree path>`` is a node of the product tree, and PM Center
refuses a file whose folder is not a node: its entries sit flat in the home and
its plan export in ``<project>/data/plan/<tree path>``. Both layouts are checked
through the same readers and writers.
"""

from __future__ import annotations

import subprocess
from pathlib import Path

import pytest
import yaml

from project_board.client.journal_layout import journal_layout
from project_board.client.journal_running import running_entry_path
from project_board.client.journals import JournalWorkspace, RepositoryMap
from project_board.client.plan_sync import plan_drift, sync_plan
from project_board.contract.plan_index import indexed_plan_item
from project_board.contract.portable_refs import parse_repository_ref
from project_board.contract.plan_nodes import make_plan_node_ref

PROJECT_REF = "work:project:project-one"
ENTRY = "work:journal:20261204T120000Z:journal_0123456789abcdef0123456789abcdef:relay-heartbeat"
CLASSIC_HOME = "projects/project-one"
NODE_HOME = "projects/project-one/data/journals/problem-board"


def _git(repo: Path, *args: str) -> str:
    result = subprocess.run(["git", "-C", str(repo), "-c", "user.name=example-worker",
                             "-c", "user.email=t@example.invalid", *args], capture_output=True, text=True)
    assert result.returncode == 0, result.stderr
    return result.stdout.strip()


@pytest.fixture(autouse=True)
def _git_identity(monkeypatch: pytest.MonkeyPatch) -> None:
    """The plan sync commits on its own; it needs an identity on a host with none."""

    for role in ("AUTHOR", "COMMITTER"):
        monkeypatch.setenv(f"GIT_{role}_NAME", "example-worker")
        monkeypatch.setenv(f"GIT_{role}_EMAIL", "t@example.invalid")


@pytest.fixture
def repo(tmp_path: Path) -> Path:
    path = tmp_path / "journal-repo"
    path.mkdir()
    _git(path, "init", "-q", "-b", "main")
    _git(path, "commit", "-q", "--allow-empty", "-m", "root")
    return path


def _workspace(tmp_path: Path, repo: Path, home: str) -> JournalWorkspace:
    workspace = JournalWorkspace(tmp_path / "workspace", RepositoryMap.from_mapping({"journals": str(repo)}))
    workspace.reconcile(
        {"project_ref": PROJECT_REF, "journal_home_ref": f"repo:journals/{home}",
         "project_artifact_ref": "", "revision": 1},
        create_home=True,
    )
    return workspace


def test_the_layout_follows_where_the_home_sits(tmp_path: Path) -> None:
    classic = journal_layout(tmp_path / CLASSIC_HOME, CLASSIC_HOME)
    assert (classic.entries, classic.plan, classic.tree_node) == (
        tmp_path / CLASSIC_HOME / "journal", tmp_path / CLASSIC_HOME / "plan", False)
    node = journal_layout(tmp_path / NODE_HOME, NODE_HOME)
    assert (node.entries, node.plan, node.tree_node) == (
        tmp_path / NODE_HOME, tmp_path / "projects/project-one/data/plan/problem-board", True)
    deeper_home = "projects/project-one/data/journals/problem-board/relay"
    deeper = journal_layout(tmp_path / deeper_home, deeper_home)
    assert deeper.plan == tmp_path / "projects/project-one/data/plan/problem-board/relay"
    assert str(node.entries_relative) == "." and str(classic.entries_relative) == "journal"


def test_a_clone_under_some_data_journals_folder_keeps_its_classic_homes(tmp_path: Path) -> None:
    clone = tmp_path / "home/u/data/journals/applications"
    layout = journal_layout(clone / "projects/p1", "projects/p1")
    assert (layout.tree_node, layout.entries, layout.plan) == (
        False, clone / "projects/p1/journal", clone / "projects/p1/plan")
    assert not journal_layout(clone / "data/journals/x", "data/journals/x").tree_node  # no project folder


def test_a_running_entry_is_flat_in_a_tree_node_and_nested_in_a_classic_home() -> None:
    assert running_entry_path(feature="board/relay", month="2026-12") == "journal/features/board/relay/2026-12.md"
    assert running_entry_path(feature="board/relay", month="2026-12", tree_node=True) == "board-relay-2026-12.md"


@pytest.mark.parametrize(("home", "entries", "flat_hint"), [
    (CLASSIC_HOME, f"{CLASSIC_HOME}/journal", False),
    (NODE_HOME, NODE_HOME, True),
])
def test_context_indexing_and_search_use_the_homes_entries_folder(
    tmp_path: Path, repo: Path, home: str, entries: str, flat_hint: bool
) -> None:
    workspace = _workspace(tmp_path, repo, home)
    context = workspace.context(PROJECT_REF)
    assert Path(context["local_journal_directory"]) == repo / entries
    assert context["journal_authoring"]["directory_ref"] == f"repo:journals/{entries}"
    assert ("no year or month subfolders" in context["journal_authoring"]["rule"]) is flat_hint

    metadata = {"entry_ref": ENTRY, "project_ref": PROJECT_REF, "worker_name": "codex-api",
                "recorded_at": "2026-12-04T12:00:00Z", "title": "Relay heartbeat carries the host id"}
    (repo / entries / "relay-heartbeat.md").write_text(
        "---\n" + yaml.safe_dump(metadata, sort_keys=False) + "---\n\nThe heartbeat names its host.\n",
        encoding="utf-8")
    _git(repo, "add", "-A")
    _git(repo, "commit", "-q", "-m", "journal")

    entry = workspace.index_entry(project_ref=PROJECT_REF,
                                  repository_journal_ref=f"repo:journals/{entries}/relay-heartbeat.md")
    assert entry["entry_ref"] == ENTRY
    found = workspace.search("heartbeat")
    assert [hit["entry_ref"] for hit in found] == [ENTRY]
    home_ref = parse_repository_ref(f"repo:journals/{home}")
    assert workspace._journal_paths(repo / home, home_ref) == [repo / entries / "relay-heartbeat.md"]


def _index(revision: int = 1) -> dict:
    source = {
        "item_id": "i0",
        "item_ref": make_plan_node_ref(timestamp="20261204T120000Z", key="W1", semantic_name="Relay heartbeat"),
        "item_key": "W1", "title": "Relay heartbeat", "description": "The heartbeat names its host.",
        "acceptance": ["The host id is in the heartbeat"], "tags": ["plan"], "keywords": ["relay"],
        "attachment_refs": [], "status": "todo", "revision": 1, "assignee": "",
        "updated_at": "2026-12-04T12:00:00Z",
    }
    return {"schema": "problem-board.plan-index.v2", "project_ref": PROJECT_REF, "plan_revision": revision,
            "generation_token": f"generation-{revision}", "items": [indexed_plan_item(source, ordinal=0)]}


@pytest.mark.parametrize(("home", "plan"), [
    (CLASSIC_HOME, f"{CLASSIC_HOME}/plan"),
    (NODE_HOME, "projects/project-one/data/plan/problem-board"),
])
def test_the_plan_export_is_written_and_read_in_the_homes_plan_folder(
    repo: Path, home: str, plan: str
) -> None:
    journal_home = repo / home
    journal_home.mkdir(parents=True)
    result = sync_plan(journal_home, _index())
    assert result.changed
    committed = set(_git(repo, "show", "--name-only", "--format=", "HEAD").splitlines())
    assert f"{plan}/index.json" in committed and f"{plan}/index.md" in committed
    assert any(name.startswith(f"{plan}/nodes/") for name in committed)
    assert all(name.startswith(f"{plan}/") for name in committed)
    assert plan_drift(journal_home, _index())["in_sync"]
    assert not plan_drift(journal_home, _index(revision=2))["in_sync"]
    assert not sync_plan(journal_home, _index()).changed
