"""W1218 part 2: an agent writes a journal entry through the project's serving machine.

A new entry lands in the journal root's layout with PM Center's front matter. Edits apply all or none, and only while
the entry is still at the version the agent read. In a repository the serving machine commits on the newest default
branch (with the project's index when the entry is in a PM Center project) and pushes. A refused push goes to a branch
with a pull request, and a push behind a newer commit is retried once.
"""

from __future__ import annotations

import asyncio
import json
import subprocess
from datetime import datetime, timezone
from pathlib import Path, PurePosixPath
from types import SimpleNamespace

import pytest
import yaml

from project_board.client import cli, journal_write as jw, relay_core_view, relay_journal_write as rjw
from project_board.client.relay_resident import parse_input
from project_board.contract.errors import DomainError

NOW = datetime(2026, 12, 8, 2, 30, 0, tzinfo=timezone.utc)
NODE = "knowledge:ontology:product-tree/relay/idle"
PROJECT = "work:project:alpha-abc"
ROOT = {"path": "docs/journal/alpha", "layout": "dated", "repository": "apps"}


def _new(**kw):
    values = {"title": "Relay idle cost", "node": NODE, "text": "What we measured.", "summary": "Idle CPU, measured.",
              "project_ref": PROJECT, "author": "agent-a@host", "now": NOW, **kw}
    return jw.new_entry(**values)


# --- the entry itself --------------------------------------------------------------------------------------------

def test_a_new_entry_has_the_front_matter_the_journal_reader_takes():
    entry = _new(topic="relay/idle-cost", keywords=["relay", "idle"], see_also=["repo:app-ecosystem/x.md"])
    assert entry.path == "2026/12/relay/idle-cost.md"     # <year>/<month>/<feature path>.md, the running entry
    head, body = entry.data.decode().split("\n---\n\n", 1)
    front = yaml.safe_load(head.removeprefix("---\n"))
    assert front["title"] == "Relay idle cost" and front["product_tree"] == [NODE]
    assert front["recorded_at"] == front["updated_at"] == "2026-12-08T02:30:00Z"
    assert front["project_ref"] == PROJECT and front["entry_ref"].startswith("work:journal:20261208T023000Z:")
    assert front["entry_ref"].endswith(":relay-idle-cost")
    assert (front["keywords"], front["see_also"]) == (["relay", "idle"], ["repo:app-ecosystem/x.md"])
    assert list(front) == ["entry_ref", "project_ref", "title", "summary", "keywords", "see_also", "recorded_at",
                           "updated_at", "product_tree"]     # the procedure's one template, and the node
    assert _new().path == "2026/12/relay-idle-cost.md"       # no feature named: the title's
    assert body == "# Relay idle cost\n\nWhat we measured.\n"
    assert entry.version == jw.entry_version(entry.data)


@pytest.mark.parametrize("kw,code", [({"title": ""}, "journal_write_title_missing"),
                                     ({"node": "relay"}, "journal_write_node_invalid"),
                                     ({"text": "  "}, "journal_write_text_missing"),
                                     ({"text": "x" * (jw.MAX_ENTRY_BYTES + 1)}, "journal_write_too_large")])
def test_an_incomplete_entry_is_refused(kw, code):
    with pytest.raises(DomainError) as refused:
        _new(**kw)
    assert refused.value.code == code


def test_edits_apply_all_or_none_at_the_version_read():
    current = _new().data
    version = jw.entry_version(current)
    later = datetime(2026, 12, 8, 3, 0, 0, tzinfo=timezone.utc)
    done = jw.apply_edits(current, version=version, now=later,
                          edits=[{"old": "What we measured.", "new": "What we measured, twice."},
                                 {"old": "# Relay idle cost", "new": "# Relay idle cost, measured"}])
    text = done.data.decode()
    assert "What we measured, twice." in text and "# Relay idle cost, measured" in text
    assert "updated_at: '2026-12-08T03:00:00Z'" in text and "recorded_at: '2026-12-08T02:30:00Z'" in text
    with pytest.raises(DomainError) as stale:
        jw.apply_edits(current, version="0" * 64, now=later, edits=[{"old": "What", "new": "x"}])
    assert stale.value.code == "journal_write_conflict" and stale.value.details["version"] == version
    with pytest.raises(DomainError) as twice:   # the second edit fails, so the first is not applied either
        jw.apply_edits(current, version=version, now=later,
                       edits=[{"old": "What we measured.", "new": "y"}, {"old": "e", "new": "z"}])
    assert twice.value.code == "journal_write_edit_unmatched" and twice.value.details["edit"] == 1


# --- which journal, and where in it ---------------------------------------------------------------------------------

def test_the_root_is_the_one_holding_an_edit_or_named_or_else_the_first():
    assert rjw.pick_root([ROOT], {"mode": "new"}) == ROOT          # a project with only a dated folder writes there
    roots = [ROOT, {"path": "projects/alpha/data/journals/relay", "layout": "dated", "repository": "apps"}]
    assert rjw.pick_root(roots, {"mode": "new"}) == roots[1]       # the journals node, wherever it is declared
    assert rjw.pick_root(roots, {"mode": "new", "root": "projects/alpha/data/journals/relay"}) == roots[1]
    assert rjw.pick_root(roots, {"mode": "edit", "path": "projects/alpha/data/journals/relay/a.md"}) == roots[1]
    # The older dated folder is history once a journals node is declared (the keeper, 8 Dec 2026).
    for value in ({"mode": "edit", "path": "docs/journal/alpha/2026/12/a.md"},
                  {"mode": "new", "root": "docs/journal/alpha"}):
        with pytest.raises(DomainError) as history:
            rjw.pick_root(roots, value)
        assert history.value.code == "journal_write_root_history"
    for value, code in (({"mode": "edit", "path": "elsewhere/a.md"}, "journal_write_path_unknown"),
                        ({"mode": "edit", "path": "../a.md"}, "journal_write_path_invalid"),
                        ({"mode": "new", "root": "nope"}, "journal_write_root_unknown")):
        with pytest.raises(DomainError) as refused:
            rjw.pick_root(roots, value)
        assert refused.value.code == code
    with pytest.raises(DomainError) as none:
        rjw.pick_root([], {"mode": "new"})
    assert none.value.code == "journal_write_no_journal"


def test_a_new_entry_starts_the_features_running_entry_for_the_month_and_is_never_written_twice(tmp_path):
    value = {"mode": "new", "title": "Relay idle cost", "node": NODE, "text": "t", "author": "a",
             "feature": "relay-cost"}
    dated = rjw.compose(ROOT, tmp_path, value, project_ref=PROJECT, now=NOW)
    assert dated.path == "docs/journal/alpha/2026/12/relay-cost.md"
    (tmp_path / dated.path).parent.mkdir(parents=True)
    (tmp_path / dated.path).write_bytes(b"x")
    with pytest.raises(DomainError) as exists:
        rjw.compose(ROOT, tmp_path, value, project_ref=PROJECT, now=NOW)
    assert exists.value.code == "journal_write_entry_exists" and exists.value.details["path"] == dated.path
    assert "journal-read" in str(exists.value) and "--edits" in str(exists.value)
    # A journals node: the folders are the tree's nodes, one running entry per feature a month.
    node_root = {"path": "projects/alpha/data/journals/relay", "layout": "dated", "repository": "apps"}
    flat = rjw.compose(node_root, tmp_path, value, project_ref=PROJECT, now=NOW)
    assert flat.path == "projects/alpha/data/journals/relay/idle/relay-cost-2026-12.md"
    home_node = rjw.compose(node_root, tmp_path, {**value, "node": "knowledge:ontology:product-tree/relay"},
                            project_ref=PROJECT, now=NOW)
    assert home_node.path == "projects/alpha/data/journals/relay/relay-cost-2026-12.md"   # the home's own node
    # a node outside the home is refused, never filed in the home (the keeper, 8 Dec 2026)
    with pytest.raises(DomainError) as outside:
        rjw.compose(node_root, tmp_path, {**value, "node": "knowledge:ontology:product-tree/voice"},
                    project_ref=PROJECT, now=NOW)
    assert outside.value.code == "journal_write_node_outside_home"
    assert str(outside.value) == "This journal holds the relay part of the product tree; voice isn't in it."
    with pytest.raises(DomainError) as unnamed:
        rjw.compose(node_root, tmp_path, {**value, "feature": ""}, project_ref=PROJECT, now=NOW)
    assert unnamed.value.code == "journal_write_feature_missing"


# --- in a repository ------------------------------------------------------------------------------------------------

def _git(cwd, *args):
    return subprocess.run(["git", *args], cwd=cwd, check=True, capture_output=True, text=True).stdout.strip()


@pytest.fixture
def repository(tmp_path, monkeypatch):
    """A clone with one commit on main, the fetch and push faked at the network edge."""

    clone = tmp_path / "clone"
    clone.mkdir()
    _git(clone, "init", "--quiet", "-b", "main")
    _git(clone, "config", "user.name", "resident")
    _git(clone, "config", "user.email", "resident@example.invalid")
    (clone / "README.md").write_text("x\n")
    _git(clone, "add", ".")
    _git(clone, "commit", "--quiet", "-m", "base")
    _git(clone, "remote", "add", "origin", "https://github.com/acme/apps.git")
    state = SimpleNamespace(pushes=[], answers=[], heads=[])

    async def fetch_newest(*, clone, core_path, state_root, project_id, token, expected_repository):
        return _git(clone, "rev-parse", "main"), "main"

    async def push(args, *, cwd, token="", askpass=None):
        if args[0] != "push":
            return 0, ""
        state.pushes.append(args[-1])
        code, err = state.answers.pop(0) if state.answers else (0, "")
        if code == 0 and args[-1] == "HEAD:refs/heads/main":
            _git(clone, "update-ref", "refs/heads/main", _git(cwd, "rev-parse", "HEAD"))
        return code, err

    monkeypatch.setattr(relay_core_view, "_fetch_newest", fetch_newest)
    monkeypatch.setattr(rjw, "_git_result", push)
    state.clone = clone
    state.state_root = tmp_path / "state"
    return state


def _write(repository, value, **kw):
    return asyncio.run(rjw.write_in_repository(
        clone=repository.clone, repository="acme/apps", root=ROOT, value=value, state_root=repository.state_root,
        project_id="alpha-abc", project_ref=PROJECT, request_id="cv_" + "b2" * 16, token=None,
        now=lambda: NOW, **kw))


NEW = {"mode": "new", "title": "Relay idle cost", "node": NODE, "text": "What we measured.", "feature": "relay-cost",
       "author": "agent-a@host", "author_worker": "claude-code-agent-a"}


def test_a_new_entry_is_committed_on_the_default_branch_and_pushed(repository):
    landed = _write(repository, NEW)
    assert landed["outcome"] == "pushed" and repository.pushes == ["HEAD:refs/heads/main"]
    path = "docs/journal/alpha/2026/12/relay-cost.md"
    assert landed["path"] == path and landed["commit"] == _git(repository.clone, "rev-parse", "main")
    message = _git(repository.clone, "log", "-1", "--format=%B", "main")
    assert message.startswith("Journal: Relay idle cost")
    assert "Co-Authored-By: agent-a@host <claude-code-agent-a>" in message
    data = _git(repository.clone, "show", f"main:{path}")
    assert jw.entry_version((data + "\n").encode()) == landed["version"]
    assert not (repository.state_root / "journal-writes" / ("cv_" + "b2" * 16)).exists()   # worktree removed
    assert _git(repository.clone, "worktree", "list").count("\n") == 0


def test_an_edit_is_applied_on_the_newest_commit_or_refused_with_its_version(repository):
    first = _write(repository, NEW)
    edit = {"mode": "edit", "path": first["path"], "version": first["version"],
            "edits": [{"old": "What we measured.", "new": "What we measured, and why."}], "author": "agent-a@host"}
    second = _write(repository, edit)
    assert second["outcome"] == "pushed" and second["version"] != first["version"]
    assert "and why." in _git(repository.clone, "show", f"main:{first['path']}")
    with pytest.raises(DomainError) as stale:
        _write(repository, edit)   # still at the first version: the entry moved on
    assert stale.value.code == "journal_write_conflict" and stale.value.details["version"] == second["version"]


def test_a_push_behind_a_newer_commit_is_retried_once(repository):
    repository.answers = [(1, " ! [rejected] HEAD -> main (fetch first)"), (0, "")]
    landed = _write(repository, NEW)
    assert landed["outcome"] == "pushed" and repository.pushes == ["HEAD:refs/heads/main"] * 2


def test_a_refused_push_goes_to_a_branch_with_a_pull_request(repository):
    repository.answers = [(1, "remote: error: GH006: Protected branch update failed for refs/heads/main.")]
    opened = []

    def open_pr(repo, key, *, head, base, title, body):
        opened.append((repo, head, base, title))
        return "https://github.com/acme/apps/pull/7"

    landed = _write(repository, NEW, open_pull_request=open_pr)
    assert landed["outcome"] == "pr_opened" and landed["pr_url"] == "https://github.com/acme/apps/pull/7"
    head = repository.pushes[-1].removeprefix("HEAD:refs/heads/")
    assert head.startswith("journal/20261208-relay-cost-") and opened == [
        ("acme/apps", head, "main", "Journal: Relay idle cost")]


def test_any_other_push_failure_is_refused_by_code(repository):
    repository.answers = [(128, "fatal: unable to access")]
    with pytest.raises(DomainError) as refused:
        _write(repository, NEW)
    assert refused.value.code == "journal_write_push_failed"


def test_an_entry_in_a_pm_center_project_carries_its_index_in_the_same_commit(repository, tmp_path):
    project = repository.clone / "projects" / "alpha" / "data"
    (project / "index").mkdir(parents=True)
    (project / "project.yaml").write_text("name: alpha\n")
    (project / "index" / "index.json").write_text("{}\n")
    _git(repository.clone, "add", ".")
    _git(repository.clone, "commit", "--quiet", "-m", "project")
    program = tmp_path / "knowledge"
    program.write_text("#!/bin/sh\n# index-update --package P --project-root ROOT\n"
                       "echo '{\"rebuilt\": true}' > \"$5/data/index/index.json\"\n")
    program.chmod(0o755)
    root = {"path": "projects/alpha/data/journals/relay", "layout": "dated", "repository": "apps"}
    landed = asyncio.run(rjw.write_in_repository(
        clone=repository.clone, repository="acme/apps", root=root, value=NEW, state_root=repository.state_root,
        project_id="alpha-abc", project_ref=PROJECT, request_id="cv_" + "c3" * 16, token=None, now=lambda: NOW,
        program=str(program), package_root="/pkg"))
    changed = _git(repository.clone, "show", "--name-only", "--format=", "main").splitlines()
    assert landed["outcome"] == "pushed" and "projects/alpha/data/index/index.json" in changed
    assert landed["path"] in changed


# --- the version a read gives, and the input the machine takes -------------------------------------------------------

def test_a_journal_read_answer_gets_the_version_of_the_bytes_it_was_read_at(repository):
    landed = _write(repository, NEW)
    answer = {"structuredContent": {"repository": "apps", "path": landed["path"], "title": "Relay idle cost"}}
    version = rjw.entry_version_at({"apps": str(repository.clone)},
                                   {"core": {"repository": "apps", "commit": landed["commit"]}}, answer)
    assert version == landed["version"]
    assert rjw.entry_version_at({}, {}, answer) == ""


def test_the_machine_takes_a_journal_write_up_to_its_own_cap_and_reads_at_16_kb():
    def push(tool, size):
        return {"data": {"kind": "project.resident.view.input.v1",
                         "refs": {"request_id": "cv_" + "d4" * 16, "project_ref": PROJECT},
                         "payload": {"tool": tool, "input": {"text": "x" * size}}}}

    assert parse_input(push("journal_write", 150_000)).tool == "journal_write"
    with pytest.raises(relay_core_view.CoreViewError):
        parse_input(push("knowledge_search", 20_000))
    with pytest.raises(relay_core_view.CoreViewError):
        parse_input(push("journal_write", rjw.WRITE_INPUT_MAX_BYTES + 1))


# --- the command ----------------------------------------------------------------------------------------------------

def test_the_command_builds_a_new_entry_or_an_edit_from_its_files(tmp_path):
    entry = tmp_path / "entry.md"
    entry.write_text("What we measured.")
    args = SimpleNamespace(path="", version="", edits="", title="Relay idle cost", node=NODE, file=str(entry),
                           summary="Idle CPU.", feature="relay-cost", root="")
    assert cli._journal_write_input(args) == {"mode": "new", "node": NODE, "title": "Relay idle cost",
                                              "text": "What we measured.", "summary": "Idle CPU.",
                                              "feature": "relay-cost"}
    edits = tmp_path / "edits.json"
    edits.write_text(json.dumps([{"old": "a", "new": "b"}]))
    args = SimpleNamespace(path="docs/a.md", version="v1", edits=str(edits), title="", node="", file="")
    assert cli._journal_write_input(args) == {"mode": "edit", "path": "docs/a.md", "version": "v1",
                                              "edits": [{"old": "a", "new": "b"}]}
    with pytest.raises(DomainError) as incomplete:
        cli._journal_write_input(SimpleNamespace(path="docs/a.md", version="", edits="", title="", node="", file=""))
    assert incomplete.value.code == "work_journal_edit_incomplete"
    with pytest.raises(DomainError) as missing:
        cli._journal_write_input(SimpleNamespace(path="", version="", edits="", title="T", node="", file=""))
    assert missing.value.code == "work_journal_entry_incomplete"


def test_an_entry_too_large_for_one_write_is_refused_before_it_is_sent(tmp_path):
    entry = tmp_path / "entry.md"
    entry.write_text("x" * 210_000)
    args = SimpleNamespace(path="", version="", edits="", title="Big", node=NODE, file=str(entry), summary="",
                           feature="big", root="")
    with pytest.raises(DomainError) as refused:
        cli._journal_write_input(args)
    assert refused.value.code == "work_journal_entry_too_large"


def test_every_write_result_names_what_the_keepers_hand_off_needs(repository):
    landed = _write(repository, NEW)
    assert {key: landed[key] for key in ("mode", "node", "title", "author", "author_worker")} == {
        "mode": "new", "node": NODE, "title": "Relay idle cost", "author": "agent-a@host",
        "author_worker": "claude-code-agent-a"}



def test_the_commit_names_its_request_so_a_repeat_can_be_recognised(repository):
    _write(repository, NEW)
    assert "PM-Center-Request: cv_" + "b2" * 16 in _git(repository.clone, "log", "-1", "--format=%B", "main")


def test_a_link_inside_the_journal_never_takes_a_write_outside_it(repository, tmp_path):
    outside = tmp_path / "outside"
    outside.mkdir()
    (outside / "entry.md").write_text("x\n")
    journal = repository.clone / "docs" / "journal" / "alpha"
    journal.mkdir(parents=True)
    (journal / "elsewhere").symlink_to(outside)
    _git(repository.clone, "add", ".")
    _git(repository.clone, "commit", "--quiet", "-m", "link")
    edit = {"mode": "edit", "path": "docs/journal/alpha/elsewhere/entry.md",
            "version": jw.entry_version(b"x\n"), "edits": [{"old": "x", "new": "y"}]}
    with pytest.raises(DomainError) as refused:
        _write(repository, edit)
    assert refused.value.code == "journal_write_path_invalid"
    assert (outside / "entry.md").read_text() == "x\n"


def test_a_write_that_outlasts_its_wait_says_it_may_still_land(monkeypatch, tmp_path):
    def invoke(args, *, action, object_ref, payload):
        return {"request_id": "cv_" + "e5" * 16, "state": "requested"}

    monkeypatch.setattr(cli, "_coordinate_invoke", invoke)

    def never(*a, **kw):
        raise DomainError("knowledge_answer_timeout", "late", status=409)

    monkeypatch.setattr(cli.__dict__.get("knowledge_reads") or __import__(
        "project_board.client.knowledge_reads", fromlist=["x"]), "wait_for_answer", never)
    entry = tmp_path / "entry.md"
    entry.write_text("t")
    args = SimpleNamespace(action="journal-write", terms=[], node=NODE, limit=20, wait_seconds=None, title="T",
                           file=str(entry), summary="", feature="t", root="", path="", version="", edits="")
    with pytest.raises(DomainError) as unconfirmed:
        cli._knowledge_read(args, SimpleNamespace(field_root=tmp_path), SimpleNamespace(),
                            SimpleNamespace(worker_name="w"), PROJECT)
    assert unconfirmed.value.code == "knowledge_write_unconfirmed"
    assert "pb worker knowledge journal" in str(unconfirmed.value)



def test_on_a_root_at_data_journals_itself_the_entry_lands_in_its_nodes_whole_tree_path(tmp_path):
    """Quickstart declares projects/quickstart-works/data/journals: no home below it (claude-test's review)."""
    root = {"path": "projects/quickstart-works/data/journals", "layout": "dated", "repository": "applications"}
    value = {"mode": "new", "title": "Terminal", "text": "t", "feature": "agent-terminal",
             "node": "knowledge:ontology:product-tree/project-board/agents"}
    written = rjw.compose(root, tmp_path, value, project_ref=PROJECT, now=NOW)
    assert written.path == "projects/quickstart-works/data/journals/project-board/agents/agent-terminal-2026-12.md"
    assert str(rjw.node_folder(PurePosixPath("projects/quickstart-works/data/journals"),
                               "knowledge:ontology:product-tree/project-board/agents")) == "project-board/agents"



def test_a_new_entry_goes_to_the_journals_node_that_holds_its_node(tmp_path):
    relay = {"path": "projects/alpha/data/journals/relay", "layout": "dated", "repository": "apps"}
    voice = {"path": "projects/alpha/data/journals/voice", "layout": "dated", "repository": "apps"}
    value = {"mode": "new", "node": "knowledge:ontology:product-tree/voice/transcription", "feature": "x"}
    assert rjw.pick_root([relay, voice], value) == voice
    with pytest.raises(DomainError) as other:
        rjw.pick_root([relay, voice], {**value, "root": relay["path"]})
    assert other.value.code == "journal_write_node_outside_home" and other.value.details["covering_root"] == voice["path"]


# --- the coordinator's timing ask and the keeper's two notes (8 Dec 2026) --------------------------------------------

def test_a_write_checks_out_only_the_project_and_its_linked_builtins_and_commits_only_the_entry(repository, tmp_path):
    clone = repository.clone
    program = tmp_path / "knowledge"     # index-update finds the linked built-ins checked out, else it fails
    program.write_text("#!/bin/sh\ntest -f \"$5/../../src/pkg/data/skills/x/SKILL.md\" || exit 3\n")
    program.chmod(0o755)
    for relative, text in {"projects/alpha/data/project.yaml": "name: alpha\nbuiltins:\n  repository: apps\n"
                                                                "  path: src/pkg/data\n",
                           "projects/alpha/data/index/index.json": "{}\n",
                           "src/pkg/data/skills/x/SKILL.md": "# x\n", "elsewhere/big.txt": "y\n"}.items():
        (clone / relative).parent.mkdir(parents=True, exist_ok=True)
        (clone / relative).write_text(text)
    _git(clone, "add", ".")
    _git(clone, "commit", "--quiet", "-m", "project")
    root = {"path": "projects/alpha/data/journals/relay", "layout": "dated", "repository": "apps"}
    commit = _git(clone, "rev-parse", "main")
    assert asyncio.run(rjw._sparse_paths(clone, commit, root)) == ["/projects/alpha/", "/src/pkg/data/"]
    assert asyncio.run(rjw._sparse_paths(clone, commit, ROOT)) == ["/docs/journal/alpha/"]   # outside any project
    landed = asyncio.run(rjw.write_in_repository(
        clone=clone, repository="acme/apps", root=root, value=NEW, state_root=repository.state_root,
        project_id="alpha-abc", project_ref=PROJECT, request_id="cv_" + "d4" * 16, token=None, now=lambda: NOW,
        program=str(program), package_root="/pkg"))
    assert _git(clone, "show", "--name-only", "--format=", "main").splitlines() == [landed["path"]]
    assert _git(clone, "show", "main:elsewhere/big.txt") == "y"          # the rest of the tree is untouched
    # the clone's shared config is left as it was (claude-test's review: no extensions.worktreeConfig)
    assert "worktreeconfig" not in _git(clone, "config", "--list", "--local").lower()
    assert "sparsecheckout" not in _git(clone, "config", "--list", "--local").lower()


def test_the_write_logs_its_steps(repository, caplog):
    import logging

    with caplog.at_level(logging.INFO, logger=rjw.LOGGER.name):
        _write(repository, NEW)
    line = next(r.getMessage() for r in caplog.records if "outcome=pushed" in r.getMessage())
    steps = line.split("steps=", 1)[1]
    assert [part.split(":")[0] for part in steps.split(",")] == [
        "lock", "token", "fetch", "worktree", "compose", "index", "commit", "push"]


def test_an_edit_names_the_entrys_title_and_node_for_the_keeper(repository):
    first = _write(repository, NEW)
    edit = {"mode": "edit", "path": first["path"], "version": first["version"],
            "edits": [{"old": "What we measured.", "new": "What we measured, and why."}], "author": "agent-a@host"}
    second = _write(repository, edit)
    assert second["title"] == "Relay idle cost" and second["node"] == NODE and second["mode"] == "edit"


def test_the_keeper_gets_no_placement_request_for_its_own_write():
    from types import SimpleNamespace

    from project_board.client import cli

    field = SimpleNamespace(read_project_roles=lambda project_id: {
        "knowledge-keeper": {"holder": {"worker_name": "claude-code-keeper"}}})
    answer = {"structuredContent": {"path": "p.md", "mode": "new"}}
    assert cli._journal_handoff(SimpleNamespace(), PROJECT, "cv_x", answer, field=field,
                                identity=SimpleNamespace(worker_name="claude-code-keeper")) == "own_write"


def test_the_index_is_built_with_the_repositorys_own_package_at_that_commit(repository, tmp_path, caplog):
    """The keeper, 8 Dec 2026: a serving-machine write rebuilt the index with the machine's installed PM Center, so
    the built-ins digest went stale and the PM Center wheel gate stopped. The gate and the hook use the package in the
    repository at that commit (--package src/project-mgmt@1-0); so does the write now."""
    import logging

    clone = repository.clone
    for relative, text in {"projects/alpha/data/project.yaml": "name: alpha\nbuiltins:\n  repository: apps\n"
                                                                "  path: src/pkg/data\n",
                           "projects/alpha/data/index/index.json": "{}\n",
                           "src/pkg/data/skills/x/SKILL.md": "# x\n",
                           "src/pkg/knowledge/schema/article.schema.json": "{}\n",
                           "src/pkg/testdata/big/fixture.txt": "t\n"}.items():
        (clone / relative).parent.mkdir(parents=True, exist_ok=True)
        (clone / relative).write_text(text)
    _git(clone, "add", ".")
    _git(clone, "commit", "--quiet", "-m", "project with its package")
    root = {"path": "projects/alpha/data/journals/relay", "layout": "dated", "repository": "apps"}
    commit = _git(clone, "rev-parse", "main")
    assert asyncio.run(rjw._sparse_paths(clone, commit, root)) == [
        "/projects/alpha/", "/src/pkg/", "!/src/pkg/testdata/"]
    seen = tmp_path / "package-seen"
    program = tmp_path / "knowledge"
    program.write_text("#!/bin/sh\n"
                       f"echo \"$3\" > {seen}\n"
                       "test -f \"$3/knowledge/schema/article.schema.json\" || exit 3\n"
                       "test ! -e \"$3/testdata\" || exit 4\n")
    program.chmod(0o755)
    with caplog.at_level(logging.INFO, logger=rjw.LOGGER.name):
        landed = asyncio.run(rjw.write_in_repository(
            clone=clone, repository="acme/apps", root=root, value=NEW, state_root=repository.state_root,
            project_id="alpha-abc", project_ref=PROJECT, request_id="cv_" + "e5" * 16, token=None, now=lambda: NOW,
            program=str(program), package_root="/installed/release/package"))
    assert landed["outcome"] == "pushed"
    assert seen.read_text().strip().endswith("/journal-writes/cv_" + "e5" * 16 + "/src/pkg")   # never the installed one
    assert "outcome=package code=- project=" in caplog.text and "package=src/pkg" in caplog.text
