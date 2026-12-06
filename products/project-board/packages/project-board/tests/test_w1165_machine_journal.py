"""W1165 4c: a project's journal kept in a folder on one of its machines.

The card's journal home can be ``host:<machine id>:<path>``. On the machine whose own host id it names, inside that
machine's approved roots, pb uses the folder in place: no clone, no fetch. Elsewhere it is refused as on another
machine. A plain folder has no upstream, so its entries are admitted as written and say so; nothing in the folder is
read through a link.
"""

from __future__ import annotations

import os
import subprocess
from pathlib import Path

import pytest

from project_board.client.journals import ADMITTED_WRITTEN, JournalWorkspace, MachineHere, RepositoryMap
from project_board.contract.errors import DomainError
from project_board.contract.portable_refs import (
    MachinePlaceRef,
    normalize_journal_home_ref,
    parse_journal_home_ref,
    parse_machine_place_ref,
)

PROJECT = "work:project:steuer-one"
HOST = "dev-main"


def entry(name: str, *, running: bool = False) -> str:
    kind = "kind: feature.running\n" if running else ""
    return (
        "---\n"
        f"entry_ref: work:journal:20261206T040000Z:journal_0123456789abcdef:{name}\n"
        f"project_ref: {PROJECT}\n"
        f"title: {name}\n"
        f"{kind}"
        "---\n\nWhat was tried, and the result.\n"
    )


def workspace(tmp_path: Path, home: Path, *, host: str = HOST, roots: tuple[str, ...] | None = None) -> JournalWorkspace:
    allowed = roots if roots is not None else (str(tmp_path / "approved"),)
    repositories = RepositoryMap(roots={}, machine=MachineHere(host_id=host, allowed_roots=allowed, label="the Mac"))
    journals = JournalWorkspace(tmp_path / "journals", repositories)
    journals.reconcile({"project_ref": PROJECT, "journal_home_ref": f"host:{HOST}:{home}", "revision": 1},
                       create_home=True)
    return journals


def test_the_journal_home_takes_the_machine_form():
    place = parse_journal_home_ref("host:dev-main:/Users/me/steuer/journals")
    assert isinstance(place, MachinePlaceRef) and place.host == "dev-main" and place.repository == ""
    assert normalize_journal_home_ref("host:dev-main:~/steuer/journals/") == "host:dev-main:~/steuer/journals"
    assert str(parse_journal_home_ref("repo:journals/projects/one")) == "repo:journals/projects/one"
    for bad in ("host:dev-main:relative/path", "host:Dev_Main:/x", "host:dev-main:/x/../y", "host:dev-main:/",
                "host::/x", "host:dev-main", "host:dev-main:/a//b"):
        with pytest.raises(DomainError) as refused:
            parse_machine_place_ref(bad)
        assert refused.value.code == "work_machine_place_ref_invalid"


def test_on_its_machine_the_folder_is_used_in_place_and_entries_say_they_are_unpublished(tmp_path):
    home = tmp_path / "approved" / "steuer" / "journals"
    journals = workspace(tmp_path, home)
    entries = home / "journal"
    (entries / "decision.md").write_text(entry("decision"), encoding="utf-8")
    (entries / "progress.md").write_text(entry("progress", running=True), encoding="utf-8")

    indexed = journals.index_entry(project_ref=PROJECT, repository_journal_ref=f"host:{HOST}:{home}/journal/decision.md")
    assert indexed["admitted"] == ADMITTED_WRITTEN
    assert indexed["repository_journal_ref"] == f"host:{HOST}:{home}/journal/decision.md"
    # a running entry is admitted as written too: there is no git history to check it against
    running = journals.prepare_entry(project_ref=PROJECT, repository_journal_ref=f"host:{HOST}:{home}/journal/progress.md")
    assert running["admitted"] == ADMITTED_WRITTEN
    found = journals.search("tried", project_ref=PROJECT)
    assert {row["admitted"] for row in found} == {ADMITTED_WRITTEN} and len(found) == 2

    context = journals.context(PROJECT)
    assert context["journal_home_commit"] == "" and "journal_clone" not in context
    assert context["journal_authoring"]["directory_ref"] == f"host:{HOST}:{home}/journal"
    assert journals.clone_stamp(PROJECT) == {"journal_home_commit": ""}


def test_a_git_working_tree_on_the_machine_keeps_todays_checks(tmp_path):
    home = tmp_path / "approved" / "steuer" / "journals"
    home.mkdir(parents=True)
    subprocess.run(["git", "init", "-q", str(home)], check=True)
    journals = workspace(tmp_path, home)
    (home / "journal" / "decision.md").write_text(entry("decision"), encoding="utf-8")
    indexed = journals.prepare_entry(project_ref=PROJECT, repository_journal_ref=f"host:{HOST}:{home}/journal/decision.md")
    assert "admitted" not in indexed


def test_elsewhere_or_outside_the_approved_folders_it_is_refused(tmp_path):
    home = tmp_path / "approved" / "steuer" / "journals"
    with pytest.raises(DomainError) as elsewhere:
        workspace(tmp_path, home, host="spark1")
    assert elsewhere.value.code == "location_on_another_machine"
    assert "dev-main" in str(elsewhere.value) and elsewhere.value.details == {"machine": HOST}
    with pytest.raises(DomainError) as outside:
        workspace(tmp_path, tmp_path / "elsewhere" / "journals")
    assert outside.value.code == "location_outside_allowed_roots"
    repositories = RepositoryMap(roots={})                               # no machine description at all
    with pytest.raises(DomainError) as unknown:
        repositories.resolve(f"host:{HOST}:{home}")
    assert unknown.value.code == "location_on_another_machine"


def test_nothing_in_the_folder_is_read_through_a_link(tmp_path):
    home = tmp_path / "approved" / "steuer" / "journals"
    journals = workspace(tmp_path, home)
    secret = tmp_path / "outside.md"
    secret.write_text(entry("outside"), encoding="utf-8")
    os.symlink(secret, home / "journal" / "linked.md")
    (home / "journal" / "decision.md").write_text(entry("decision"), encoding="utf-8")

    # an explicit entry through a link is refused, wherever the link points
    with pytest.raises(DomainError) as refused:
        journals.prepare_entry(project_ref=PROJECT, repository_journal_ref=f"host:{HOST}:{home}/journal/linked.md")
    assert refused.value.code == "journal_entry_link_refused"
    # the index skips the link (an exclusion), never reads what it points to, and keeps the folder's own entries
    journals.rebuild_index()
    found = journals.search("tried", project_ref=PROJECT)
    assert [row["title"] for row in found] == ["decision"]


def test_an_entry_stays_inside_the_journal_folder(tmp_path):
    # pb writes no entry file itself: an agent writes it, and pb's write step is preparing and indexing it. That step
    # takes only a regular file inside the bound journal directory, named without traversal and never through a link,
    # even one that points inside the folder.
    home = tmp_path / "approved" / "steuer" / "journals"
    journals = workspace(tmp_path, home)
    (home / "journal" / "decision.md").write_text(entry("decision"), encoding="utf-8")
    os.symlink(home / "journal" / "decision.md", home / "journal" / "alias.md")
    (home / "notes.md").write_text(entry("notes"), encoding="utf-8")
    cases = {
        f"host:{HOST}:{home}/journal/alias.md": "journal_entry_link_refused",
        f"host:{HOST}:{home}/journal/../notes.md": "work_machine_place_ref_invalid",
        f"host:{HOST}:{home}/notes.md": "journal_entry_outside_directory",
    }
    for reference, code in cases.items():
        with pytest.raises(DomainError) as refused:
            journals.prepare_entry(project_ref=PROJECT, repository_journal_ref=reference)
        assert refused.value.code == code, reference
