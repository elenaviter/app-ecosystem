"""W1305: the Card's files reach the agents from the board's copy of the data place, never from their clone.

The operator, 9 Dec 2026 11:49:51Z (relayed verbatim by the coordinator): "instrutions is something that the team
must get them in a central way. each machine has that central palce. its the PM center folder per proejct managed by
board and always up to date." The coordinator's precision: the Card's paths stay as they are; only where they are
read from changes. W1318: only a file's body is imported, never its front matter. W1302: a file that can't be read
is one line with its code, never a silent drop.
"""

from __future__ import annotations

from pathlib import Path

from project_board.client.cli import _project_files_block
from project_board.client.relay_core_view import CoreViewError, VIEW_FILES, file_body
from test_w1082_core_context import (  # noqa: F401 - world is a fixture
    CLAUDE, CODEX, _commit, _knowledge, _snapshot, world,
)

FACTS_PATH = "projects/demo/data/procedures/project/project-facts.md"
FACTS = ("---\nid: demo:procedure:project/project-facts\ntitle: Facts\nproject_file: facts\nkeywords:\n- runtime\n"
         "---\n\n# Facts\n\nThe runtime is dev-main.\n")
HOSTS_PATH = "projects/demo/data/procedures/project/hosts/hosts.yaml"
HOSTS = "hosts:\n- id: dev-main\n"


def _card(*rows):
    return {"known": True, "files_revision": 7, "goal": "", "files": list(rows)}


def _row(path, purpose="", alias="apps", description=""):
    return {"alias": alias, "path": path, "purpose": purpose, "description": description}


def _block(world, card, resolver=None, channel=CLAUDE):
    return _project_files_block(str(world.workspace), channel, "demo", card, knowledge=_knowledge(),
                                knowledge_fields={"knowledge_state": "present"},
                                core_context=resolver or (lambda: _snapshot(world)))


def _agents(world) -> str:
    return (world.workspace / "AGENTS.md").read_text(encoding="utf-8")


def _imports(text: str) -> list[str]:
    return [line[1:] for line in text.splitlines() if line.startswith("@")]


def test_the_body_is_the_text_after_the_front_matter_only():
    assert file_body(FACTS) == "# Facts\n\nThe runtime is dev-main.\n"
    assert file_body("# No front matter\n---\nstill text\n") == "# No front matter\n---\nstill text\n"
    assert file_body("---\nid: x\n---") == ""
    assert file_body(HOSTS) == HOSTS


def test_a_card_file_is_imported_from_the_view_as_its_body_and_the_clone_is_never_read(world):
    _commit(world.seed, {FACTS_PATH: FACTS}, "facts")
    # the clone's working tree is stale (it never pulled) and its own copy says something else
    stale = world.clone / FACTS_PATH
    stale.parent.mkdir(parents=True, exist_ok=True)
    stale.write_text("# Stale facts from the clone\n", encoding="utf-8")
    state = _block(world, _card(_row(FACTS_PATH, "facts")))
    assert state.get("state") == "written", state
    text = _agents(world)
    assert f"## Facts: `apps/{FACTS_PATH}`" in text                      # the Card's path, as it is
    [imported] = _imports(text)
    assert imported.startswith(".pb/context/demo/") and f"/{VIEW_FILES}/{FACTS_PATH}" in imported
    body = (world.workspace / imported).read_text(encoding="utf-8")
    assert body == "# Facts\n\nThe runtime is dev-main.\n"               # W1318: no front matter
    assert "Stale facts" not in body
    assert "read from the board's copy at" in text


def test_a_missing_clone_changes_nothing(world):
    _commit(world.seed, {FACTS_PATH: FACTS}, "facts")
    assert not (world.clone / FACTS_PATH).exists()                       # never pulled: absent from the clone
    _block(world, _card(_row(FACTS_PATH, "facts")))
    [imported] = _imports(_agents(world))
    assert (world.workspace / imported).read_text(encoding="utf-8").startswith("# Facts")


def test_a_file_not_at_the_commit_is_one_coded_line_never_dropped_and_never_read_from_the_clone(world):
    only_here = world.clone / FACTS_PATH
    only_here.parent.mkdir(parents=True, exist_ok=True)
    only_here.write_text("# Only in the clone\n", encoding="utf-8")
    _block(world, _card(_row(FACTS_PATH, "facts")))
    text = _agents(world)
    assert f"## Facts: `apps/{FACTS_PATH}`" in text
    assert "(project_file_not_at_commit)" in text
    assert not _imports(text)


def test_a_view_that_cannot_be_read_names_its_code_on_each_file_and_imports_nothing_from_the_clone(world):
    stale = world.clone / FACTS_PATH
    stale.parent.mkdir(parents=True, exist_ok=True)
    stale.write_text("# Stale facts\n", encoding="utf-8")

    def refused():
        raise CoreViewError("core_view_fetch_failed", "The Core's repository did not answer.", step="fetch")

    _block(world, _card(_row(FACTS_PATH, "facts")), resolver=refused)
    text = _agents(world)
    assert f"## Facts: `apps/{FACTS_PATH}`" in text
    assert "The Core's repository did not answer. (core_view_fetch_failed)" in text
    assert not _imports(text)


def test_a_newer_commit_moves_the_import_to_its_view(world):
    _commit(world.seed, {FACTS_PATH: FACTS}, "facts")
    _block(world, _card(_row(FACTS_PATH, "facts")))
    [first] = _imports(_agents(world))
    _commit(world.seed, {FACTS_PATH: FACTS.replace("dev-main", "spark1")}, "facts moved on")
    _block(world, _card(_row(FACTS_PATH, "facts")))
    [second] = _imports(_agents(world))
    assert second != first
    assert "spark1" in (world.workspace / second).read_text(encoding="utf-8")


def test_a_further_file_is_read_from_the_view_and_a_file_in_another_repository_from_the_clone(world):
    _commit(world.seed, {FACTS_PATH: FACTS, HOSTS_PATH: HOSTS}, "facts and hosts")
    other = world.workspace / "kdcube" / "docs" / "guide.md"
    other.parent.mkdir(parents=True)
    (world.workspace / "kdcube" / ".git").mkdir()                        # a clone of another repository
    other.write_text("# Guide\n", encoding="utf-8")
    _block(world, _card(_row(FACTS_PATH, "facts"), _row(HOSTS_PATH, description="The machines."),
                        _row("docs/guide.md", "instructions", alias="kdcube")))
    text = _agents(world)
    assert "@kdcube/docs/guide.md" in text                               # not the data place: the clone, as before
    hosts_line = next(line for line in text.splitlines() if line.endswith(": The machines."))
    assert f"/{VIEW_FILES}/{HOSTS_PATH}`" in hosts_line
    assert (world.workspace / hosts_line.split("`")[1]).read_text(encoding="utf-8") == HOSTS


def test_codex_is_told_the_same_path_to_read(world):
    _commit(world.seed, {FACTS_PATH: FACTS}, "facts")
    _block(world, _card(_row(FACTS_PATH, "facts")), channel=CODEX)
    text = _agents(world)
    line = next(line for line in text.splitlines() if line.startswith("Read `"))
    path = line.split("`")[1]
    assert f"/{VIEW_FILES}/{FACTS_PATH}" in path
    assert (world.workspace / path).read_text(encoding="utf-8").startswith("# Facts")


def test_the_view_the_block_refers_to_is_made_current_so_it_is_never_pruned(world):
    _commit(world.seed, {FACTS_PATH: FACTS}, "facts")
    _block(world, _card(_row(FACTS_PATH, "facts")))
    [imported] = _imports(_agents(world))
    key = Path(imported).parts[3]
    project_state = world.workspace / ".pb" / "context" / "demo"
    assert (project_state / "current").read_text(encoding="utf-8").strip() == key
    assert not (project_state / key / ".replaced").exists()


# W1318 (the operator, 9 Dec 2026: "use instead the catalog"; "however on "machines" tehre's always the local pm
# center"): with project-files.yaml in the board's copy, the list is the catalog, read on this machine.

CATALOG_PATH = "projects/demo/data/project-files.yaml"
CATALOG = """files:
- slot: additional
  path: procedures/project/hosts/hosts.yaml
  read_when: If you act on a machine.
- slot: facts
  path: procedures/project/project-facts.md
  description: Facts in force now
"""


def test_the_catalog_in_the_boards_copy_is_the_list_and_the_cards_list_is_not_read(world):
    _commit(world.seed, {FACTS_PATH: FACTS, HOSTS_PATH: HOSTS, CATALOG_PATH: CATALOG}, "catalog")
    _block(world, _card(_row("projects/demo/data/procedures/project/old.md", "instructions")))
    text = _agents(world)
    assert f"## Facts: `apps/{FACTS_PATH}`" in text and "old.md" not in text
    assert "If you act on a machine." in text and HOSTS_PATH in text
    assert text.index(FACTS_PATH) < text.index(HOSTS_PATH)                 # core slots first
    assert len(_imports(text)) == 1                                         # facts imported; hosts listed as further


def test_a_catalog_that_cannot_be_read_is_one_coded_line_never_the_cards_list(world):
    _commit(world.seed, {FACTS_PATH: FACTS, CATALOG_PATH: "files: [unclosed"}, "broken catalog")
    _block(world, _card(_row(FACTS_PATH, "facts")))
    text = _agents(world)
    assert "(project_files_invalid)" in text and f"## Facts: `apps/{FACTS_PATH}`" not in text
    assert not _imports(text)
