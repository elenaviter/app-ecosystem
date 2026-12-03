"""W1066 part 2: the card's files move into the package's project area, with real Git.

Design note and amendments on W1066 (reviewed by claude-app@e-home): plan by default; refuse what cannot move whole;
apply writes on a branch and never touches the card; nothing is lost; host: locations are not migrated.
"""

from __future__ import annotations

import json
import subprocess
from pathlib import Path, PurePosixPath
from types import SimpleNamespace

import pytest
import yaml

from project_board.client import cli, knowledge_install
from project_board.client import knowledge_migration as km
from project_board.client.project_area import read_project_area
from project_board.contract.errors import DomainError

TODAY = "2026-12-02"
FACTS = """# Project facts

Facts every agent needs.

## Deploy windows

Operator, verbatim (W100, 5 Oct): "windows only at night". See [the runbook](runbook.md).

## Repositories

| Alias | Role |
| --- | --- |
| apps | work |
"""
INDEX = """version: 1
hosts:
  - host_id: build-1
    agents: [alias]
    page: build-1.md
"""


def _git(repo: Path, *args: str) -> str:
    return subprocess.run(["git", *args], cwd=repo, check=True, capture_output=True, text=True).stdout


def _world(tmp_path: Path, *, skill: bool = False) -> tuple[Path, dict, dict]:
    workspace = tmp_path / "alias"
    repo = workspace / "apps"
    repo.mkdir(parents=True)
    _git(repo, "init", "-q", "-b", "main")
    _git(repo, "config", "user.email", "agent@example.test")
    _git(repo, "config", "user.name", "agent")
    proj = repo / "proj"
    (proj / "hosts").mkdir(parents=True)
    (proj / "instructions.md").write_text(
        "# Instructions\n\nRead [the facts](project-facts.md) first.\n\n"
        "The rules: [rules](repo:apps/playground/AGENTS.md), [web](https://example.test/a.md).\n",
        encoding="utf-8")
    (proj / "project-facts.md").write_text(FACTS, encoding="utf-8")
    (proj / "environment.md").write_text("# Environment\n\nAll hosts are Linux.\n", encoding="utf-8")
    (proj / "runbook.md").write_text("# Runbook\n\nRestart the relay.\n", encoding="utf-8")
    (proj / "hosts" / "hosts.yaml").write_text(INDEX, encoding="utf-8")
    (proj / "hosts" / "build-1.md").write_text("# build-1\n\nThe build machine.\n", encoding="utf-8")
    # The data location is the project root (project.yaml); the knowledge is under data/ (W1082 finding 1).
    data = repo / "projects" / "demo" / "data"
    (data / "ontology" / "product-tree").mkdir(parents=True)
    (data.parent / "project.yaml").write_text("knowledge:\n  namespace: demo\n", encoding="utf-8")
    (data / "ontology" / "product-tree" / "node.md").write_text(
        "---\nid: demo:ontology:product-tree\ntitle: Demo\nsummary: The product.\nstatus: draft\n---\n# Demo\n",
        encoding="utf-8")
    rows = [{"alias": "apps", "path": "proj/instructions.md", "purpose": "instructions"},
            {"alias": "apps", "path": "proj/project-facts.md", "purpose": "facts"},
            {"alias": "apps", "path": "proj/environment.md", "purpose": "environment"},
            {"alias": "apps", "path": "proj/runbook.md", "description": "How to restart the relay"},
            {"alias": "apps", "path": "proj/hosts/hosts.yaml", "description": "The hosts index"}]
    if skill:
        (proj / "skills").mkdir()
        (proj / "skills" / "SKILL.md").write_text("# A skill\n", encoding="utf-8")
        rows.append({"alias": "apps", "path": "proj/skills/SKILL.md"})
    _git(repo, "add", "-A")
    _git(repo, "commit", "-q", "-m", "seed")
    other = workspace / "ae"
    (other / "docs").mkdir(parents=True)
    _git(other, "init", "-q", "-b", "main")
    (other / "docs" / "env.md").write_text("# Platform notes\n\nSee [the guide](guide.md).\n", encoding="utf-8")
    (other / "docs" / "guide.md").write_text("# Guide\n", encoding="utf-8")
    _git(other, "add", "-A")
    _git(other, "-c", "user.email=a@example.test", "-c", "user.name=a", "commit", "-q", "-m", "seed")
    rows.append({"alias": "ae", "path": "docs/env.md", "description": "Platform notes"})
    return workspace, {"files": rows, "files_revision": 4}, {"location": "git:apps/projects/demo"}


def test_the_plan_maps_every_file_to_the_adopting_layout_and_writes_nothing(tmp_path):
    workspace, files, knowledge = _world(tmp_path)
    plan = km.plan_migration(str(workspace), files, knowledge)
    report = km.plan_report(plan)
    targets = {move["target"]: move["source"] for move in report["moves"]}
    assert targets == {
        "wiki/project/instructions.md": "apps/proj/instructions.md",
        "wiki/project/facts/overview.md": "apps/proj/project-facts.md",
        "wiki/project/facts/deploy-windows.md": "apps/proj/project-facts.md",
        "wiki/project/facts/repositories.md": "apps/proj/project-facts.md",
        "wiki/project/environment/overview.md": "apps/proj/environment.md",
        "wiki/project/runbook.md": "apps/proj/runbook.md",
        "wiki/project/env.md": "ae/docs/env.md",
        "wiki/project/environment/hosts/hosts.yaml": "apps/proj/hosts/hosts.yaml",
        "wiki/project/environment/build-1.md": "apps/proj/hosts/build-1.md",  # named by the index, moved with it
    }
    assert report["ready"] is True and report["namespace"] == "demo"
    assert report["nodes"] == ["ontology/product-tree/project/node.md", "ontology/product-tree/project/environment/node.md",
                               "ontology/product-tree/project/facts/node.md",
                               "ontology/product-tree/project/environment/hosts/node.md"]
    assert not (workspace / "apps" / "projects" / "demo" / "data" / "wiki").exists()
    assert km.verify(plan) == []


def test_links_follow_their_files_and_turn_back_exactly(tmp_path):
    workspace, files, knowledge = _world(tmp_path)
    plan = km.plan_migration(str(workspace), files, knowledge)
    instructions = next(t for t in plan.targets if t.path == PurePosixPath("wiki/project/instructions.md"))
    assert "[the facts](facts/overview.md)" in instructions.body  # a moved file: its new page
    deploy = next(t for t in plan.targets if t.path.name == "deploy-windows.md")
    assert "[the runbook](../runbook.md)" in deploy.body
    assert 'Operator, verbatim (W100, 5 Oct): "windows only at night"' in deploy.body  # rulings kept verbatim
    assert km.verify(plan) == []


@pytest.mark.parametrize(("change", "reason"), [
    ("dirty", "package_tree_dirty"), ("exists", "target_exists"), ("missing", "listed_file_missing")])
def test_what_cannot_move_whole_is_refused_by_name(tmp_path, change, reason):
    workspace, files, knowledge = _world(tmp_path)
    data = workspace / "apps" / "projects" / "demo" / "data"
    if change == "dirty":
        (data.parent / "project.yaml").write_text("knowledge:\n  namespace: other\n", encoding="utf-8")
    elif change == "exists":
        (data / "wiki" / "project").mkdir(parents=True)
        (data / "wiki" / "project" / "runbook.md").write_text("x", encoding="utf-8")
        _git(workspace / "apps", "add", "-A")
        _git(workspace / "apps", "commit", "-q", "-m", "a page already there")
    else:
        files["files"].append({"alias": "apps", "path": "proj/gone.md"})
    plan = km.plan_migration(str(workspace), files, knowledge)
    assert reason in {r["reason"] for r in plan.refusals}
    with pytest.raises(DomainError) as refused:
        km.apply_migration(plan, branch="knowledge-migrate/demo", today=TODAY, base="main")
    assert refused.value.code == "work_relay_knowledge_migration_refused"
    assert "knowledge-migrate/demo" not in _git(workspace / "apps", "branch")


def test_a_file_with_no_place_is_refused_never_dropped(tmp_path):
    workspace, files, knowledge = _world(tmp_path, skill=True)
    plan = km.plan_migration(str(workspace), files, knowledge)
    assert {"path": "apps/proj/skills/SKILL.md", "reason": "no_place_in_the_package"} in plan.refusals


@pytest.mark.parametrize(("location", "code"), [
    ("host:build-1:~/k", "work_relay_knowledge_migration_host_location"),
    ("", "work_relay_knowledge_migration_no_location"),
    ("git:apps/elsewhere", "work_relay_knowledge_migration_package_not_here")])
def test_only_a_git_package_in_this_clone_is_migrated(tmp_path, location, code):
    workspace, files, _ = _world(tmp_path)
    with pytest.raises(DomainError) as refused:
        km.plan_migration(str(workspace), files, {"location": location})
    assert refused.value.code == code


def test_apply_commits_on_a_branch_and_pb_then_reads_the_package(tmp_path):
    workspace, files, knowledge = _world(tmp_path)
    plan = km.plan_migration(str(workspace), files, knowledge)
    result = km.apply_migration(plan, branch="knowledge-migrate/demo", today=TODAY, base="main")
    repo = workspace / "apps"
    assert _git(repo, "rev-parse", "--abbrev-ref", "HEAD").strip() == "knowledge-migrate/demo"
    assert _git(repo, "status", "--porcelain").strip() == ""
    data = repo / "projects" / "demo" / "data"
    page = (data / "wiki" / "project" / "facts" / "deploy-windows.md").read_text(encoding="utf-8")
    meta = yaml.safe_load(page.split("---\n")[1])
    assert meta["id"] == "demo:wiki:project/facts/deploy-windows" and meta["status"] == "draft"
    assert meta["sources"][0].startswith("apps/proj/project-facts.md@") and meta["changed"][0]["date"] == TODAY
    root = yaml.safe_load((data / "ontology/product-tree/node.md").read_text(encoding="utf-8").split("---\n")[1])
    assert root["links"]["narrower"] == ["demo:ontology:product-tree/project"]
    node = yaml.safe_load((data / "ontology/product-tree/project/node.md").read_text(encoding="utf-8").split("---\n")[1])
    assert node["links"]["broader"] == ["demo:ontology:product-tree"]
    assert set(node["links"]["narrower"]) == {"demo:ontology:product-tree/project/facts",
                                               "demo:ontology:product-tree/project/environment"}
    assert json.loads(json.dumps(result["manifest"]))["schema"] == "pb.knowledge-migration.v1"
    # Part 1 reads what part 2 wrote.
    area = read_project_area(str(workspace), knowledge)
    assert [str(i.path) for i in area.read_first] == ["wiki/project/instructions.md", "wiki/project/facts/overview.md"]
    # After the merge (here: main fast-forwarded), every target is on the merged branch.
    _git(repo, "checkout", "-q", "main")
    assert km.merged_targets_missing(plan, "main")  # not merged yet
    _git(repo, "merge", "-q", "--ff-only", "knowledge-migrate/demo")
    assert km.merged_targets_missing(plan, "main") == []


def test_generated_front_matter_matches_the_package_article_schema(tmp_path):
    """Checked against the package's own schema when it is installed with pb; the shape is fixed otherwise."""
    jsonschema = pytest.importorskip("jsonschema")
    install = pytest.importorskip("pb_project_core")
    schema_path = Path(install.paths()["package_root"]) / "knowledge" / "schema" / "article.schema.json"
    if not schema_path.is_file():
        pytest.skip("the installed pb-project-core has no article schema at the expected place")
    schema = json.loads(schema_path.read_text(encoding="utf-8"))
    workspace, files, knowledge = _world(tmp_path)
    plan = km.plan_migration(str(workspace), files, knowledge)
    km.apply_migration(plan, branch="knowledge-migrate/demo", today=TODAY, base="main")
    for page in (workspace / "apps/projects/demo/data/wiki/project").rglob("*.md"):
        meta = yaml.safe_load(page.read_text(encoding="utf-8").split("---\n")[1])
        jsonschema.validate(meta, {**schema, "$ref": "#/$defs/wiki"})


def test_scheme_links_stay_byte_for_byte_and_other_repositories_get_repo_links_review_f1_f2(tmp_path):
    workspace, files, knowledge = _world(tmp_path)
    plan = km.plan_migration(str(workspace), files, knowledge)
    km.apply_migration(plan, branch="knowledge-migrate/demo", today=TODAY, base="main")
    data = workspace / "apps" / "projects" / "demo" / "data"
    instructions = (data / "wiki/project/instructions.md").read_text(encoding="utf-8")
    assert "[rules](repo:apps/playground/AGENTS.md)" in instructions and "[web](https://example.test/a.md)" in instructions
    env = (data / "wiki/project/env.md").read_text(encoding="utf-8")
    assert "[the guide](repo:ae/docs/guide.md)" in env and "../" not in env.split("---\n", 2)[2]
    assert km.verify(plan) == []


def test_the_moved_index_names_each_host_page_from_its_new_place_review_f3(tmp_path):
    workspace, files, knowledge = _world(tmp_path)
    plan = km.plan_migration(str(workspace), files, knowledge)
    km.apply_migration(plan, branch="knowledge-migrate/demo", today=TODAY, base="main")
    index_path = workspace / "apps/projects/demo/data/wiki/project/environment/hosts/hosts.yaml"
    for host in yaml.safe_load(index_path.read_text(encoding="utf-8"))["hosts"]:
        assert (index_path.parent / host["page"]).resolve().is_file(), host
    assert km.verify(plan) == []


def test_apply_starts_only_at_the_merged_branch_review_f4(tmp_path):
    workspace, files, knowledge = _world(tmp_path)
    repo = workspace / "apps"
    _git(repo, "checkout", "-q", "-b", "feature")
    (repo / "unrelated.txt").write_text("x", encoding="utf-8")
    _git(repo, "add", "-A")
    _git(repo, "commit", "-q", "-m", "unrelated work")
    plan = km.plan_migration(str(workspace), files, knowledge)
    with pytest.raises(DomainError) as refused:
        km.apply_migration(plan, branch="knowledge-migrate/demo", today=TODAY, base="main")
    assert refused.value.code == "work_relay_knowledge_migration_base"
    assert "knowledge-migrate/demo" not in _git(repo, "branch")




def test_the_namespace_is_read_from_data_project_yaml(tmp_path):
    """W1082 track A, section 2: the package's settings are data/project.yaml (the root copy only as a fallback)."""

    from project_board.client import knowledge_migration as km

    project = tmp_path / "projects" / "demo"
    (project / "data").mkdir(parents=True)
    (project / "data" / "project.yaml").write_text("knowledge:\n  namespace: quick\n", encoding="utf-8")
    (project / "project.yaml").write_text("knowledge:\n  namespace: stale\n", encoding="utf-8")
    assert km._namespace(project) == "quick"  # noqa: SLF001
    (project / "data" / "project.yaml").unlink()
    assert km._namespace(project) == "stale"  # noqa: SLF001 - a package laid out before the move
    (project / "project.yaml").unlink()
    assert km._namespace(project) == "knowledge"  # noqa: SLF001


@pytest.mark.parametrize(
    ("pin", "expected_code"),
    [
        ("0.2.1", "knowledge_release_verified"),
        ("0.2.0", "knowledge_release_mismatch"),
        ("", "knowledge_release_unpinned"),
        ("invalid-private-pin", "knowledge_release_invalid"),
    ],
)
def test_migration_reports_and_logs_the_core_release_without_writing(
    tmp_path, monkeypatch, capsys, pin, expected_code,
):
    workspace, files, knowledge = _world(tmp_path)
    channel = SimpleNamespace(working_directory=str(workspace), worker_alias="alias", worker_name="codex-test")
    config = SimpleNamespace(worker=lambda _identity: channel)
    field = SimpleNamespace(
        read_project_files=lambda _project, **_kwargs: {**files, "known": True},
        read_project_knowledge=lambda _project: {**knowledge, "known": True, "release": pin},
    )
    args = SimpleNamespace(project_ref="work:project:demo", apply=False)
    monkeypatch.setattr(cli, "agent_workspace", lambda *_args, **_kwargs: (workspace, "", ""))
    monkeypatch.setattr(cli, "_project_folder", lambda *_args: str(workspace))
    monkeypatch.setattr(knowledge_install, "resolve", lambda: SimpleNamespace(release="0.2.1"))
    repo = workspace / "apps"
    original_head = _git(repo, "rev-parse", "HEAD")

    monkeypatch.setattr(cli, "_worker_command", lambda _args: cli._knowledge_migrate(args, config, field, None))
    argv = ["worker", "knowledge-migrate", "--project-ref", args.project_ref]
    if expected_code == "knowledge_release_verified":
        assert cli.main([*argv, "--format", "json"]) == 0
        captured = capsys.readouterr()
        result = json.loads(captured.out)["result"]
        logged = json.loads(captured.err)
        assert not result["applied"] and result["ready"]
        assert logged["release"] == result["project_core_release"]["release"] == "0.2.1"
        assert logged["code"] == result["project_core_release"]["code"] == expected_code
        assert logged["reason"] == result["project_core_release"]["reason"]
        assert logged["step"] == "project_core_release_check"
        assert logged["worker_id"] == "codex-test" and logged["project_id"] == "demo"
    else:
        # Even apply must refuse before creating a branch or writing the clone.
        args.apply = True
        assert cli.main([*argv, "--apply", "--format", "brief"]) == 1
        captured = capsys.readouterr()
        logged_error = json.loads(captured.err)["error"]
        assert logged_error["code"] == expected_code
        assert expected_code in captured.out
        assert logged_error["message"] in captured.out
        details = logged_error["details"]
        assert (details["step"], details["project_id"], details["worker_id"]) == (
            "project_core_release_check", "demo", "codex-test",
        )
        assert "invalid-private-pin" not in captured.err + captured.out
        assert cli.main([*argv, "--apply", "--format", "json"]) == 1
        captured = capsys.readouterr()
        assert captured.out == ""
        assert json.loads(captured.err)["error"] == logged_error
    assert _git(repo, "rev-parse", "HEAD") == original_head
    assert _git(repo, "status", "--porcelain") == ""
