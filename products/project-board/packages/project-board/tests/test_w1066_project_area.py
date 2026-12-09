"""W1066: an agent reads its project's files from the knowledge package once the card lists none.

Design note and amendment 1 on W1066 (reviewed by claude-app@e-home, 2 Dec): the card's files while it lists any;
then the package's project area (read first: wiki/project/instructions.md and the pages its first section links);
one line when this agent cannot read the package; no fallback to the card. F2: the hosts index follows a git:
package once the card lists none.
"""

from __future__ import annotations

from pathlib import Path
from types import SimpleNamespace

import pytest

from project_board.client import knowledge_location as kl
from project_board.client.cli import _project_files_block
from project_board.client.project_area import read_project_area
from project_board.contract.errors import DomainError

LOCATION = "git:apps/projects/demo"
INDEX = """\
version: 1
hosts:
  - host_id: build-1
    agents: [alias]
  - host_id: main-mac
    agents: [other@main-mac]
"""


def _page(summary: str, body: str = "Text.") -> str:
    return f"---\nid: knowledge:wiki:x\ntitle: T\nsummary: {summary}\n---\n{body}\n"


def _package(workspace: Path, *, instructions: bool = True, index: bool = False) -> Path:
    # The data location is the project root; the knowledge is under data/ (W1082 finding 1).
    root = workspace / "apps" / "projects" / "demo" / "data"
    (root / "wiki" / "project" / "facts").mkdir(parents=True)
    (root / "wiki" / "project" / "environment").mkdir(parents=True)
    if instructions:
        (root / "wiki" / "project" / "instructions.md").write_text(_page(
            "What every agent reads first",
            "# Instructions\n\nRead [the rules](rules.md) and [a fact](facts/ruling.md) first; "
            "[outside](../../../../etc.md) and [web](https://example.test/x.md) are not pages.\n\n"
            "## Later\n\nSee [the host](environment/build-1.md).\n"), encoding="utf-8")
    (root / "wiki" / "project" / "rules.md").write_text(_page("House rules"), encoding="utf-8")
    (root / "wiki" / "project" / "facts" / "ruling.md").write_text(_page("A ruling, quoted"), encoding="utf-8")
    (root / "wiki" / "project" / "environment" / "build-1.md").write_text(_page("How to work on build-1"),
                                                                         encoding="utf-8")
    skill = root / "skills" / "coordinator" / "project" / "route-work"
    skill.mkdir(parents=True)
    (skill / "SKILL.md").write_text(_page("How the coordinator routes work"), encoding="utf-8")
    if index:
        hosts = root / "wiki" / "project" / "environment" / "hosts"
        hosts.mkdir(parents=True)
        (hosts / "hosts.yaml").write_text(INDEX, encoding="utf-8")
    return root


def _workspace(tmp_path: Path) -> Path:
    workspace = tmp_path / "alias"
    workspace.mkdir()
    return workspace


def _knowledge(location: str = LOCATION, revision: int = 3) -> dict:
    return {"known": True, "location": location, "release": "0.2.0", "keeper_host": "",
            "knowledge_revision": revision}


def test_the_read_first_set_is_instructions_and_the_pages_its_first_section_links(tmp_path):
    workspace = _workspace(tmp_path)
    _package(workspace)
    area = read_project_area(str(workspace), _knowledge())
    assert [str(item.path) for item in area.read_first] == [
        "wiki/project/instructions.md", "wiki/project/rules.md", "wiki/project/facts/ruling.md"]
    assert area.read_first[0].summary == "What every agent reads first"
    # A link of a later section, an escape from the package and a web link are not read first.
    further = {str(item.path): item.summary for item in area.further}
    assert further == {"wiki/project/environment/build-1.md": "How to work on build-1",
                       "skills/coordinator/project/route-work/SKILL.md": "How the coordinator routes work"}
    assert str(area.local_root) == "apps/projects/demo/data"   # the knowledge root (W1082 finding 1)


@pytest.mark.parametrize("location", ["host:build-1:~/k", "", "git:apps"])
def test_only_a_git_package_with_a_project_area_is_read(tmp_path, location):
    workspace = _workspace(tmp_path)
    _package(workspace)
    assert read_project_area(str(workspace), _knowledge(location)) is None


def test_a_package_without_instructions_has_no_project_area(tmp_path):
    workspace = _workspace(tmp_path)
    _package(workspace, instructions=False)
    assert read_project_area(str(workspace), _knowledge()) is None


CLAUDE = SimpleNamespace(runtime_kind="claude-code", worker_alias="alias")
CODEX = SimpleNamespace(runtime_kind="codex", worker_alias="alias")


COMMIT = "c" * 40


def _view(workspace: Path):
    """W1082 track B: the resolver, as a view over the package in this workspace at a fixed commit (rendering only;
    the commit resolution itself is covered in test_w1082_core_context.py)."""

    from project_board.client.relay_core_view import CoreContext

    data = workspace / "apps" / "projects" / "demo" / "data"
    return lambda: CoreContext(data_root=data, view_root=data.parent, commit=COMMIT, branch="main")


def _files(rows=(), revision=5):
    return {"known": True, "files": list(rows), "files_revision": revision, "goal": ""}


def test_while_the_card_lists_files_they_make_the_block_even_with_a_package(tmp_path):
    workspace = _workspace(tmp_path)
    _package(workspace)
    (workspace / "apps" / ".git").mkdir()  # a clone, so the listed file reads as present
    (workspace / "apps" / "proj").mkdir()
    (workspace / "apps" / "proj" / "facts.md").write_text("facts", encoding="utf-8")
    state = _project_files_block(str(workspace), CLAUDE, "demo", _files(
        [{"alias": "apps", "path": "proj/facts.md", "purpose": "facts"}]), knowledge=_knowledge())
    text = (workspace / "AGENTS.md").read_text(encoding="utf-8")
    assert "source" not in state and "from the project card" in text
    # W1305: a Card file in the data place's repository is read only from the board's copy, never the clone; with no
    # copy here, it is one line with its code, not dropped and not imported from the clone.
    assert "## Facts: `apps/proj/facts.md`" in text and "(core_view_context_unresolved)" in text
    assert "@apps/proj/facts.md" not in text
    assert "knowledge package" not in text


def test_once_the_card_lists_none_the_block_comes_from_the_package(tmp_path):
    workspace = _workspace(tmp_path)
    _package(workspace)
    state = _project_files_block(str(workspace), CLAUDE, "demo", _files(), knowledge=_knowledge(revision=7),
                                 knowledge_fields={"knowledge_state": "present"}, core_context=_view(workspace))
    assert state["source"] == "package" and state["state"] == "written"
    text = (workspace / "AGENTS.md").read_text(encoding="utf-8")
    assert "knowledge_revision=7" in text
    assert f"Read at commit `{COMMIT}` of the Core's default branch `main`" in text
    assert "@apps/projects/demo/data/wiki/project/instructions.md" in text
    assert "@apps/projects/demo/data/wiki/project/facts/ruling.md" in text
    assert "- `apps/projects/demo/data/wiki/project/environment/build-1.md`: How to work on build-1" in text
    assert "@AGENTS.md" in (workspace / "CLAUDE.md").read_text(encoding="utf-8")
    _project_files_block(str(workspace), CODEX, "demo", _files(), knowledge=_knowledge(),
                         knowledge_fields={"knowledge_state": "present"}, core_context=_view(workspace))
    codex = (workspace / "AGENTS.md").read_text(encoding="utf-8")
    assert "Read `apps/projects/demo/data/wiki/project/instructions.md` at the start of every session." in codex


# "missing" (a clone that predates the Core folder) is resolved from the remote since review of #1065; see
# test_w1082_core_context.py::test_a_clone_that_predates_the_core_folder_is_read_through_the_context_path.
@pytest.mark.parametrize(("state", "words"), [("not_cloned", "clone it"), ("elsewhere", "another host")])
def test_a_package_not_readable_here_is_one_line_and_never_the_card(tmp_path, state, words):
    workspace = _workspace(tmp_path)
    _project_files_block(str(workspace), CLAUDE, "demo", _files(), knowledge=_knowledge(),
                         knowledge_fields={"knowledge_state": state})
    text = (workspace / "AGENTS.md").read_text(encoding="utf-8")
    assert f"(`{state}`, core_unreadable)" in text and words in text and "@apps/" not in text


def test_a_configured_core_without_instructions_is_coded_even_for_a_new_project(tmp_path):
    """Contract review of track B, F1 (A's contract, adopting-the-package.md section 4): a configured Core with no
    instructions is a visible coded failure at files revision 0 too; this replaces W1066 review F2's empty block for
    a configured Core. Only an unset Core keeps writing nothing (the next test)."""
    workspace = _workspace(tmp_path)
    _package(workspace, instructions=False)
    (workspace / "AGENTS.md").write_text("# Mine\n", encoding="utf-8")
    state = _project_files_block(str(workspace), CLAUDE, "demo", _files(revision=0), knowledge=_knowledge(),
                                 knowledge_fields={"knowledge_state": "present"}, core_context=_view(workspace))
    assert state["state"] == "written"
    text = (workspace / "AGENTS.md").read_text(encoding="utf-8")
    assert text.startswith("# Mine\n") and "(core_instructions_missing)" in text


@pytest.mark.parametrize("state", ["present", "elsewhere"])
def test_a_host_location_with_no_card_files_keeps_the_cards_behaviour_review_f1(tmp_path, state):
    """Amendment 1, F1: a host: location is never read as a package here; no card files means no block."""
    workspace = _workspace(tmp_path)
    result = _project_files_block(str(workspace), CLAUDE, "demo", _files(), knowledge=_knowledge("host:build-1:~/k"),
                                  knowledge_fields={"knowledge_state": state})
    assert result.get("source") != "package"
    assert not (workspace / "AGENTS.md").exists()


def test_no_files_and_no_location_writes_no_block(tmp_path):
    workspace = _workspace(tmp_path)
    state = _project_files_block(str(workspace), CLAUDE, "demo", _files(), knowledge=_knowledge(""))
    assert state.get("source") != "package" and not (workspace / "AGENTS.md").exists()


# F2 (amendment 1): the hosts index follows a git: package once the card lists none.

def test_the_hosts_index_is_the_cards_while_listed_then_the_packages(tmp_path):
    workspace = _workspace(tmp_path)
    root = _package(workspace, index=True)
    retired = {"files": [], "knowledge": {"location": LOCATION}}
    assert kl.hosts_index_path(str(workspace), retired) == root / "wiki/project/environment/hosts/hosts.yaml"
    (workspace / "apps" / "proj" / "hosts").mkdir(parents=True)
    (workspace / "apps" / "proj" / "hosts" / "hosts.yaml").write_text(INDEX, encoding="utf-8")
    listed = {"files": [{"alias": "apps", "path": "proj/hosts/hosts.yaml"}], "knowledge": {"location": LOCATION}}
    assert kl.hosts_index_path(str(workspace), listed) == workspace / "apps/proj/hosts/hosts.yaml"
    # A listed index missing from the clone is missing: the package's copy does not stand in for the card's.
    (workspace / "apps" / "proj" / "hosts" / "hosts.yaml").unlink()
    assert kl.hosts_index_path(str(workspace), listed) is None
    assert kl.hosts_index_path(str(workspace), {"files": [], "knowledge": {"location": "host:build-1:~/k"}}) is None


def test_after_retiring_the_keeper_and_host_checks_still_resolve(tmp_path):
    workspace = _workspace(tmp_path)
    _package(workspace, index=True)
    record = {"files": [], "knowledge": {"location": LOCATION, "release": "0.2.0", "keeper_host": "build-1"}}
    fields = kl.knowledge_context(str(workspace), record, "alias")
    assert fields["knowledge_keeper_host"] == "build-1" and fields["knowledge_keeper_here"] is True
    kl.require_known_host(str(workspace), record, "build-1")
    with pytest.raises(DomainError) as refused:
        kl.require_known_host(str(workspace), record, "nowhere")
    assert refused.value.code == "knowledge_host_unknown"


def test_the_knowledge_is_read_under_data_never_at_the_project_root(tmp_path):
    # W1082 finding 1: the card's location is the package's project root (project.yaml beside data/); the knowledge,
    # and so the project area and the package's hosts index, live under data/. A page at the project root is not
    # the package's and is never read as its project area.
    workspace = tmp_path / "ws"
    stray = workspace / "apps" / "projects" / "demo" / "wiki" / "project"
    stray.mkdir(parents=True)
    (stray / "instructions.md").write_text(_page("Not the package's"), encoding="utf-8")
    knowledge = {"known": True, "location": "git:apps/projects/demo", "release": "0.2.0"}
    assert read_project_area(str(workspace), knowledge) is None
    root = _package(workspace, index=True)
    assert root == workspace / "apps" / "projects" / "demo" / "data"
    area = read_project_area(str(workspace), knowledge)
    assert area is not None and area.root == root
    retired = {"files": [], "knowledge": knowledge}
    assert kl.hosts_index_path(str(workspace), retired) == root / "wiki/project/environment/hosts/hosts.yaml"



@pytest.mark.parametrize("revision", [0, 5])
@pytest.mark.parametrize(("data", "code", "step"), [
    (True, "core_instructions_missing", "migrate the project's Card files"),
    (False, "core_not_initialized", "initialize the Core first"),
])
def test_retired_card_files_and_a_core_without_instructions_is_a_visible_coded_failure(tmp_path, caplog, data,
                                                                                       code, step, revision):
    """W1082 track B (A's contract): once the card's files are retired, a configured Core without instructions is
    never a silent empty block; it names the step that is missing, and the log names its code."""

    import logging

    caplog.set_level(logging.WARNING)
    workspace = _workspace(tmp_path)
    if data:
        _package(workspace, instructions=False)
    else:
        (workspace / "apps" / "projects" / "demo").mkdir(parents=True)
    state = _project_files_block(str(workspace), CLAUDE, "demo", _files(revision=revision), knowledge=_knowledge(),
                                 knowledge_fields={"knowledge_state": "present"}, core_context=_view(workspace))
    assert state["state"] == "written" and state["source"] == "package"
    text = (workspace / "AGENTS.md").read_text(encoding="utf-8")
    assert f"({code})" in text and step in text and LOCATION in text and "@apps/" not in text
    assert any(f"step=context code={code} project=demo state=present location={LOCATION}" in r.getMessage()
               for r in caplog.records)


@pytest.mark.parametrize("revision", [0, 5])
def test_an_unset_core_stays_the_legacy_flow_with_no_block(tmp_path, revision):
    workspace = _workspace(tmp_path)
    state = _project_files_block(str(workspace), CLAUDE, "demo", _files(revision=revision), knowledge=_knowledge(),
                                 knowledge_fields={"knowledge_state": "unset"})
    assert state["state"] == "none" and not (workspace / "AGENTS.md").exists()
