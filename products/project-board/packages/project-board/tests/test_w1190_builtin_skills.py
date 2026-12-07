"""W1190: the package's built-in skills reach the agents from where the data place binds its built-ins.

The coordinator's decision, 7 Dec 2026 about 13:30Z: the built-in skills are read from the data place's declared
``builtins: {repository, path}`` through the machine's serving clone at the view's commit, never from the public
pm-center wheel (the operator, 6 Dec 2026, kdcube/applications #1700: "i really do not want to make this open
source"), and verified against the keeper's ledger in the built-ins' own ``skills/verified.yaml``. A project skill of
the same name wins; a machine whose clone is not the built-ins' repository says so in the block.
"""

from __future__ import annotations

from project_board.client.core_skills import folder_digest
from test_w1082_core_context import (  # noqa: F401 - world is a fixture
    SKILL, _block, _commit, _snapshot, world,
)

PROJECT_YAML = "projects/demo/data/project.yaml"
BUILTINS = "pkg/data"
BUILTIN_PATH = "pkg/data/skills/pm-center/use-pm-center/SKILL.md"
BUILTIN = ("---\nid: pm-center:skill:pm-center/use-pm-center\nname: use-pm-center\n"
           "description: How to work with PM Center\n---\n# Use PM Center\n")
BUILTIN_LEDGER = "pkg/data/skills/verified.yaml"


def _bind(world, repository="apps", path=BUILTINS, extra=None, verify=True):
    files = {PROJECT_YAML: f"knowledge:\n  namespace: demo\nbuiltins:\n  repository: {repository}\n  path: {path}\n",
             BUILTIN_PATH: BUILTIN}
    files.update(extra or {})
    return _commit(world.seed, files, "bind the built-ins", verify=verify)


def _link(world, name, folder=".claude/skills"):
    return world.workspace / folder / name


def _text(world):
    return (world.workspace / "AGENTS.md").read_text(encoding="utf-8")


def test_a_verified_builtin_skill_is_linked_from_the_same_commit(world):
    commit = _bind(world)
    view = _snapshot(world)
    assert view.commit == commit and view.builtins_code == "" and view.builtins_place == "apps:pkg/data"
    assert view.builtins_root == view.view_root / "pkg" / "data"
    _block(world, lambda: _snapshot(world))
    assert (_link(world, "use-pm-center") / "SKILL.md").read_text(encoding="utf-8") == BUILTIN
    assert _link(world, "route-work").is_symlink()           # the project's own skill too
    text = _text(world)
    assert "### Built-in skills" in text and "Read from `apps:pkg/data` at the same commit" in text
    assert "`use-pm-center` (owner `pm-center`; linked as `.claude/skills/use-pm-center`)" in text


def test_only_the_builtins_skills_enter_the_view(world):
    _bind(world, extra={"pkg/data/wiki/private.md": "# not context\n", "pkg/notes.txt": "no\n"})
    view = _snapshot(world)
    assert (view.view_root / "pkg" / "data" / "skills" / "verified.yaml").is_file()
    assert not (view.view_root / "pkg" / "data" / "wiki").exists()
    assert not (view.view_root / "pkg" / "notes.txt").exists()


def test_a_builtin_skill_without_the_keepers_entry_is_listed_never_linked(world):
    _bind(world, verify=False)
    _block(world, lambda: _snapshot(world))
    assert not _link(world, "use-pm-center").exists()
    digest = folder_digest(_snapshot(world).builtins_root / "skills" / "pm-center" / "use-pm-center")
    text = _text(world)
    assert "(skill_unverified; folder `pm-center/use-pm-center`, digest `" + digest + "`)" in text


def test_a_change_after_verification_unlinks_the_builtin_skill(world):
    _bind(world)
    _block(world, lambda: _snapshot(world))
    assert _link(world, "use-pm-center").is_symlink()
    _commit(world.seed, {BUILTIN_PATH: BUILTIN + "changed\n"}, "edit", verify=False)
    _block(world, lambda: _snapshot(world))
    assert not _link(world, "use-pm-center").exists() and not _link(world, "use-pm-center").is_symlink()
    assert "(skill_changed_since_verified;" in _text(world)


def test_the_projects_skill_of_the_same_name_wins(world):
    _bind(world, extra={"pkg/data/skills/pm-center/route-work/SKILL.md":
                        "---\nid: pm-center:skill:pm-center/route-work\nname: route-work\ndescription: b\n---\n# B\n"})
    _block(world, lambda: _snapshot(world))
    assert (_link(world, "route-work") / "SKILL.md").read_text(encoding="utf-8") == SKILL
    text = _text(world)
    assert "the project has its own skill of this name, which is the one used (skill_shadowed_by_project;" in text
    assert "skill_name_duplicate" not in text


def test_an_unverified_project_skill_still_shadows_the_builtin_one(world):
    _bind(world, extra={"pkg/data/skills/pm-center/route-work/SKILL.md":
                        "---\nid: pm-center:skill:pm-center/route-work\nname: route-work\ndescription: b\n---\n# B\n"})
    _commit(world.seed, {"projects/demo/data/skills/verified.yaml": "skills: []\n"}, "unverify", verify=False)
    _block(world, lambda: _snapshot(world))
    assert not _link(world, "route-work").exists()
    assert "(skill_shadowed_by_project;" in _text(world)


def test_builtins_in_another_repository_are_named_not_on_this_machine(world):
    _bind(world, repository="other")
    view = _snapshot(world)
    assert view.builtins_root is None and view.builtins_code == "builtins_other_repository"
    _block(world, lambda: _snapshot(world))
    assert not _link(world, "use-pm-center").exists()
    assert ("Not on this machine (`other:pkg/data`): the built-ins are in another repository than this machine's "
            "clone of the data place (builtins_other_repository).") in _text(world)


def test_a_path_that_leaves_the_repository_is_refused(world):
    _bind(world, path="../outside")
    view = _snapshot(world)
    assert view.builtins_root is None and view.builtins_code == "builtins_invalid"


def test_builtins_without_a_skills_folder_say_so(world):
    _commit(world.seed, {PROJECT_YAML: "knowledge:\n  namespace: demo\nbuiltins:\n  repository: apps\n"
                                       "  path: nowhere/data\n"}, "bind to nothing")
    view = _snapshot(world)
    assert view.builtins_root is None and view.builtins_code == "builtins_skills_absent"


def test_a_project_without_builtins_shows_no_builtin_section(world):
    view = _snapshot(world)
    assert view.builtins_root is None and view.builtins_code == "builtins_unset"
    _block(world, lambda: _snapshot(world))
    assert "Built-in skills" not in _text(world)

