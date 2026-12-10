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
import yaml

from project_board.client import cli
from project_board.client import relay_core_view as cv
from project_board.client.cli import _core_context_resolver, _project_files_block

HTTPS = "https://github.com/example/apps.git"
REPOSITORY = "example/apps"
LOCATION = "git:apps/projects/demo"
CLAUDE = SimpleNamespace(runtime_kind="claude-code", worker_alias="alias")
INSTRUCTIONS = "---\nsummary: What every agent reads first\n---\n# Instructions\n\nRead [the rules](rules.md).\n"
RULES = "---\nsummary: House rules\n---\n# Rules\n"
# A Core skill's front matter names its summary ``description`` (adopting-the-package.md, section 5).
SKILL = ("---\nid: demo:skill:coordinator/project/route-work\nname: route-work\n"
         "description: How the coordinator routes work\n---\n# Route work\n")
SKILL_PATH = "projects/demo/data/skills/coordinator/project/route-work/SKILL.md"
CODEX = SimpleNamespace(runtime_kind="codex", worker_alias="alias")


def _git(*args: str, cwd: Path) -> str:
    return subprocess.run(["git", *args], cwd=str(cwd), check=True, capture_output=True, text=True).stdout.strip()


def _verify_all(seed: Path) -> None:
    """W1190: the keeper's ledger for every skill committed here, as a keeper who verified them all writes it."""

    from project_board.client.core_skills import _front_matter, folder_digest

    for skills in sorted(seed.glob("**/data/skills")):
        rows = []
        for path in sorted(skills.glob("*/**/SKILL.md")):
            skill_id = str(_front_matter(path.read_text(encoding="utf-8")).get("id") or "")
            rows.append({"id": skill_id, "folder": path.parent.relative_to(skills).as_posix(),
                         "sha256": folder_digest(path.parent), "on": "2026-12-07", "commit": "0" * 40, "by": "keeper"})
        ledger = skills / "verified.yaml"
        if rows:
            ledger.write_text(yaml.safe_dump({"skills": rows}, sort_keys=False), encoding="utf-8")
        elif ledger.exists():
            ledger.unlink()


def _commit(seed: Path, files: dict[str, str | None], message: str, verify: bool = True) -> str:
    for relative, text in files.items():
        target = seed / relative
        if text is None:
            target.unlink()
            continue
        target.parent.mkdir(parents=True, exist_ok=True)
        target.write_text(text, encoding="utf-8")
    if verify:
        _verify_all(seed)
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


def _published(world, core_path="projects/demo"):
    """Build and publish a view, as pb worker context does once its block refers to it."""

    view = _snapshot(world, core_path=core_path)
    cv.publish_context(view)
    return view


def _knowledge():
    return {"known": True, "location": LOCATION, "release": "0.2.3", "keeper_host": "", "knowledge_revision": 4}


def _block(world, resolver, revision=5, channel=CLAUDE):
    return _project_files_block(str(world.workspace), channel, "demo",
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
    assert ("- `route-work` (owner `coordinator`, not declared in knowledge.skill_owners; linked as "
            "`.claude/skills/route-work`): How the coordinator routes work") in text
    assert "SKILL.md`: How" not in text  # skills left the further-files list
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
    first = _published(world)
    newer = _commit(world.seed, {"projects/demo/data/wiki/project/rules.md": "---\nsummary: v2\n---\n"}, "rules v2")
    second = _published(world)
    assert second.commit == newer and first.view_root.is_dir()  # a running session may still read the old one
    assert (first.view_root / ".replaced").is_file() and not (second.view_root / ".replaced").exists()
    # A day later the replaced view goes; the current one stays however old it is.
    past = time.time() - cv.CONTEXT_KEEP_SECONDS - 60
    os.utime(first.view_root / ".replaced", (past, past))
    os.utime(second.view_root, (past, past))
    _published(world)
    assert not first.view_root.exists() and second.view_root.is_dir()


def test_a_view_that_is_current_again_is_no_longer_on_its_way_out(world):
    first = _published(world)
    _commit(world.seed, {"projects/demo/data/wiki/project/rules.md": "---\nsummary: v2\n---\n"}, "rules v2")
    _published(world)
    assert (first.view_root / ".replaced").is_file()
    _git("push", "-q", "-f", "origin", f"{world.newest}:main", cwd=world.seed)  # a revert to the first commit
    again = _published(world)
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


def test_host_context_copies_only_project_materials(world, tmp_path):
    folder = tmp_path / "host-package"
    instructions = folder / "data/wiki/project/instructions.md"
    instructions.parent.mkdir(parents=True)
    instructions.write_text(INSTRUCTIONS, encoding="utf-8")
    secret = tmp_path / "unrelated.md"
    secret.write_text("unrelated", encoding="utf-8")
    (instructions.parent / "outside.md").symlink_to(secret)
    knowledge = dict(_knowledge(), location=f"host:build-1:{folder}")
    config = SimpleNamespace(host_id="build-1", allowed_roots=[str(folder)])
    resolve = _core_context_resolver(SimpleNamespace(), str(world.workspace), "demo", knowledge, [],
                                     config=config)

    view = resolve()

    assert (view.data_root / "wiki/project/instructions.md").read_text(encoding="utf-8") == INSTRUCTIONS
    assert not (view.data_root / "wiki/project/outside.md").exists()
    assert resolve() == view


def test_missing_host_folder_is_reported_as_missing(tmp_path):
    workspace = tmp_path / "alias"
    workspace.mkdir()
    folder = tmp_path / "missing"
    knowledge = dict(_knowledge(), location=f"host:build-1:{folder}")
    config = SimpleNamespace(host_id="build-1", allowed_roots=[str(tmp_path)])
    resolve = _core_context_resolver(None, str(workspace), "demo", knowledge, [], config=config)

    result = _project_files_block(str(workspace), CODEX, "demo", {"known": True, "files": []},
                                  knowledge=knowledge, core_context=resolve)

    assert result["code"] == "core_view_location_missing"
    assert "The project's folder isn't on this machine yet." in (workspace / "AGENTS.md").read_text()


@pytest.mark.parametrize("listed", [[], [{"alias": "docs", "path": "guide.md", "purpose": "instructions"}]])
def test_host_context_keeps_then_prunes_replaced_views(tmp_path, listed):
    workspace = tmp_path / "alias"
    workspace.mkdir()
    folder = tmp_path / "host-package"
    instructions = folder / "data/wiki/project/instructions.md"
    instructions.parent.mkdir(parents=True)
    knowledge = dict(_knowledge(), location=f"host:build-1:{folder}")
    config = SimpleNamespace(host_id="build-1", allowed_roots=[str(tmp_path)])
    resolve = _core_context_resolver(None, str(workspace), "demo", knowledge, [], config=config)
    project_state = workspace / ".pb/context/demo"

    def refresh(contents):
        instructions.write_text(contents, encoding="utf-8")
        _project_files_block(str(workspace), CODEX, "demo", {"known": True, "files": listed},
                             knowledge=knowledge, core_context=resolve)
        return project_state / (project_state / "current").read_text().strip()

    first = refresh("# First")
    second = refresh("# Second")
    replaced = first / ".replaced"
    assert first.is_dir() and replaced.is_file()
    past = time.time() - cv.CONTEXT_KEEP_SECONDS - 60
    os.utime(replaced, (past, past))

    third = refresh("# Third")

    assert not first.exists()
    assert second.is_dir() and third.is_dir()
    (project_state / cv.NEWEST_FILE).write_text("a" * 40, encoding="utf-8")
    assert cv.context_behind(workspace / ".pb", "demo") is None


def _link(world, name="route-work", folder=".claude/skills"):
    return world.workspace / folder / name


def test_claude_code_gets_each_skill_linked_into_the_view(world):
    _block(world, lambda: _snapshot(world))
    link = _link(world)
    assert link.is_symlink() and not os.path.isabs(os.readlink(link))
    assert (link / "SKILL.md").read_text(encoding="utf-8") == SKILL
    assert ".pb/context/demo/" in str(link.resolve().relative_to(world.workspace.resolve()))
    assert not (world.workspace / ".agents").exists()


def test_codex_gets_them_under_agents_skills(world):
    _block(world, lambda: _snapshot(world), channel=CODEX)
    assert (_link(world, folder=".agents/skills") / "SKILL.md").read_text(encoding="utf-8") == SKILL
    assert not (world.workspace / ".claude").exists()
    text = (world.workspace / "AGENTS.md").read_text(encoding="utf-8")
    assert "linked as `.agents/skills/route-work`" in text


def test_a_new_commit_re_points_the_link_and_the_old_view_stays_readable(world):
    _block(world, lambda: _snapshot(world))
    old = _link(world).resolve()
    _commit(world.seed, {SKILL_PATH: SKILL.replace("# Route work", "# Route work v2")}, "skill v2")
    _block(world, lambda: _snapshot(world))
    assert "v2" in (_link(world) / "SKILL.md").read_text(encoding="utf-8")
    assert _link(world).resolve() != old
    assert (old / "SKILL.md").read_text(encoding="utf-8") == SKILL  # a running session's read stays valid


def test_a_name_another_folder_holds_is_refused_never_overwritten(world):
    mine = _link(world)
    mine.mkdir(parents=True)
    (mine / "SKILL.md").write_text("mine\n", encoding="utf-8")
    _block(world, lambda: _snapshot(world))
    assert not mine.is_symlink() and (mine / "SKILL.md").read_text(encoding="utf-8") == "mine\n"
    text = (world.workspace / "AGENTS.md").read_text(encoding="utf-8")
    assert "`route-work` (owner `coordinator`, not declared in knowledge.skill_owners; not linked (skill_name_taken))" in text


def test_two_skills_with_one_name_are_both_refused_never_renamed(world):
    _commit(world.seed, {"projects/demo/data/skills/ops/project/environment/route-work/SKILL.md": SKILL}, "dup")
    _block(world, lambda: _snapshot(world))
    assert not _link(world).exists() and not _link(world).is_symlink()
    text = (world.workspace / "AGENTS.md").read_text(encoding="utf-8")
    assert text.count("not linked (skill_name_duplicate)") == 2
    assert "owner `coordinator`" in text and "owner `ops`" in text


def test_a_skill_gone_from_the_core_loses_its_link(world):
    _block(world, lambda: _snapshot(world))
    assert _link(world).is_symlink()
    _commit(world.seed, {SKILL_PATH: None}, "skill retired")
    _block(world, lambda: _snapshot(world))
    assert not _link(world).is_symlink()


def test_a_refusal_removes_pb_links_but_never_the_agents_own(world):
    _block(world, lambda: _snapshot(world))
    own = world.workspace / ".claude" / "skills" / "my-own"
    own.mkdir(parents=True)
    _git("remote", "set-url", "origin", "https://github.com/example/elsewhere.git", cwd=world.clone)
    _block(world, lambda: _snapshot(world))
    assert not _link(world).is_symlink() and own.is_dir()


def test_declared_owners_are_shown_as_declared(world):
    _commit(world.seed, {"projects/demo/data/project.yaml": "knowledge:\n  namespace: demo\n  skill_owners:\n"
                         "    - {id: coordinator, title: The coordinator}\n"}, "owners")
    _block(world, lambda: _snapshot(world))
    text = (world.workspace / "AGENTS.md").read_text(encoding="utf-8")
    assert "- `route-work` (owner `coordinator`; linked as `.claude/skills/route-work`)" in text


# Review of #1065 (changes requested at d3c9e740).


def test_a_clone_that_predates_the_core_folder_is_read_through_the_context_path(tmp_path, monkeypatch):
    """Finding 1: the clone is the local prerequisite; the verified remote resolves the Core folder."""

    remote = tmp_path / "remote.git"
    _git("init", "-q", "--bare", "-b", "main", str(remote), cwd=tmp_path)
    seed = tmp_path / "seed"
    _git("clone", "-q", str(remote), str(seed), cwd=tmp_path)
    _git("checkout", "-q", "-b", "main", cwd=seed)
    _commit(seed, {"README.md": "apps\n"}, "before the Core")
    workspace = tmp_path / "alias"
    workspace.mkdir()
    clone = workspace / "apps"
    _git("clone", "-q", str(remote), str(clone), cwd=tmp_path)
    _git("remote", "set-url", "origin", HTTPS, cwd=clone)
    _git("config", f"url.{remote}.insteadOf", HTTPS, cwd=clone)
    monkeypatch.setattr(cv, "GIT_ALLOWED_PROTOCOLS", "https:file")
    monkeypatch.setattr(cv, "TEST_REWRITE_TARGETS", frozenset({str(remote)}))
    newest = _commit(seed, {"projects/demo/data/wiki/project/instructions.md": INSTRUCTIONS}, "the Core")
    assert not (clone / "projects").exists()
    world = SimpleNamespace(workspace=workspace, clone=clone)
    state = _project_files_block(
        str(workspace), CLAUDE, "demo", {"known": True, "files": [], "files_revision": 0, "goal": ""},
        knowledge=_knowledge(), knowledge_fields={"knowledge_state": "missing"},
        core_context=lambda: _snapshot(world))
    assert state["state"] == "written" and "code" not in state
    text = (workspace / "AGENTS.md").read_text(encoding="utf-8")
    assert f"Read at commit `{newest}`" in text and "/data/wiki/project/instructions.md" in text


def test_a_local_view_write_failure_after_a_success_is_coded_and_removes_the_links(world, monkeypatch, caplog):
    """Finding 2: a filesystem failure publishing the view fails as visibly as a Git refusal, links included."""

    import logging

    _block(world, lambda: _snapshot(world))
    assert _link(world).is_symlink()

    def denied(*_args, **_kwargs):
        raise PermissionError("denied")

    monkeypatch.setattr(cv, "_build_view", denied)
    _commit(world.seed, {"projects/demo/data/wiki/project/rules.md": "---\nsummary: v2\n---\n"}, "needs a build")
    caplog.set_level(logging.WARNING)
    state = _block(world, lambda: _snapshot(world))
    assert state["code"] == "core_view_snapshot_failed"
    text = (world.workspace / "AGENTS.md").read_text(encoding="utf-8")
    assert "core_view_snapshot_failed" in text and "PermissionError" in text and "Read first" not in text
    assert not _link(world).is_symlink()
    assert any("step=publish code=core_view_snapshot_failed project=demo" in r.getMessage() for r in caplog.records)


def test_skill_links_that_cannot_be_written_are_reported(world, monkeypatch):
    from project_board.client import core_skills

    def denied(*_args, **_kwargs):
        raise PermissionError("denied")

    monkeypatch.setattr(core_skills, "ensure_skill_links", denied)
    _block(world, lambda: _snapshot(world))
    text = (world.workspace / "AGENTS.md").read_text(encoding="utf-8")
    assert "not linked (skill_links_failed)" in text and not _link(world).is_symlink()


def test_a_block_that_cannot_be_written_is_reported_and_leaves_no_links(world, monkeypatch):
    from project_board.client import workspace_instructions

    _block(world, lambda: _snapshot(world))

    def denied(*_args, **_kwargs):
        raise PermissionError("denied")

    monkeypatch.setattr(workspace_instructions, "ensure_project_files_block", denied)
    state = _block(world, lambda: _snapshot(world))
    assert state["state"] == "not_written" and state["code"] == "core_block_not_written"
    assert not _link(world).is_symlink()


def test_a_cancelled_read_leaves_no_partial_view(world, monkeypatch):
    """Finding 3: the build and its cleanup run in one worker, so cancelling the read cannot strand a partial
    folder, even when the extraction is still writing after the cancel."""

    import threading

    started, release = threading.Event(), threading.Event()

    def slow(archive, target):
        started.set()
        release.wait(10)
        (target / "partial.txt").write_text("half\n", encoding="utf-8")
        raise OSError("extraction failed after the cancel")

    monkeypatch.setattr(cv, "_extract", slow)

    async def main():
        task = asyncio.create_task(cv.context_snapshot(
            clone=world.clone, core_path="projects/demo", state_root=world.workspace / ".pb", project_id="demo",
            expected_repository=REPOSITORY))
        assert await asyncio.to_thread(started.wait, 10)
        task.cancel()
        with pytest.raises(asyncio.CancelledError):
            await task
        release.set()

    asyncio.run(main())   # returns once the default executor's worker has finished
    project_state = world.workspace / ".pb" / "context" / "demo"
    leftovers = [entry.name for entry in project_state.iterdir() if entry.is_dir()]
    assert leftovers == [] and not (project_state / "current").exists()


def test_publication_is_under_the_projects_lock(world, monkeypatch):
    """Finding 3: overlapping reads serialize marking and pruning; the lock is held while the marker moves."""

    import fcntl

    held = []
    real = cv._mark_current

    def probe(project_state, key):
        with open(project_state / ".lock", "a+b") as other:
            try:
                fcntl.flock(other.fileno(), fcntl.LOCK_EX | fcntl.LOCK_NB)
            except BlockingIOError:
                held.append(True)
            else:
                fcntl.flock(other.fileno(), fcntl.LOCK_UN)
                held.append(False)
        real(project_state, key)

    monkeypatch.setattr(cv, "_mark_current", probe)
    _published(world)
    assert held == [True]


def test_a_location_changed_during_the_read_is_never_published(world):
    """Finding 3: the card's location must still apply before the view is published."""

    first = _published(world)
    _commit(world.seed, {"projects/demo/data/wiki/project/rules.md": "---\nsummary: v2\n---\n"}, "rules v2")
    with pytest.raises(cv.CoreViewError) as refused:
        asyncio.run(cv.context_snapshot(clone=world.clone, core_path="projects/demo",
                                        state_root=world.workspace / ".pb", project_id="demo",
                                        expected_repository=REPOSITORY, still_applies=lambda: False))
    assert refused.value.code == "core_view_location_changed" and refused.value.step == "publish"
    current = (world.workspace / ".pb" / "context" / "demo" / "current").read_text(encoding="utf-8").strip()
    assert current == first.view_root.name


def test_the_resolver_checks_the_cards_location_before_publishing(world, monkeypatch):
    class _Session:
        def __init__(self, args):
            pass

        def token(self, repository):
            return SimpleNamespace(token="t0k")

    monkeypatch.setattr(cli, "_GitHubKeySession", _Session)
    moved = SimpleNamespace(read_project_knowledge=lambda project_id: {"location": "git:apps/projects/other"},
                            read_project_repositories=lambda project_id: {"repositories": [{"alias": "apps",
                                                                                             "url": HTTPS}]})
    resolver = _core_context_resolver(SimpleNamespace(), str(world.workspace), "demo", _knowledge(),
                                      [{"alias": "apps", "url": HTTPS}], field=moved)
    with pytest.raises(cv.CoreViewError) as refused:
        resolver()
    assert refused.value.code == "core_view_location_changed"


def test_the_workspace_guards_come_before_any_skill_change(world):
    """Finding 4: a workspace pb must not change gets no link written or removed."""

    _block(world, lambda: _snapshot(world))
    assert _link(world).is_symlink()
    calls = []
    state = _project_files_block(
        str(world.workspace), SimpleNamespace(runtime_kind="claude-code", worker_alias="someone-else"), "demo",
        {"known": True, "files": [], "files_revision": 5, "goal": ""}, knowledge=_knowledge(),
        knowledge_fields={"knowledge_state": "present"}, core_context=lambda: calls.append(1))
    assert state["state"] == "workspace_is_not_an_alias_folder" and calls == []
    assert _link(world).is_symlink()   # untouched
    _git("init", "-q", str(world.workspace), cwd=world.workspace)   # the workspace is a Git worktree now
    state = _block(world, lambda: calls.append(1))
    assert state["state"] not in ("written", "unchanged") and calls == [] and _link(world).is_symlink()


def test_a_skill_folder_symlinked_out_of_the_workspace_is_never_written(world, tmp_path):
    outside = tmp_path / "outside"
    outside.mkdir()
    (world.workspace / ".claude").symlink_to(outside, target_is_directory=True)
    _block(world, lambda: _snapshot(world))
    assert list(outside.iterdir()) == []
    text = (world.workspace / "AGENTS.md").read_text(encoding="utf-8")
    assert "not linked (skill_dir_outside_workspace)" in text


def test_experiment_settings_are_read_from_data_project_yaml(tmp_path):
    """Review of #1065: the experiments check reads the current layout's settings (and says it reads the checkout)."""

    from project_board.client.experiment_settings import _settings

    project = tmp_path / "alias" / "apps" / "projects" / "demo"
    (project / "data").mkdir(parents=True)
    (project / "data" / "project.yaml").write_text("experiments:\n  root: data/experiments\n", encoding="utf-8")
    state, experiments = _settings(str(tmp_path / "alias"), _knowledge())
    assert state == "present" and experiments.get("root") == "data/experiments"



# Review of #1065 (changes requested at e61c9383): publication.


def _current(world):
    return (world.workspace / ".pb" / "context" / "demo" / "current").read_text(encoding="utf-8").strip()


def test_a_built_view_is_not_current_until_the_workspace_refers_to_it(world):
    """Finding 3: building moves no marker, so cancelling a read at any await cannot age the referenced view."""

    _block(world, lambda: _snapshot(world))
    before = _current(world)
    _commit(world.seed, {"projects/demo/data/wiki/project/rules.md": "---\nsummary: v2\n---\n"}, "rules v2")
    newer = _snapshot(world)
    assert _current(world) == before and newer.view_root.name != before
    assert not (world.workspace / ".pb" / "context" / "demo" / before / ".replaced").exists()


def test_a_block_that_cannot_be_written_leaves_the_referenced_view_current(world, monkeypatch):
    from project_board.client import workspace_instructions

    _block(world, lambda: _snapshot(world))
    before = _current(world)
    _commit(world.seed, {"projects/demo/data/wiki/project/rules.md": "---\nsummary: v2\n---\n"}, "rules v2")

    def denied(*_args, **_kwargs):
        raise PermissionError("denied")

    monkeypatch.setattr(workspace_instructions, "ensure_project_files_block", denied)
    assert _block(world, lambda: _snapshot(world))["code"] == "core_block_not_written"
    assert _current(world) == before
    assert not (world.workspace / ".pb" / "context" / "demo" / before / ".replaced").exists()


def test_a_publish_failure_is_reported(world, monkeypatch, caplog):
    import logging

    def denied(*_args, **_kwargs):
        raise PermissionError("denied")

    monkeypatch.setattr(cv, "_mark_current", denied)
    caplog.set_level(logging.WARNING)
    state = _block(world, lambda: _snapshot(world))
    assert state["code"] == "core_view_publish_failed"
    assert any("step=publish code=core_view_publish_failed project=demo" in r.getMessage() for r in caplog.records)


def _unlockable(monkeypatch):
    """The workspace folder cannot be locked (as on a share that refuses flock)."""

    def refused(_directory):
        raise OSError(37, "No locks available")

    monkeypatch.setattr(cv, "directory_lock", refused)


def test_a_lock_that_cannot_be_taken_after_a_success_retires_the_core_state(world, caplog, monkeypatch):
    """Finding 1: the refresh fails visibly; pb's links go and the block says why; nothing new is published."""

    import logging

    _block(world, lambda: _snapshot(world))
    assert _link(world).is_symlink()
    _unlockable(monkeypatch)
    caplog.set_level(logging.WARNING)
    calls = []
    state = _block(world, lambda: calls.append(1))
    assert state["code"] == "core_context_lock_failed" and calls == [] and "not_retired" not in state
    text = (world.workspace / "AGENTS.md").read_text(encoding="utf-8")
    assert "core_context_lock_failed" in text and "Read first" not in text and not _link(world).is_symlink()
    assert any("step=lock code=core_context_lock_failed project=demo" in r.getMessage() for r in caplog.records)


def test_what_a_failed_lock_could_not_retire_is_named(world, monkeypatch):
    from project_board.client import core_skills, workspace_instructions

    _block(world, lambda: _snapshot(world))
    _unlockable(monkeypatch)

    def denied(*_args, **_kwargs):
        raise PermissionError("denied")

    monkeypatch.setattr(core_skills, "remove_skill_links", denied)
    monkeypatch.setattr(workspace_instructions, "ensure_project_files_block", denied)
    state = _block(world, lambda: _snapshot(world))
    assert state["code"] == "core_context_lock_failed"
    assert state["not_retired"] == ["skill_links", "instructions_block"] and state["state"] == "not_written"


def test_a_core_read_superseded_by_restored_card_files_changes_nothing(world):
    """Finding 2: the final decision re-reads the card; files listed again since the read began win."""

    _block(world, lambda: _snapshot(world))
    rules = world.clone / "projects" / "demo" / "notes.md"
    rules.parent.mkdir(parents=True, exist_ok=True)
    rules.write_text("# Card instructions\n", encoding="utf-8")
    card = {"known": True, "files": [{"alias": "apps", "path": "projects/demo/notes.md", "purpose": "instructions"}],
            "files_revision": 6, "goal": ""}
    _project_files_block(str(world.workspace), CLAUDE, "demo", card, knowledge=_knowledge(),
                         knowledge_fields={"knowledge_state": "present"})
    card_text = (world.workspace / "AGENTS.md").read_text(encoding="utf-8")
    assert "notes.md" in card_text and not _link(world).is_symlink()
    # An older read that began when the card listed none publishes after: the card no longer governs it.
    state = _project_files_block(
        str(world.workspace), CLAUDE, "demo", {"known": True, "files": [], "files_revision": 5, "goal": ""},
        knowledge=_knowledge(), knowledge_fields={"knowledge_state": "present"},
        core_context=lambda: _snapshot(world), governs=lambda: False)
    assert state["code"] == "core_context_superseded"
    assert (world.workspace / "AGENTS.md").read_text(encoding="utf-8") == card_text and not _link(world).is_symlink()


def test_card_files_wait_for_a_core_publication_in_progress(world):
    """Finding 2: both branches take the workspace's publish lock, so they never interleave."""

    import threading

    entered, release, order = threading.Event(), threading.Event(), []

    def slow_view():
        entered.set()
        release.wait(10)
        order.append("core")
        return _snapshot(world)

    core = threading.Thread(target=lambda: _block(world, slow_view))
    core.start()
    assert entered.wait(10)
    notes = world.clone / "projects" / "demo" / "notes.md"
    notes.parent.mkdir(parents=True, exist_ok=True)
    notes.write_text("# Card instructions\n", encoding="utf-8")
    card = {"known": True, "files": [{"alias": "apps", "path": "projects/demo/notes.md", "purpose": "instructions"}],
            "files_revision": 6, "goal": ""}
    writer = threading.Thread(target=lambda: (_project_files_block(
        str(world.workspace), CLAUDE, "demo", card, knowledge=_knowledge(),
        knowledge_fields={"knowledge_state": "present"}), order.append("card")))
    writer.start()
    try:
        writer.join(0.5)
        waited = writer.is_alive()   # waiting for the lock
    finally:
        release.set()
        core.join(10)
        writer.join(10)
    assert waited
    assert order == ["core", "card"]
    assert "notes.md" in (world.workspace / "AGENTS.md").read_text(encoding="utf-8") and not _link(world).is_symlink()



def test_card_files_superseded_since_the_read_began_change_nothing(world):
    """Finding 2: the card branch re-checks the card at its final decision too."""

    _block(world, lambda: _snapshot(world))
    before = (world.workspace / "AGENTS.md").read_text(encoding="utf-8")
    card = {"known": True, "files": [{"alias": "apps", "path": "projects/demo/notes.md", "purpose": "instructions"}],
            "files_revision": 6, "goal": ""}
    state = _project_files_block(str(world.workspace), CLAUDE, "demo", card, knowledge=_knowledge(),
                                 knowledge_fields={"knowledge_state": "present"}, governs=lambda: False)
    assert state["code"] == "core_context_superseded"
    assert (world.workspace / "AGENTS.md").read_text(encoding="utf-8") == before and _link(world).is_symlink()


class _Card:
    """The card's state as the board serves it; a test changes it between a read's start and its publication."""

    def __init__(self, files, revision, location=LOCATION):
        self.files, self.revision, self.location = files, revision, location

    def read_project_files(self, project_id, worker_name=""):
        return {"known": True, "files": list(self.files), "files_revision": self.revision, "goal": ""}

    def read_project_knowledge(self, project_id):
        return {"known": True, "location": self.location}

    def read_project_repositories(self, project_id):
        return {"repositories": [{"alias": "apps", "url": HTTPS}]}


def test_an_old_card_refresh_resumed_after_retirement_never_overwrites_the_core(world):
    """F2 (contract re-review): barrier regression. A card refresh began while the card listed files; the files
    were retired and the Core published; the old refresh then reaches its final decision and changes nothing."""

    notes = world.clone / "projects" / "demo" / "notes.md"
    notes.parent.mkdir(parents=True, exist_ok=True)
    notes.write_text("# Card instructions\n", encoding="utf-8")
    listed = [{"alias": "apps", "path": "projects/demo/notes.md", "purpose": "instructions"}]
    card = _Card(listed, 6)
    old_files = card.read_project_files("demo")
    # 1. The old card refresh begins: its authority is the card as it reads now.
    old_governs = cli._card_governs(card, "demo", "w", old_files, card.read_project_knowledge("demo"),
                                    card.read_project_repositories("demo")["repositories"])
    # 2. Barrier: the files are retired on the board, and a Core refresh publishes.
    card.files, card.revision = [], 7
    new_files = card.read_project_files("demo")
    new_governs = cli._card_governs(card, "demo", "w", new_files, card.read_project_knowledge("demo"),
                                    card.read_project_repositories("demo")["repositories"])
    state = _project_files_block(str(world.workspace), CLAUDE, "demo", new_files, knowledge=_knowledge(),
                                 knowledge_fields={"knowledge_state": "present"},
                                 core_context=lambda: _snapshot(world), governs=new_governs)
    assert state["state"] == "written" and _link(world).is_symlink()
    core_text = (world.workspace / "AGENTS.md").read_text(encoding="utf-8")
    # 3. The old card refresh resumes with what it read at its start.
    state = _project_files_block(str(world.workspace), CLAUDE, "demo", old_files, knowledge=_knowledge(),
                                 knowledge_fields={"knowledge_state": "present"}, governs=old_governs)
    assert state["code"] == "core_context_superseded"
    assert (world.workspace / "AGENTS.md").read_text(encoding="utf-8") == core_text and _link(world).is_symlink()


def test_card_governs_fences_files_revision_location_and_repository():
    card = _Card([], 7)
    governs = cli._card_governs(card, "demo", "w", card.read_project_files("demo"),
                                card.read_project_knowledge("demo"), card.read_project_repositories("demo")["repositories"])
    assert governs()
    card.revision = 8
    assert not governs()
    card.revision, card.location = 7, "git:apps/projects/other"
    assert not governs()


def test_a_view_exposed_by_a_failed_publish_keeps_a_full_retention_interval(world, monkeypatch):
    """Review of #1065 at 05058e12: a view the workspace refers to is never pruned within a retention interval of
    its exposure, even when marking it current fails and a later refresh moves on."""

    view_a = _block(world, lambda: _snapshot(world)) and _current(world)
    commit_b = _commit(world.seed, {"projects/demo/data/wiki/project/rules.md": "---\nsummary: v2\n---\n"}, "B")
    _block(world, lambda: _snapshot(world))
    project_state = world.workspace / ".pb" / "context" / "demo"
    a_root = project_state / view_a
    assert (a_root / ".replaced").is_file()
    past = time.time() - cv.CONTEXT_KEEP_SECONDS - 60
    os.utime(a_root / ".replaced", (past, past))
    os.utime(a_root, (past, past))
    # Upstream goes back to A, and marking A current fails after the workspace already refers to it.
    _git("push", "-q", "-f", "origin", f"{world.newest}:main", cwd=world.seed)
    real = cv._mark_current

    def denied(*_args, **_kwargs):
        raise PermissionError("denied")

    monkeypatch.setattr(cv, "_mark_current", denied)
    assert _block(world, lambda: _snapshot(world))["code"] == "core_view_publish_failed"
    assert _link(world).resolve().is_relative_to(a_root.resolve())
    # A later successful refresh back to B must not prune A, which a session may have loaded during the switch.
    monkeypatch.setattr(cv, "_mark_current", real)
    _git("push", "-q", "-f", "origin", f"{commit_b}:main", cwd=world.seed)
    _block(world, lambda: _snapshot(world))
    assert _current(world) != view_a
    assert (a_root / "projects" / "demo" / "data" / "skills" / "coordinator" / "project" / "route-work"
            / "SKILL.md").is_file()


def test_a_view_that_cannot_be_protected_is_never_exposed(world, monkeypatch):
    def denied(*_args, **_kwargs):
        raise PermissionError("denied")

    monkeypatch.setattr(cv, "protect_context", denied)
    state = _block(world, lambda: _snapshot(world))
    assert state["code"] == "core_view_snapshot_failed"
    text = (world.workspace / "AGENTS.md").read_text(encoding="utf-8")
    assert "@.pb/" not in text and not _link(world).is_symlink()
