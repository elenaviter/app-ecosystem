"""W1082 track B: agents read their project files from the Core at its default branch's newest commit.

``relay_core_view.context_snapshot`` resolves through the console's resolver (the card-listed HTTPS origin, its
default branch) and keeps a view under ``<workspace>/.pb/context/<project>/``; ``pb worker context`` renders the
block from it, never from the clone's working tree, and shows any refusal with its code.
"""

from __future__ import annotations

import asyncio
import os
import subprocess
import time
from pathlib import Path
from types import SimpleNamespace

import pytest

from project_board.client import cli
from project_board.client import relay_core_view as cv
from project_board.client.cli import _core_context_resolver, _project_files_block

HTTPS = "https://github.com/example/apps.git"
REPOSITORY = "example/apps"
LOCATION = "git:apps/projects/demo"
CLAUDE = SimpleNamespace(runtime_kind="claude-code", worker_alias="alias")
INSTRUCTIONS = "---\nsummary: What every agent reads first\n---\n# Instructions\n\nRead [the rules](rules.md).\n"
RULES = "---\nsummary: House rules\n---\n# Rules\n"
SKILL = "---\nname: route-work\nsummary: How the coordinator routes work\n---\n# Route work\n"


def _git(*args: str, cwd: Path) -> str:
    return subprocess.run(["git", *args], cwd=str(cwd), check=True, capture_output=True, text=True).stdout.strip()


def _commit(seed: Path, files: dict[str, str | None], message: str) -> str:
    for relative, text in files.items():
        target = seed / relative
        if text is None:
            target.unlink()
            continue
        target.parent.mkdir(parents=True, exist_ok=True)
        target.write_text(text, encoding="utf-8")
    _git("add", "-A", cwd=seed)
    _git("-c", "user.name=t", "-c", "user.email=t@example.com", "commit", "-q", "-m", message, cwd=seed)
    _git("push", "-q", "origin", "HEAD:main", cwd=seed)
    return _git("rev-parse", "HEAD", cwd=seed)


@pytest.fixture()
def world(tmp_path, monkeypatch):
    """workspace/apps clones a remote whose Core then moves on; the clone's working tree is behind and dirty."""

    remote = tmp_path / "remote.git"
    _git("init", "-q", "--bare", "-b", "main", str(remote), cwd=tmp_path)
    seed = tmp_path / "seed"
    _git("clone", "-q", str(remote), str(seed), cwd=tmp_path)
    _git("checkout", "-q", "-b", "main", cwd=seed)
    _commit(seed, {"projects/demo/data/project.yaml": "knowledge:\n  namespace: demo\n",
                   "projects/demo/data/wiki/project/instructions.md": "---\nsummary: old\n---\n# Old\n"}, "first")
    workspace = tmp_path / "alias"
    workspace.mkdir()
    clone = workspace / "apps"
    _git("clone", "-q", str(remote), str(clone), cwd=tmp_path)
    # Fetches go over HTTPS only (W416): the origin is an HTTPS address mapped to the local bare repository.
    _git("remote", "set-url", "origin", HTTPS, cwd=clone)
    _git("config", f"url.{remote}.insteadOf", HTTPS, cwd=clone)
    monkeypatch.setattr(cv, "GIT_ALLOWED_PROTOCOLS", "https:file")
    monkeypatch.setattr(cv, "TEST_REWRITE_TARGETS", frozenset({str(remote)}))
    newest = _commit(seed, {
        "projects/demo/data/wiki/project/instructions.md": INSTRUCTIONS,
        "projects/demo/data/wiki/project/rules.md": RULES,
        "projects/demo/data/skills/coordinator/project/route-work/SKILL.md": SKILL,
        "projects/demo/notes.txt": "not context\n",
    }, "second")
    instructions = clone / "projects" / "demo" / "data" / "wiki" / "project" / "instructions.md"
    instructions.write_text("---\nsummary: dirty\n---\n# Dirty working tree\n", encoding="utf-8")
    return SimpleNamespace(workspace=workspace, clone=clone, seed=seed, remote=remote, newest=newest)


def _snapshot(world, core_path="projects/demo", repository=REPOSITORY):
    return asyncio.run(cv.context_snapshot(clone=world.clone, core_path=core_path,
                                           state_root=world.workspace / ".pb", project_id="demo",
                                           expected_repository=repository))


def _knowledge():
    return {"known": True, "location": LOCATION, "release": "0.2.3", "keeper_host": "", "knowledge_revision": 4}


def _block(world, resolver, revision=5):
    return _project_files_block(str(world.workspace), CLAUDE, "demo",
                                {"known": True, "files": [], "files_revision": revision, "goal": ""},
                                knowledge=_knowledge(), knowledge_fields={"knowledge_state": "present"},
                                core_context=resolver)


def test_cold_start_reads_the_newest_commit_never_the_dirty_working_tree(world):
    view = _snapshot(world)
    assert view.commit == world.newest and view.branch == "main"
    assert view.view_root.parent == world.workspace / ".pb" / "context" / "demo"
    instructions = view.data_root / "wiki" / "project" / "instructions.md"
    assert instructions.read_text(encoding="utf-8") == INSTRUCTIONS
    assert (view.data_root / "skills" / "coordinator" / "project" / "route-work" / "SKILL.md").is_file()
    assert (view.data_root / "project.yaml").is_file()
    # Only the context paths: nothing else of the Core folder.
    assert not (view.view_root / "projects" / "demo" / "notes.txt").exists()


def test_the_block_names_the_commit_and_imports_the_view(world):
    state = _block(world, lambda: _snapshot(world))
    assert state["state"] == "written" and state["source"] == "package"
    text = (world.workspace / "AGENTS.md").read_text(encoding="utf-8")
    assert f"Read at commit `{world.newest}` of the Core's default branch `main`" in text
    key = cv._context_key(REPOSITORY, "projects/demo", world.newest)  # noqa: SLF001
    assert f"@.pb/context/demo/{key}/projects/demo/data/wiki/project/instructions.md" in text
    assert f"@.pb/context/demo/{key}/projects/demo/data/wiki/project/rules.md" in text
    assert "SKILL.md`: How the coordinator routes work" in text
    assert "Dirty working tree" not in text and "@apps/" not in text


def test_a_commit_without_skills_is_read_without_them(world):
    _commit(world.seed, {"projects/demo/data/skills/coordinator/project/route-work/SKILL.md": None}, "no skills")
    view = _snapshot(world)
    assert not (view.data_root / "skills").exists()
    assert (view.data_root / "wiki" / "project" / "instructions.md").is_file()


def test_a_location_switch_at_the_same_commit_never_reuses_the_other_folders_view(world):
    newest = _commit(world.seed, {"projects/other/data/wiki/project/instructions.md": "# Other\n"}, "other")
    first, second = _snapshot(world), _snapshot(world, core_path="projects/other")
    assert first.commit == second.commit == newest
    assert first.view_root != second.view_root
    assert (second.data_root / "wiki" / "project" / "instructions.md").read_text(encoding="utf-8") == "# Other\n"
    assert not (second.view_root / "projects" / "demo").exists()


def test_a_refusal_after_a_success_is_shown_with_its_code_never_the_earlier_view(world, caplog):
    import logging

    assert _block(world, lambda: _snapshot(world))["state"] == "written"
    _git("remote", "set-url", "origin", "https://github.com/example/elsewhere.git", cwd=world.clone)
    with pytest.raises(cv.CoreViewError) as refused:
        _snapshot(world)
    assert refused.value.code == "core_view_origin_mismatch"
    caplog.set_level(logging.WARNING)
    state = _block(world, lambda: _snapshot(world))
    assert state["state"] == "written"
    text = (world.workspace / "AGENTS.md").read_text(encoding="utf-8")
    assert "core_view_origin_mismatch" in text and "@.pb/" not in text and "Read first" not in text
    assert any("step=snapshot code=core_view_origin_mismatch project=demo state=present" in record.getMessage()
               for record in caplog.records)


def test_a_core_folder_without_data_is_not_initialized(world):
    _commit(world.seed, {"projects/fresh/README.md": "new\n"}, "fresh")
    view = _snapshot(world, core_path="projects/fresh")
    assert not view.data_root.exists()
    _block(world, lambda: view)
    text = (world.workspace / "AGENTS.md").read_text(encoding="utf-8")
    assert "(core_not_initialized)" in text and "initialize the Core first" in text


def test_a_replaced_view_is_kept_a_day_and_the_current_one_always(world, monkeypatch):
    first = _snapshot(world)
    newer = _commit(world.seed, {"projects/demo/data/wiki/project/rules.md": "---\nsummary: v2\n---\n"}, "rules v2")
    second = _snapshot(world)
    assert second.commit == newer and first.view_root.is_dir()  # a running session may still read the old one
    assert (first.view_root / ".replaced").is_file() and not (second.view_root / ".replaced").exists()
    # A day later the replaced view goes; the current one stays however old it is.
    past = time.time() - cv.CONTEXT_KEEP_SECONDS - 60
    os.utime(first.view_root / ".replaced", (past, past))
    os.utime(second.view_root, (past, past))
    _snapshot(world)
    assert not first.view_root.exists() and second.view_root.is_dir()


def test_a_view_that_is_current_again_is_no_longer_on_its_way_out(world):
    first = _snapshot(world)
    _commit(world.seed, {"projects/demo/data/wiki/project/rules.md": "---\nsummary: v2\n---\n"}, "rules v2")
    _snapshot(world)
    assert (first.view_root / ".replaced").is_file()
    _git("push", "-q", "-f", "origin", f"{world.newest}:main", cwd=world.seed)  # a revert to the first commit
    again = _snapshot(world)
    assert again.view_root == first.view_root and not (first.view_root / ".replaced").exists()


def test_pb_worker_context_resolves_with_the_owner_key_session(world, monkeypatch):
    """The resolver pb worker context builds: the card's repository, the clone named by the location's alias, and
    the owner's key from the command's own key session."""

    asked = []

    class _Session:
        def __init__(self, args):
            asked.append(args)

        def token(self, repository):
            asked.append(repository)
            return SimpleNamespace(token="t0k")

    monkeypatch.setattr(cli, "_GitHubKeySession", _Session)
    args = SimpleNamespace(project_ref="work:project:demo")
    resolver = _core_context_resolver(args, str(world.workspace), "demo", _knowledge(),
                                      [{"alias": "apps", "url": HTTPS}])
    view = resolver()
    assert view.commit == world.newest and asked == [args, REPOSITORY]


def test_an_unanswered_owner_key_is_a_coded_refusal(world, monkeypatch):
    class _Session:
        def __init__(self, args):
            raise RuntimeError("no hub")

    monkeypatch.setattr(cli, "_GitHubKeySession", _Session)
    resolver = _core_context_resolver(SimpleNamespace(), str(world.workspace), "demo", _knowledge(),
                                      [{"alias": "apps", "url": HTTPS}])
    with pytest.raises(cv.CoreViewError) as refused:
        resolver()
    assert refused.value.code == "core_view_github_key_refused" and refused.value.step == "key"


def test_a_host_location_has_no_resolver(world):
    knowledge = dict(_knowledge(), location="host:build-1/projects/demo")
    assert _core_context_resolver(SimpleNamespace(), str(world.workspace), "demo", knowledge, []) is None
