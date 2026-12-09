"""The project's files, viewed and edited through the project's PM Center serving machine.

A view reads the file at the default branch's newest commit of the serving machine's own clone, with its version. An
edit is applied on the newest default branch only while the file is still at the version the editor opened; otherwise
nothing is written and the answer carries the newer file, so the person reapplies (nothing is merged or lost). The
commit names the person and goes out per the repository's policy; a protected branch falls back to a pull request.
"""

from __future__ import annotations

import asyncio
import subprocess
from datetime import datetime, timezone
from types import SimpleNamespace

import pytest

from project_board.client import relay_core_view, relay_journal_write as rjw, relay_project_files as files
from project_board.client.relay_resident import parse_input
from project_board.contract.errors import DomainError
from project_board.contract.resident_view import RESIDENT_VIEW_INPUT_EVENT

NOW = datetime(2026, 12, 9, 15, 0, 0, tzinfo=timezone.utc)
PROJECT = "work:project:alpha-abc"
PATH = "projects/alpha/instructions.md"
REQUEST = "cv_" + "c3" * 16


def _git(cwd, *args):
    return subprocess.run(["git", *args], cwd=cwd, check=True, capture_output=True, text=True).stdout.strip()


@pytest.fixture
def repository(tmp_path, monkeypatch):
    """A clone with the file on main, the fetch and push faked at the network edge."""

    clone = tmp_path / "clone"
    clone.mkdir()
    _git(clone, "init", "--quiet", "-b", "main")
    _git(clone, "config", "user.name", "resident")
    _git(clone, "config", "user.email", "resident@example.invalid")
    (clone / "projects" / "alpha").mkdir(parents=True)
    (clone / PATH).write_text("# Instructions\n\nRead first.\n")
    _git(clone, "add", ".")
    _git(clone, "commit", "--quiet", "-m", "base")
    _git(clone, "remote", "add", "origin", "https://github.com/acme/apps.git")
    state = SimpleNamespace(pushes=[], answers=[], clone=clone, state_root=tmp_path / "state")

    async def fetch_newest(*, clone, core_path, state_root, project_id, token, expected_repository):
        return _git(clone, "rev-parse", "main"), "main"

    async def push(args, *, cwd, token="", askpass=None):
        state.pushes.append(args[-1])
        code, err = state.answers.pop(0) if state.answers else (0, "")
        if code == 0 and args[-1] == "HEAD:refs/heads/main":
            _git(clone, "update-ref", "refs/heads/main", _git(cwd, "rev-parse", "HEAD"))
        return code, err

    monkeypatch.setattr(relay_core_view, "_fetch_newest", fetch_newest)
    monkeypatch.setattr(relay_core_view, "_FETCHED", {})
    monkeypatch.setattr(rjw, "_git_result", push)
    return state


def _read(repository):
    return asyncio.run(files.read_file(clone=repository.clone, repository="acme/apps", path=PATH,
                                       state_root=repository.state_root, project_id="alpha-abc", token=None))


def _write(repository, version, content, policy="direct", **kw):
    return asyncio.run(files.write_file(
        clone=repository.clone, repository="acme/apps", path=PATH, base_version=version, content=content,
        policy=policy, requested_by="Test Admin", state_root=repository.state_root, project_id="alpha-abc",
        project_ref=PROJECT, request_id=REQUEST, token=None, now=lambda: NOW, **kw))


def test_a_view_reads_the_newest_commit_with_the_files_version(repository):
    shown = _read(repository)
    assert shown["content"] == "# Instructions\n\nRead first.\n"
    assert shown["version"] == _git(repository.clone, "rev-parse", f"main:{PATH}")
    assert shown["commit"] == _git(repository.clone, "rev-parse", "main")


def test_an_edit_at_the_opened_version_is_committed_naming_the_person_and_pushed(repository):
    opened = _read(repository)
    saved = _write(repository, opened["version"], "# Instructions\n\nRead first, always.\n")
    assert saved["outcome"] == "committed" and repository.pushes == ["HEAD:refs/heads/main"]
    assert _git(repository.clone, "show", f"main:{PATH}") == "# Instructions\n\nRead first, always."
    assert saved["version"] == _git(repository.clone, "rev-parse", f"main:{PATH}")
    message = _git(repository.clone, "log", "-1", "--format=%B", "main")
    assert message.startswith("Project file instructions.md: edited on the board")
    assert "by Test Admin" in message and f"PM-Center-Request: {REQUEST}" in message
    assert _git(repository.clone, "worktree", "list").count("\n") == 0   # the worktree is removed
    assert not (repository.state_root / "file-edits" / REQUEST).exists()


def test_two_people_editing_the_second_is_shown_the_newer_file_and_nothing_is_merged(repository):
    opened = _read(repository)                   # both open the same version
    first = _write(repository, opened["version"], "# Instructions\n\nFirst person's change.\n")
    assert first["outcome"] == "committed"
    head = _git(repository.clone, "rev-parse", "main")
    second = _write(repository, opened["version"], "# Instructions\n\nSecond person's change.\n")
    assert second["outcome"] == "changed"
    assert second["content"] == "# Instructions\n\nFirst person's change.\n"
    assert second["version"] == first["version"]
    assert _git(repository.clone, "rev-parse", "main") == head and repository.pushes == ["HEAD:refs/heads/main"]
    again = _write(repository, second["version"], "# Instructions\n\nSecond person's change, reapplied.\n")
    assert again["outcome"] == "committed"       # reapplied on the newer version


def test_saving_the_same_text_changes_nothing(repository):
    opened = _read(repository)
    assert _write(repository, opened["version"], opened["content"])["outcome"] == "unchanged"
    assert repository.pushes == []


def test_a_push_behind_a_newer_commit_is_retried_once(repository):
    repository.answers = [(1, " ! [rejected] HEAD -> main (fetch first)"), (0, "")]
    opened = _read(repository)
    assert _write(repository, opened["version"], "changed\n")["outcome"] == "committed"
    assert repository.pushes == ["HEAD:refs/heads/main"] * 2


def test_a_protected_branch_or_the_pull_request_policy_goes_to_a_pull_request(repository):
    opened_prs = []

    def open_pr(repo, key, *, head, base, title, body):
        opened_prs.append((repo, head, base, title))
        return "https://github.com/acme/apps/pull/9"

    async def token():
        return "k"

    repository.answers = [(1, "remote: error: GH006: Protected branch update failed for refs/heads/main.")]
    opened = _read(repository)
    landed = asyncio.run(files.write_file(
        clone=repository.clone, repository="acme/apps", path=PATH, base_version=opened["version"], content="new\n",
        policy="direct", requested_by="Test Admin", state_root=repository.state_root, project_id="alpha-abc",
        project_ref=PROJECT, request_id=REQUEST, token=token, now=lambda: NOW, open_pull_request=open_pr))
    assert landed["outcome"] == "pr_opened" and landed["pr_url"].endswith("/pull/9")
    assert landed["branch"].startswith("file-edit/20261209-")
    assert opened_prs == [("acme/apps", landed["branch"], "main", "Project file instructions.md: edited on the board")]
    by_policy = _write(repository, opened["version"], "new\n", policy="pull_request")
    assert by_policy["outcome"] == "pr_opened" and repository.pushes[-1].startswith("HEAD:refs/heads/file-edit/")


def test_any_other_push_failure_is_refused_by_code(repository):
    repository.answers = [(128, "fatal: unable to access")]
    with pytest.raises(DomainError) as refused:
        _write(repository, _read(repository)["version"], "x\n")
    assert refused.value.code == "project_file_push_failed"


@pytest.mark.parametrize("path", ["", "/etc/passwd", "../x.md", "a/../../x.md", ".git/config"])
def test_a_path_that_leaves_the_repository_is_refused(path):
    with pytest.raises(DomainError) as refused:
        files.clean_path(path)
    assert refused.value.code == "project_file_path_invalid"


def test_a_missing_file_and_an_oversized_edit_are_refused_by_code(repository):
    with pytest.raises(DomainError) as missing:
        asyncio.run(files.read_file(clone=repository.clone, repository="acme/apps", path="nope.md",
                                    state_root=repository.state_root, project_id="alpha-abc", token=None))
    assert missing.value.code == "project_file_missing"
    with pytest.raises(DomainError) as large:
        _write(repository, _read(repository)["version"], "x" * (files.FILE_WRITE_MAX_BYTES + 1))
    assert large.value.code == "project_file_too_large"


def test_the_machine_takes_an_edit_up_to_its_own_cap_and_a_view_at_16_kb():
    def event(tool, size):
        return {"kind": RESIDENT_VIEW_INPUT_EVENT, "refs": {"request_id": REQUEST, "project_ref": PROJECT},
                "payload": {"tool": tool, "input": {"content": "x" * size}}}

    assert parse_input(event(files.FILE_WRITE_TOOL, 61_000)).tool == files.FILE_WRITE_TOOL
    with pytest.raises(Exception) as large:
        parse_input(event(files.FILE_READ_TOOL, 20_000))
    assert getattr(large.value, "code", "") == "core_view_input_too_large"


# ── W1318 (the operator, 9 Dec 2026: "use instead the catalog"; "and its updated in the serving machine"): the list is
# one authored project-files.yaml in the data place; the dialog writes it whole, against the commit it read. ──

CORE = "projects/alpha"
DATA = f"{CORE}/data"
CATALOG = f"{DATA}/project-files.yaml"
LISTED = """# The project's own files.
files:
- slot: additional
  path: procedures/project/hosts/hosts.yaml
  description: The project's machines
  read_when: If you act on a machine.
- slot: facts
  path: procedures/project/project-facts.md
  description: Facts in force now
- slot: direction
  path: procedures/project/project-direction.md
- slot: additional
  path: procedures/project/gone.md
  read_when: If it existed.
"""


def _catalog(repository, text=LISTED):
    clone = repository.clone
    for name in ("hosts/hosts.yaml", "project-facts.md", "project-direction.md"):
        target = clone / DATA / "procedures" / "project" / name
        target.parent.mkdir(parents=True, exist_ok=True)
        target.write_text("x: 1\n" if name.endswith(".yaml") else "# Page\n")
    (clone / CATALOG).write_text(text)
    _git(clone, "add", ".")
    _git(clone, "commit", "--quiet", "-m", "catalog")
    return _git(clone, "rev-parse", "main")


def _list(repository):
    return asyncio.run(files.list_files(clone=repository.clone, repository="acme/apps", core_path=CORE,
                                        state_root=repository.state_root, project_id="alpha-abc", token=None))


def _save(repository, entries, base):
    return asyncio.run(files.write_catalog(
        clone=repository.clone, repository="acme/apps", core_path=CORE, files=entries, base_commit=base,
        policy="direct", requested_by="Test Admin", state_root=repository.state_root, project_id="alpha-abc",
        project_ref=PROJECT, request_id=REQUEST, token=None))


def test_the_list_is_the_catalog_core_slots_first_then_additional_in_its_order_a_missing_file_kept_with_its_code(
        repository):
    commit = _catalog(repository)
    listed = _list(repository)
    assert listed["commit"] == commit and listed["state"] == "present" and listed["catalog"] == CATALOG
    assert [(row["slot"], row["repo_path"], row["state"]) for row in listed["files"]] == [
        ("direction", f"{DATA}/procedures/project/project-direction.md", "present"),
        ("facts", f"{DATA}/procedures/project/project-facts.md", "present"),
        ("additional", f"{DATA}/procedures/project/hosts/hosts.yaml", "present"),   # a data file, by name
        ("additional", f"{DATA}/procedures/project/gone.md", "missing"),
    ]
    assert listed["files"][3]["code"] == "project_file_missing"
    assert listed["files"][2]["read_when"] == "If you act on a machine."


def test_a_data_place_with_no_catalog_lists_nothing_and_says_so(repository):
    listed = _list(repository)
    assert listed["files"] == [] and listed["state"] == "absent" and listed["version"] == ""


@pytest.mark.parametrize("entries, code", [
    ([{"slot": "readme", "path": "a.md"}], "project_file_unknown"),
    ([{"slot": "additional", "path": "a.md"}], "project_file_read_when_missing"),
    ([{"slot": "facts", "path": "a.md", "description": "two\nlines"}], "project_files_line_multiline"),
    ([{"slot": "facts", "path": "a.md", "description": "two\u2028lines"}], "project_files_line_multiline"),
    ([{"slot": "facts", "path": "a.md", "description": "two\u2029lines"}], "project_files_line_multiline"),
    ([{"slot": "facts", "path": "a.md", "description": "two\x85lines"}], "project_files_line_multiline"),
    ([{"slot": "facts", "path": "a.md", "description": "x" * 201}], "project_files_line_too_long"),
    ([{"slot": "facts", "path": "a.md"}, {"slot": "facts", "path": "b.md"}], "project_files_slot_twice"),
    ([{"slot": "facts", "path": "a.md"}, {"slot": "additional", "path": "a.md", "read_when": "r"}],
     "project_files_path_twice"),
    ([{"slot": "facts", "path": "../outside.md"}], "project_file_path_invalid"),
    ({"slot": "facts"}, "project_files_invalid"),
])
def test_a_list_that_breaks_the_rules_is_refused_by_code(entries, code):
    with pytest.raises(DomainError) as refused:
        files.clean_catalog(entries)
    assert refused.value.code == code


def test_a_catalog_that_is_not_one_is_refused_never_read_as_empty():
    for text in ("files: [unclosed", "- just a list\n"):
        with pytest.raises(DomainError) as refused:
            files.parse_catalog(text)
        assert refused.value.code == "project_files_invalid"


def test_what_the_dialog_writes_reads_back_the_same():
    entries = files.clean_catalog([{"slot": "additional", "path": "x/y.yaml", "read_when": "When \"quoted\": yes"},
                                   {"slot": "instructions", "path": "i.md", "description": "Ünïcode line"}])
    assert files.parse_catalog(files.render_catalog(entries)) == entries
    assert files.render_catalog(entries).startswith("# The project's own files")


def test_the_dialogs_edit_is_one_commit_of_the_catalog_naming_the_person(repository):
    base = _catalog(repository)
    entries = [{"slot": "facts", "path": "procedures/project/project-facts.md", "description": "Facts"},
               {"slot": "additional", "path": "procedures/project/hosts/hosts.yaml", "read_when": "Machines."}]
    done = _save(repository, entries, base)
    assert done["outcome"] == "committed" and repository.pushes == ["HEAD:refs/heads/main"]
    assert [row["slot"] for row in _list(repository)["files"]] == ["facts", "additional"]
    assert _git(repository.clone, "show", "--name-only", "--format=", "main") == CATALOG
    message = _git(repository.clone, "log", "-1", "--format=%B", "main")
    assert message.startswith("Project file project-files.yaml: list edited on the board") and "by Test Admin" in message
    again = _save(repository, entries, _git(repository.clone, "rev-parse", "main"))
    assert again["outcome"] == "unchanged" and repository.pushes == ["HEAD:refs/heads/main"]


def test_an_edit_read_before_the_list_changed_is_answered_with_the_current_list_never_written(repository):
    base = _catalog(repository)
    _catalog(repository, LISTED.replace("Facts in force now", "Changed by someone else"))
    answer = _save(repository, [{"slot": "facts", "path": "procedures/project/project-facts.md"}], base)
    assert answer["outcome"] == "changed" and answer["code"] == "project_files_changed"
    assert answer["files"][1]["description"] == "Changed by someone else" and repository.pushes == []


def test_the_first_catalog_is_written_from_no_file_and_an_unknown_base_counts_as_changed(repository):
    base = _git(repository.clone, "rev-parse", "main")
    done = _save(repository, [{"slot": "direction", "path": "d.md"}], base)
    assert done["outcome"] == "committed" and done["files"] == [
        {"slot": "direction", "path": "d.md", "description": "", "read_when": ""}]
    unknown = _save(repository, [{"slot": "direction", "path": "d.md"}], "f" * 40)
    assert unknown["outcome"] == "changed"


# ── W1318, claude-dev@spark1's finding on kdcube/applications #2261: a file the board admits only by its place in the
# data folder ("listed": "catalog") opens or saves only when the catalog lists it; the wiki, skills, ontology,
# changelog and journals there stay the keeper's. ──

def _require(repository, path):
    return asyncio.run(files.require_listed(clone=repository.clone, repository="acme/apps", core_path=CORE, path=path,
                                            state_root=repository.state_root, project_id="alpha-abc", token=None))


def test_a_data_file_opens_by_its_place_only_when_the_catalog_lists_it(repository):
    _catalog(repository)
    (repository.clone / DATA / "wiki").mkdir(parents=True, exist_ok=True)
    (repository.clone / DATA / "wiki" / "page.md").write_text("# The keeper's\n")
    _git(repository.clone, "add", ".")
    _git(repository.clone, "commit", "--quiet", "-m", "wiki")
    assert _require(repository, f"{DATA}/procedures/project/project-facts.md") is None
    for path in (f"{DATA}/wiki/page.md", CATALOG, f"{CORE}/README.md"):
        with pytest.raises(DomainError) as refused:
            _require(repository, path)
        assert refused.value.code == "project_file_not_listed"


def test_with_no_catalog_no_data_file_opens_by_its_place(repository):
    with pytest.raises(DomainError) as refused:
        _require(repository, f"{DATA}/procedures/project/project-facts.md")
    assert refused.value.code == "project_file_not_listed"
