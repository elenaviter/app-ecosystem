"""W1219 step 3: the board's built-in skills go once into each agent's account profile.

The operator, 7 Dec 2026 23:29-23:31Z: "board skills - in the account profile on machine (claude account, codex
account). per project - in the per agent". Neither runtime lets a project skill win over a user skill of the same
name (Claude Code: "personal over project"; Codex: "both can appear"), so a built-in stays out of a profile while a
project served through it has its own of that name, and is linked in the other projects' workspaces instead.
"""

from __future__ import annotations

import logging
from pathlib import Path

import pytest

from project_board.client import account_skills as acc
from project_board.client.cli import _project_files_block
from project_board.client.core_skills import core_skills_verified
from test_w1082_core_context import (  # noqa: F401 - world is a fixture
    CLAUDE, _knowledge, _snapshot, _verify_all, world,
)

DIGEST = "b" * 64
BUILTIN = ("---\nid: pm-center:skill:pm-center/use-pm-center\nname: use-pm-center\n"
           "description: How to work with PM Center\n---\n# Use PM Center\n")
OTHER = "---\nid: pm-center:skill:pm-center/route-work\nname: route-work\ndescription: built-in\n---\n# Built-in\n"


def _board_copy(root: Path, extra: dict[str, str] | None = None, *, verify: bool = True) -> Path:
    """A held copy as builtins_cache keeps it: <root>/<digest>/data, a complete marker, and the current digest."""

    data = root / DIGEST / "data"
    files = {"skills/pm-center/use-pm-center/SKILL.md": BUILTIN, **(extra or {})}
    for relative, text in files.items():
        (data / relative).parent.mkdir(parents=True, exist_ok=True)
        (data / relative).write_text(text, encoding="utf-8")
    if verify:
        _verify_all(root / DIGEST)
    (root / DIGEST / ".complete").write_text("", encoding="utf-8")
    (root / "current").write_text(DIGEST, encoding="utf-8")
    return data


def _builtins(data: Path, workspace: Path):
    return core_skills_verified(data, workspace, builtin=True)[0]


def test_verified_builtins_go_into_the_profile_and_a_name_the_person_holds_is_never_overwritten(tmp_path, caplog):
    root, profile, workspace = tmp_path / "pm-center-builtins", tmp_path / "account" / "skills", tmp_path / "ws"
    workspace.mkdir()
    data = _board_copy(root, {"skills/project-board/problem-board-worker/SKILL.md":
                              "---\nid: x\nname: problem-board-worker\n---\n# no\n",
                              "skills/pm-center/mine/SKILL.md": "---\nid: m\nname: mine\n---\n# theirs\n",
                              "skills/pm-center/later/SKILL.md": "---\nid: l\nname: later\n---\n# l\n"})
    (data / "skills/pm-center/later/SKILL.md").write_text("---\nid: l\nname: later\n---\n# changed\n")  # unverified
    (profile / "mine").mkdir(parents=True)                                       # the person's own skill
    with caplog.at_level(logging.INFO, logger=acc.LOGGER.name):
        result = acc.install(profile, root, _builtins(data, workspace), workspace=str(workspace), project_names=())
    assert result.linked == ["use-pm-center"]
    assert (profile / "use-pm-center" / "SKILL.md").read_text(encoding="utf-8") == BUILTIN
    assert dict(result.refused) == {"mine": "skill_name_taken"}
    # pb's own skill of the name is never even a candidate (core_skills marks it skill_name_shipped_by_pb)
    assert not (profile / "problem-board-worker").exists()
    assert (profile / "mine").is_dir() and not (profile / "mine").is_symlink()
    assert not (profile / "later").exists()                                      # never linked unverified
    assert "outcome=refused code=skill_name_taken skill=mine" in caplog.text


def test_a_project_with_its_own_skill_of_the_name_moves_the_builtin_out_and_back(tmp_path, caplog):
    root, profile = tmp_path / "pm-center-builtins", tmp_path / "account" / "skills"
    first, second = tmp_path / "ws-a", tmp_path / "ws-b"
    first.mkdir(), second.mkdir()
    data = _board_copy(root, {"skills/pm-center/route-work/SKILL.md": OTHER})
    builtin = _builtins(data, first)
    acc.install(profile, root, builtin, workspace=str(second), project_names=())
    assert (profile / "route-work").is_symlink()
    with caplog.at_level(logging.INFO, logger=acc.LOGGER.name):
        result = acc.install(profile, root, builtin, workspace=str(first), project_names={"route-work"})
    assert result.withheld == ["route-work"] and not (profile / "route-work").exists()
    assert "outcome=moved_out code=skill_shadowed_by_project skill=route-work" in caplog.text
    assert f"project_workspaces={first}" in caplog.text
    # the other project's pass sees the profile withholds it, so its workspace gets it
    assert acc.install(profile, root, builtin, workspace=str(second), project_names=()).withheld == ["route-work"]
    # the project drops its own: the built-in returns to the profile
    with caplog.at_level(logging.INFO, logger=acc.LOGGER.name):
        back = acc.install(profile, root, builtin, workspace=str(first), project_names=())
    assert "route-work" in back.linked and (profile / "route-work").is_symlink()
    assert "outcome=moved_in code=- skill=route-work" in caplog.text


def test_a_workspace_that_is_gone_no_longer_withholds_anything(tmp_path):
    root, profile, gone, here = (tmp_path / "pm-center-builtins", tmp_path / "account" / "skills",
                                 tmp_path / "gone", tmp_path / "here")
    gone.mkdir(), here.mkdir()
    data = _board_copy(root)
    builtin = _builtins(data, here)
    acc.install(profile, root, builtin, workspace=str(gone), project_names={"use-pm-center"})
    gone.rmdir()
    assert acc.install(profile, root, builtin, workspace=str(here), project_names=()).linked == ["use-pm-center"]


def test_the_profile_folder_is_the_runtimes_own(tmp_path):
    assert acc.account_skill_dir("claude-code", environ={"CLAUDE_CONFIG_DIR": str(tmp_path / "acct")}) == \
        tmp_path / "acct" / "skills"
    assert acc.account_skill_dir("codex", home=tmp_path) == tmp_path / ".agents" / "skills"
    assert acc.account_skill_dir("other") is None


# --- through pb worker context ---------------------------------------------------------------------------------------

def _context(world, root):
    return _project_files_block(str(world.workspace), CLAUDE, "demo",
                                {"known": True, "files": [], "files_revision": 5, "goal": ""},
                                knowledge=_knowledge(), knowledge_fields={"knowledge_state": "present"},
                                core_context=lambda: _snapshot(world), builtins_root=root)


def test_context_installs_the_boards_skills_in_the_account_and_says_so(world, tmp_path, monkeypatch):
    monkeypatch.setenv("CLAUDE_CONFIG_DIR", str(tmp_path / "acct"))
    root = tmp_path / "pm-center-builtins"
    _board_copy(root)
    _context(world, root)
    profile = tmp_path / "acct" / "skills"
    assert (profile / "use-pm-center" / "SKILL.md").read_text(encoding="utf-8") == BUILTIN
    assert not (world.workspace / ".claude/skills/use-pm-center").exists()    # one home: the account
    assert (world.workspace / ".claude/skills/route-work").is_symlink()          # the project's own, per agent
    text = (world.workspace / "AGENTS.md").read_text(encoding="utf-8")
    assert "Read from the board's copy on this machine." in text
    assert f"`use-pm-center` (owner `pm-center`; installed in this agent's account profile as `{profile}/use-pm-center`)" \
        in text


def test_a_builtin_the_profile_withholds_is_linked_in_this_workspace(world, tmp_path, monkeypatch):
    monkeypatch.setenv("CLAUDE_CONFIG_DIR", str(tmp_path / "acct"))
    root = tmp_path / "pm-center-builtins"
    data = _board_copy(root)
    other = tmp_path / "other-project"
    other.mkdir()
    # another project served through this profile has its own use-pm-center
    acc.install(tmp_path / "acct" / "skills", root, _builtins(data, other), workspace=str(other),
                project_names={"use-pm-center"})
    _context(world, root)
    link = world.workspace / ".claude/skills/use-pm-center"
    assert link.is_symlink() and (link / "SKILL.md").read_text(encoding="utf-8") == BUILTIN
    assert not (tmp_path / "acct" / "skills" / "use-pm-center").exists()
    assert "linked as `.claude/skills/use-pm-center`" in (world.workspace / "AGENTS.md").read_text(encoding="utf-8")
    # that project goes: the built-in moves into the profile and leaves this workspace
    other.rmdir()
    _context(world, root)
    assert not link.exists() and not link.is_symlink()
    assert (tmp_path / "acct" / "skills" / "use-pm-center").is_symlink()


def test_without_a_board_copy_the_built_ins_come_as_before(world, tmp_path, monkeypatch):
    monkeypatch.setenv("CLAUDE_CONFIG_DIR", str(tmp_path / "acct"))
    _context(world, tmp_path / "no-copy-yet")
    assert not (tmp_path / "acct" / "skills").exists()


def test_inspect_names_the_folder_each_skill_loads_from_and_logs_a_clash(tmp_path, caplog):
    account, workspace = tmp_path / "acct" / "skills", tmp_path / "ws"
    for folder in (account / "use-pm-center", account / "both", workspace / ".claude/skills/both",
                   workspace / ".claude/skills/route-work"):
        folder.mkdir(parents=True)
        (folder / "SKILL.md").write_text("# x\n")
    env = {"CLAUDE_CONFIG_DIR": str(tmp_path / "acct")}
    with caplog.at_level(logging.WARNING, logger=acc.LOGGER.name):
        rows = {row["name"]: row for row in acc.loaded_from("claude-code", workspace, environ=env)}
    assert rows["use-pm-center"]["loads"] == str(account / "use-pm-center")
    assert rows["route-work"]["loads"] == str(workspace / ".claude/skills/route-work")
    assert rows["both"]["loads"] == str(account / "both") and rows["both"]["clash"] == "skill_clash_account_wins"
    assert "outcome=clash code=skill_clash_account_wins skill=both" in caplog.text
    (workspace / ".agents/skills/both").mkdir(parents=True)
    (workspace / ".agents/skills/both/SKILL.md").write_text("# x\n")
    (tmp_path / ".agents/skills/both").mkdir(parents=True)
    (tmp_path / ".agents/skills/both/SKILL.md").write_text("# x\n")
    [codex] = acc.loaded_from("codex", workspace, home=tmp_path)
    assert codex["clash"] == "skill_clash_both_shown" and " and " in codex["loads"]


def test_a_failed_publish_lock_also_retires_a_workspace_link_into_the_boards_copy(world, tmp_path, monkeypatch):
    """claude-test's review of #1328: the failure paths remove pb's links into the board's copy too."""
    from project_board.client.cli import _publish_lock_failed

    monkeypatch.setenv("CLAUDE_CONFIG_DIR", str(tmp_path / "acct"))
    root = tmp_path / "pm-center-builtins"
    data = _board_copy(root)
    other = tmp_path / "other-project"
    other.mkdir()
    acc.install(tmp_path / "acct" / "skills", root, _builtins(data, other), workspace=str(other),
                project_names={"use-pm-center"})
    _context(world, root)
    link = world.workspace / ".claude/skills/use-pm-center"
    assert link.is_symlink()
    _publish_lock_failed(str(world.workspace), alias="alias", runtime_kind="claude-code", project_id="demo",
                         files={"known": True, "files": [], "files_revision": 5}, location="git:apps/projects/demo",
                         error=OSError("locked"), core_branch=True, builtins_root=root)
    assert not link.is_symlink()
