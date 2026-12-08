"""W1190: a project's team-grown skills reach its agents' workspaces once the keeper verified them.

The coordinator's decision (a), 7 Dec 2026: the keeper records each verified skill in the data place's
``data/skills/verified.yaml`` (its id, its folder and the folder's digest), read from the same Core view commit as the
skills; a change unverifies a skill by itself. claude-e-main's conditions on the design: the digest covers the whole
folder, a link in it never verifies, an entry names its skill by id and folder, #1065's link rule stays, and the
working tree's ledger never counts. The operator's rule (relayed by the coordinator): a project's skills go only into
that project's agents' own workspaces, never into an account's skills folder.
"""

from __future__ import annotations

import os
from pathlib import Path

import yaml

from project_board.client.core_skills import core_skills_verified, folder_digest
from test_w1082_core_context import (  # noqa: F401 - world is a fixture
    CLAUDE, HTTPS, SKILL, SKILL_PATH, _block, _commit, _knowledge, _snapshot, world,
)
from project_board.client.cli import _project_files_block

LEDGER = "projects/demo/data/skills/verified.yaml"
QUICKSTART_SKILL_PATH = "projects/demo/data/skills/quickstart-maintainer/problem-board/run-the-board-scenarios/SKILL.md"
QUICKSTART_SKILL = ("---\nid: demo:skill:quickstart-maintainer/problem-board/run-the-board-scenarios\n"
                    "name: quickstart-run-the-board-scenarios\n"
                    "description: Use when asked to prove a feature on the live board as a test user.\n---\n"
                    "# Run the board scenarios\n")
CARD = {"known": True, "files": [{"alias": "apps", "path": "projects/demo/notes.md", "purpose": "instructions"}],
        "files_revision": 6, "goal": ""}


def _link(world, name="route-work", folder=".claude/skills"):
    return world.workspace / folder / name


def _text(world, name="AGENTS.md"):
    return (world.workspace / name).read_text(encoding="utf-8")


def _card_block(world, resolver, channel=CLAUDE):
    """A project whose card lists its own files and whose data place is a git: Core (Quickstart's shape)."""

    return _project_files_block(str(world.workspace), channel, "demo", CARD, knowledge=_knowledge(),
                                knowledge_fields={"knowledge_state": "present"}, core_context=resolver)


def test_a_verified_skill_is_linked(world):
    _block(world, lambda: _snapshot(world))
    assert (_link(world) / "SKILL.md").read_text(encoding="utf-8") == SKILL
    assert "linked as `.claude/skills/route-work`" in _text(world)


def test_a_skill_without_a_ledger_entry_is_listed_with_its_digest_and_never_linked(world):
    _commit(world.seed, {LEDGER: None}, "no ledger", verify=False)
    _block(world, lambda: _snapshot(world))
    assert not _link(world).exists()
    view = _snapshot(world)
    digest = folder_digest(view.data_root / "skills" / "coordinator" / "project" / "route-work")
    text = _text(world)
    assert "not installed: not verified" in text and "(skill_unverified;" in text
    assert f"folder `coordinator/project/route-work`, digest `{digest}`" in text


def test_a_one_byte_change_unverifies_the_skill_and_removes_its_link(world):
    _block(world, lambda: _snapshot(world))
    assert _link(world).is_symlink()
    _commit(world.seed, {SKILL_PATH: SKILL + "!"}, "edit after verification", verify=False)
    _block(world, lambda: _snapshot(world))
    assert not _link(world).exists() and not _link(world).is_symlink()
    assert "(skill_changed_since_verified;" in _text(world)


def test_a_file_beside_skill_md_is_part_of_the_digest(world):
    _block(world, lambda: _snapshot(world))
    folder = Path(SKILL_PATH).parent
    _commit(world.seed, {str(folder / "references" / "extra.md"): "added later\n"}, "new file", verify=False)
    _block(world, lambda: _snapshot(world))
    assert not _link(world).exists()
    assert "(skill_changed_since_verified;" in _text(world)


def test_a_link_committed_into_a_skill_never_reaches_the_view(world):
    # relay_core_view._extract keeps regular files and folders only, so a link committed into a skill folder is not in
    # the git: view at all: the linked skill can never follow it out of its folder.
    folder = world.seed / Path(SKILL_PATH).parent
    os.symlink("/etc/hostname", folder / "outside")
    _commit(world.seed, {}, "a link in the folder", verify=False)
    _block(world, lambda: _snapshot(world))
    assert _link(world).is_symlink()
    assert not (_link(world) / "outside").exists() and not (_link(world) / "outside").is_symlink()


def test_a_folder_read_in_place_with_a_link_is_never_verified(tmp_path):
    # A data place read in place (a host: folder, W1190's next step) can hold links: such a skill is never verified.
    data = tmp_path / "data"
    folder = data / "skills" / "keeper" / "audit"
    folder.mkdir(parents=True)
    (folder / "SKILL.md").write_text("---\nid: demo:skill:keeper/audit\nname: audit\n---\n# Audit\n", encoding="utf-8")
    os.symlink("/etc/hostname", folder / "outside")
    (data / "skills" / "verified.yaml").write_text(yaml.safe_dump({"skills": [
        {"id": "demo:skill:keeper/audit", "folder": "keeper/audit", "sha256": "0" * 64}]}), encoding="utf-8")
    skills, orphans = core_skills_verified(data, tmp_path)
    assert [(s.name, s.verified, s.code, s.digest) for s in skills] == [("audit", False, "skill_folder_has_link", "")]
    assert orphans == []


def test_a_ledger_entry_for_a_missing_folder_applies_to_nothing(world):
    view = _snapshot(world)
    digest = folder_digest(view.data_root / "skills" / "coordinator" / "project" / "route-work")
    ledger = {"skills": [{"id": "demo:skill:coordinator/project/gone", "folder": "coordinator/project/gone",
                          "sha256": digest}]}
    _commit(world.seed, {LEDGER: yaml.safe_dump(ledger)}, "an entry for another folder, same digest", verify=False)
    _block(world, lambda: _snapshot(world))
    assert not _link(world).exists()
    text = _text(world)
    assert "(skill_unverified;" in text
    assert "ledger entry `demo:skill:coordinator/project/gone (coordinator/project/gone)`" in text


def test_an_entry_must_name_the_skill_by_its_id_too(world):
    view = _snapshot(world)
    digest = folder_digest(view.data_root / "skills" / "coordinator" / "project" / "route-work")
    ledger = {"skills": [{"id": "demo:skill:other", "folder": "coordinator/project/route-work", "sha256": digest}]}
    _commit(world.seed, {LEDGER: yaml.safe_dump(ledger)}, "right folder, wrong id", verify=False)
    _block(world, lambda: _snapshot(world))
    assert not _link(world).exists()


def test_a_foreign_entry_at_the_link_name_is_refused_never_overwritten(world):
    mine = _link(world)
    mine.mkdir(parents=True)
    (mine / "SKILL.md").write_text("mine\n", encoding="utf-8")
    _block(world, lambda: _snapshot(world))
    assert (mine / "SKILL.md").read_text(encoding="utf-8") == "mine\n" and not mine.is_symlink()
    assert "not linked (skill_name_taken)" in _text(world)


def test_the_working_trees_ledger_never_counts(world):
    _commit(world.seed, {LEDGER: None}, "no ledger on main", verify=False)
    _block(world, lambda: _snapshot(world))
    # A ledger only in the clone's working tree (never merged) verifies nothing.
    view = _snapshot(world)
    digest = folder_digest(view.data_root / "skills" / "coordinator" / "project" / "route-work")
    local = world.clone / LEDGER
    local.parent.mkdir(parents=True, exist_ok=True)
    local.write_text(yaml.safe_dump({"skills": [{"id": "demo:skill:coordinator/project/route-work",
                                                 "folder": "coordinator/project/route-work", "sha256": digest}]}),
                     encoding="utf-8")
    _block(world, lambda: _snapshot(world))
    assert not _link(world).exists()


def test_an_unreadable_ledger_verifies_nothing(world):
    _commit(world.seed, {LEDGER: "skills: [unclosed\n"}, "broken ledger", verify=False)
    _block(world, lambda: _snapshot(world))
    assert not _link(world).exists()
    assert "(skill_ledger_unreadable" in _text(world)


def test_quickstarts_skills_below_the_owner_are_found(world):
    _commit(world.seed, {QUICKSTART_SKILL_PATH: QUICKSTART_SKILL}, "a skill two folders below its owner")
    _block(world, lambda: _snapshot(world))
    link = _link(world, name="quickstart-run-the-board-scenarios")
    assert (link / "SKILL.md").read_text(encoding="utf-8") == QUICKSTART_SKILL


def test_a_card_that_lists_its_files_still_gets_the_data_places_skills(world):
    _commit(world.seed, {QUICKSTART_SKILL_PATH: QUICKSTART_SKILL}, "quickstart skill")
    (world.clone / "projects" / "demo" / "notes.md").write_text("# The card's instructions\n", encoding="utf-8")
    state = _card_block(world, lambda: _snapshot(world))
    assert state.get("state") == "written", state
    assert _link(world, name="quickstart-run-the-board-scenarios").is_symlink()
    assert _link(world).is_symlink()
    text = _text(world)
    assert "projects/demo/notes.md" in text                       # the card's files stay the block's files
    assert "## Project skills" in text and f"The team's skills are read from `git:apps/projects/demo`" in text


def test_a_card_branch_core_failure_is_one_coded_line_and_removes_the_links(world):
    (world.clone / "projects" / "demo" / "notes.md").write_text("# The card's instructions\n", encoding="utf-8")
    _card_block(world, lambda: _snapshot(world))
    assert _link(world).is_symlink()

    def refused():
        from project_board.client.relay_core_view import CoreViewError
        raise CoreViewError("core_view_fetch_failed", "The Core's repository did not answer.", step="fetch")

    _card_block(world, refused)
    assert not _link(world).exists() and not _link(world).is_symlink()
    text = _text(world)
    assert "Not read: The Core's repository did not answer. (core_view_fetch_failed)" in text
    assert "projects/demo/notes.md" in text


def test_a_data_place_copy_of_the_shipped_board_skill_is_never_linked(world):
    copy = "projects/demo/data/skills/project-board/problem-board/agents/problem-board-worker/SKILL.md"
    _commit(world.seed, {copy: "---\nid: demo:skill:project-board/problem-board/agents/problem-board-worker\n"
                               "name: problem-board-worker\ndescription: copy\n---\n# Copy\n"}, "a copy")
    _block(world, lambda: _snapshot(world))
    assert not _link(world, name="problem-board-worker").exists()
    assert "(skill_name_shipped_by_pb" in _text(world)


def test_skills_go_only_into_the_projects_workspace_never_an_account_folder(world, tmp_path, monkeypatch):
    home = tmp_path / "home"
    accounts = home / ".claude-accounts" / "someone@example.com"
    for folder in (home / ".claude", accounts, home / ".codex"):
        folder.mkdir(parents=True)
    monkeypatch.setenv("HOME", str(home))
    monkeypatch.setenv("CLAUDE_CONFIG_DIR", str(accounts))
    monkeypatch.setenv("CODEX_HOME", str(home / ".codex"))
    _block(world, lambda: _snapshot(world))
    assert _link(world).is_symlink()
    assert not any(path.name == "skills" for path in home.rglob("*")), sorted(home.rglob("*"))
    target = Path(os.path.normpath(_link(world).parent / os.readlink(_link(world))))
    assert world.workspace in target.parents                     # the link points into this workspace's own view


def test_two_projects_keep_their_own_links_in_their_own_folders(world):
    # W1060: a further project has its own <alias>/<project>/ folder, and pb worker context is given that folder
    # (cli._project_folder), so its views live under <alias>/<project>/.pb/context and its links under
    # <alias>/<project>/.claude/skills. pb manages a folder's links only against that folder's own views.
    import asyncio

    from project_board.client import relay_core_view as cv
    from project_board.client.core_skills import ensure_skill_links
    from test_w1082_core_context import REPOSITORY

    other = world.workspace / "other-project"
    other.mkdir()
    view = asyncio.run(cv.context_snapshot(clone=world.clone, core_path="projects/demo", state_root=other / ".pb",
                                           project_id="other", expected_repository=REPOSITORY))
    skills, _ = core_skills_verified(view.data_root, other)
    assert ensure_skill_links(other, "claude-code", skills).linked == ["route-work"]
    _block(world, lambda: _snapshot(world))
    assert _link(world).is_symlink()

    # The first project's skill goes away there; the other project's link to its own view stays.
    _commit(world.seed, {SKILL_PATH: None}, "the first project drops the skill")
    _block(world, lambda: _snapshot(world))
    assert not _link(world).exists() and not _link(world).is_symlink()
    other_link = other / ".claude" / "skills" / "route-work"
    assert other_link.is_symlink() and (other_link / "SKILL.md").read_text(encoding="utf-8") == SKILL
    assert other / ".pb" / "context" in Path(os.path.normpath(other_link.parent / os.readlink(other_link))).parents


def test_the_digest_is_the_paths_and_bytes_in_order(tmp_path):
    folder = tmp_path / "skill"
    (folder / "b").mkdir(parents=True)
    (folder / "SKILL.md").write_text("x", encoding="utf-8")
    (folder / "b" / "c.md").write_text("y", encoding="utf-8")
    first = folder_digest(folder)
    (folder / "b" / "c.md").write_text("z", encoding="utf-8")
    assert folder_digest(folder) != first
    (folder / "b" / "c.md").write_text("y", encoding="utf-8")
    assert folder_digest(folder) == first
    (folder / "b" / "c.md").rename(folder / "b" / "d.md")
    assert folder_digest(folder) != first


def test_a_skill_at_its_tree_path_takes_its_owner_from_front_matter_and_the_old_layout_still_reads(tmp_path, caplog):
    """The product tree reshape (the operator said yes, 8 Dec 2026): a skill sits at skills/<tree path>/<skill>/ with
    its owner in front matter. A data place not yet moved (skills/<owner>/<tree path>/<skill>/, no owner line) still
    gives the owner by its first folder, logged by code, so pb and the data roll out in either order."""

    data = tmp_path / "data"
    (data / "skills" / "project-board" / "run-scenarios").mkdir(parents=True)
    (data / "skills" / "keeper" / "project-board" / "audit").mkdir(parents=True)
    (data / "project.yaml").write_text("knowledge:\n  skill_owners:\n  - id: quickstart-maintainer\n  - id: keeper\n",
                                       encoding="utf-8")
    (data / "skills" / "project-board" / "run-scenarios" / "SKILL.md").write_text(
        "---\nid: demo:skill:project-board/run-scenarios\nowner: quickstart-maintainer\nname: run-scenarios\n---\n# Run\n",
        encoding="utf-8")
    (data / "skills" / "keeper" / "project-board" / "audit" / "SKILL.md").write_text(
        "---\nid: demo:skill:keeper/project-board/audit\nname: audit\n---\n# Audit\n", encoding="utf-8")
    caplog.set_level("INFO", logger="project_board.client.core_skills")
    skills, _ = core_skills_verified(data, tmp_path)
    by_name = {skill.name: skill for skill in skills}
    moved = by_name["run-scenarios"]
    assert moved.owner == "quickstart-maintainer" and moved.owner_declared
    assert moved.relative == "project-board/run-scenarios"
    old = by_name["audit"]
    assert old.owner == "keeper" and old.owner_declared
    fallbacks = [r.getMessage() for r in caplog.records if "code=skill_owner_from_folder" in r.getMessage()]
    assert fallbacks == ["Problem Board core skill outcome=read code=skill_owner_from_folder folder=keeper/project-board/audit"]
