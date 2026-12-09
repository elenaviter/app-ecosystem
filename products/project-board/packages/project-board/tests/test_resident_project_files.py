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


# ── W1318 (the operator, 9 Dec 2026: "this must work 2-way"): the list from the files' marks, and the mark written ──

DATA = "projects/alpha/data"
MARKED = f"{DATA}/procedures/project-board/project/project-facts.md"
FACTS = ("---\nid: knowledge:procedure:project-board/project/project-facts\ntitle: Project facts\naudience:\n- public\n"
         "project_file: facts\nread_when: 'old\n  words'\nkeywords:\n- hosts\n---\n# Facts\n\nBody.\n")
CATALOG_HEAD = "# id | kind | node | date | title | summary | file\n"


def _catalogs(repository):
    clone = repository.clone
    for node, lines in {
        "project-board/project": [
            "knowledge:procedure:project-board/project/project-facts | project-file:facts | project-board/project | "
            "2026-12-09 | Project facts |  | procedures/project-board/project/project-facts.md",
            "knowledge:procedure:project-board/project/project-direction | project-file:direction | "
            "project-board/project | 2026-12-09 | Project direction |  | procedures/project-board/project/project-direction.md"],
        "project-board/project/hosts": [
            "knowledge:procedure:project-board/project/hosts/hosts | project-file:additional | project-board/project/hosts"
            " | 2026-12-09 | Machines | If you act on a machine. | procedures/project-board/project/hosts/hosts.yaml",
            "not a line"],
    }.items():
        folder = clone / DATA / "index" / node
        folder.mkdir(parents=True, exist_ok=True)
        (folder / "catalog-project-files.txt").write_text(CATALOG_HEAD + "\n".join(lines) + "\n")
        (folder / "catalog-procedures.txt").write_text(CATALOG_HEAD)
    target = clone / MARKED
    target.parent.mkdir(parents=True, exist_ok=True)
    target.write_text(FACTS)
    _git(clone, "add", ".")
    _git(clone, "commit", "--quiet", "-m", "catalogs")


def test_the_list_is_the_project_files_catalogs_core_slots_first_then_additional(repository):
    _catalogs(repository)
    listed = asyncio.run(files.list_files(clone=repository.clone, repository="acme/apps", core_path=DATA,
                                          state_root=repository.state_root, project_id="alpha-abc", token=None))
    assert listed["commit"] == _git(repository.clone, "rev-parse", "main")
    assert [(row["slot"], row["path"]) for row in listed["files"]] == [
        ("direction", f"{DATA}/procedures/project-board/project/project-direction.md"),
        ("facts", MARKED),
        ("additional", f"{DATA}/procedures/project-board/project/hosts/hosts.yaml"),
    ]
    assert listed["files"][2]["read_when"] == "If you act on a machine." and listed["files"][2]["title"] == "Machines"


def test_an_index_with_no_marked_file_lists_nothing():
    assert files.parse_catalog(CATALOG_HEAD, DATA) == []
    assert files.parse_catalog("a | project-file:unknown | n | d | t | s | f.md\n", DATA) == []


def test_a_mark_changes_only_the_two_fields_and_keeps_every_other_line():
    changed = files.with_mark(FACTS, "additional", "If you act on a machine, it's here.")
    assert changed == ("---\nid: knowledge:procedure:project-board/project/project-facts\ntitle: Project facts\n"
                       "audience:\n- public\nkeywords:\n- hosts\nproject_file: additional\n"
                       "read_when: 'If you act on a machine, it''s here.'\n---\n# Facts\n\nBody.\n")
    removed = files.with_mark(FACTS, "", "")
    assert "project_file" not in removed and "read_when" not in removed and "- hosts\n---\n# Facts" in removed
    assert files.with_mark(removed, "facts", "") == removed.replace("- hosts\n---", "- hosts\nproject_file: facts\n---")


def test_only_a_knowledge_page_with_an_id_can_be_marked_and_a_mark_follows_the_index_rules():
    for content in ("# No front matter\n", "---\ntitle: No id\n---\nBody\n"):
        with pytest.raises(DomainError) as refused:
            files.with_mark(content, "facts", "")
        assert refused.value.code == "project_file_not_indexed"
    for slot, read_when, code in (("readme", "", "project_file_unknown"), ("additional", "", "project_file_read_when_missing"),
                                  ("additional", "two\nlines", "project_file_read_when_multiline")):
        with pytest.raises(DomainError) as refused:
            files.clean_mark(slot, read_when)
        assert refused.value.code == code


def test_a_mark_from_the_dialog_is_one_commit_naming_the_person_and_what_changed(repository):
    _catalogs(repository)
    done = asyncio.run(files.mark_file(
        clone=repository.clone, repository="acme/apps", path=MARKED, slot="additional", read_when="When facts matter.",
        policy="direct", requested_by="Test Admin", state_root=repository.state_root, project_id="alpha-abc",
        project_ref=PROJECT, request_id=REQUEST, token=None))
    assert done["outcome"] == "committed" and done["slot"] == "additional" and repository.pushes == ["HEAD:refs/heads/main"]
    shown = _git(repository.clone, "show", f"main:{MARKED}")
    assert "project_file: additional\nread_when: 'When facts matter.'\n---\n# Facts" in shown and "old" not in shown
    message = _git(repository.clone, "log", "-1", "--format=%B", "main")
    assert message.startswith("Project file project-facts.md: marked as an additional project file on the board")
    assert "by Test Admin" in message
    again = asyncio.run(files.mark_file(
        clone=repository.clone, repository="acme/apps", path=MARKED, slot="additional", read_when="When facts matter.",
        policy="direct", requested_by="Test Admin", state_root=repository.state_root, project_id="alpha-abc",
        project_ref=PROJECT, request_id=REQUEST, token=None))
    assert again["outcome"] == "unchanged" and repository.pushes == ["HEAD:refs/heads/main"]
