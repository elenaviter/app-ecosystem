"""W1165 4c, point 6: pb warns, in one sentence, when PM Center doesn't show the journal agents write to.

The card's journal home and the journals PM Center's settings declare stay separate settings. ``pb worker context``
says so when the folder agents write their entries to is none of PM Center's journal folders, nor inside one, and
says nothing when PM Center isn't set up in this checkout or the journal home is unknown.
"""

from __future__ import annotations

import logging

import yaml

from project_board.client import render
from project_board.client.journal_settings import NOT_SHOWN_CODE, journals_check

KNOWLEDGE = {"location": "git:applications/projects/demo"}


def _workspace(tmp_path, journals):
    data = tmp_path / "applications" / "projects" / "demo" / "data"
    data.mkdir(parents=True)
    (data / "project.yaml").write_text(yaml.safe_dump({"journals": journals}), encoding="utf-8")
    return str(tmp_path)


def test_a_repository_home_inside_a_declared_journal_says_nothing(tmp_path):
    workspace = _workspace(tmp_path, [{"repository": "applications", "path": "docs/journal/demo/journal",
                                       "layout": "dated"}])
    # the classic home keeps its entries under <home>/journal, which is the declared folder
    assert journals_check(workspace, knowledge=KNOWLEDGE, journal_home_ref="repo:applications/docs/journal/demo") == {}
    # a declared folder above the entries also shows them
    workspace = _workspace(tmp_path / "above", [{"repository": "applications", "path": "docs/journal"}])
    assert journals_check(workspace, knowledge=KNOWLEDGE, journal_home_ref="repo:applications/docs/journal/demo") == {}


def test_a_root_without_repository_is_the_packages_own_repository(tmp_path):
    workspace = _workspace(tmp_path, [{"path": "projects/demo/data/journals"}])
    home = "repo:applications/projects/demo/data/journals/board"
    assert journals_check(workspace, knowledge=KNOWLEDGE, journal_home_ref=home) == {}
    assert journals_check(workspace, knowledge=KNOWLEDGE, journal_home_ref=home.replace("applications", "other"))


def test_a_machine_home_matches_only_the_same_machine_and_folder(tmp_path):
    workspace = _workspace(tmp_path, [{"host": "dev-main", "path": "~/steuer/journals/journal"}])
    assert journals_check(workspace, knowledge=KNOWLEDGE, journal_home_ref="host:dev-main:~/steuer/journals") == {}
    warned = journals_check(workspace, knowledge=KNOWLEDGE, journal_home_ref="host:spark1:~/steuer/journals")
    assert warned["journal_home_warning"]["pm_center_journals"] == ["host:dev-main:~/steuer/journals/journal"]
    # a repository path that happens to match the machine folder is not the machine folder
    assert journals_check(workspace, knowledge=KNOWLEDGE, journal_home_ref="repo:steuer/journals")


def test_a_journal_home_pm_center_does_not_show_is_one_sentence_logged_and_rendered(tmp_path, caplog):
    workspace = _workspace(tmp_path, [{"repository": "applications", "path": "docs/journal/other"}])
    with caplog.at_level(logging.INFO, logger="problem_board.client.journal_settings"):
        warned = journals_check(workspace, knowledge=KNOWLEDGE, journal_home_ref="repo:applications/docs/journal/demo",
                                project_ref="work:project:demo")
    warning = warned["journal_home_warning"]
    assert warning["code"] == NOT_SHOWN_CODE
    # one sentence, and it names who sets PM Center's settings
    assert ". " not in warning["message"] and warning["message"].endswith(".")
    assert "people set" in warning["message"]
    assert warning["pm_center_journals"] == ["repo:applications/docs/journal/other"]
    logged = [entry.getMessage() for entry in caplog.records]
    assert len(logged) == 1 and NOT_SHOWN_CODE in logged[0] and "project=work:project:demo" in logged[0]
    assert "docs/journal" not in logged[0]
    lines = render._render_worker_context({"project_ref": "work:project:demo", **warned})
    assert any(line.startswith("journal_home_warning = PM Center doesn't show") and NOT_SHOWN_CODE in line
               for line in lines)


def test_no_declared_journals_warns_and_says_so(tmp_path):
    workspace = _workspace(tmp_path, [])
    warned = journals_check(workspace, knowledge=KNOWLEDGE, journal_home_ref="repo:applications/docs/journal/demo")
    assert warned["journal_home_warning"]["pm_center_journals"] == []


def test_nothing_is_said_without_settings_or_a_journal_home(tmp_path):
    workspace = _workspace(tmp_path, [{"repository": "applications", "path": "docs/journal/other"}])
    # no journal home, or one that does not parse: journal_state reports it, not this check
    assert journals_check(workspace, knowledge=KNOWLEDGE, journal_home_ref="") == {}
    assert journals_check(workspace, knowledge=KNOWLEDGE, journal_home_ref="repo:../x") == {}
    # PM Center not set up, kept on a machine, or its package not in this checkout
    assert journals_check(workspace, knowledge={}, journal_home_ref="repo:applications/docs/journal/demo") == {}
    assert journals_check(workspace, knowledge={"location": "host:dev-main:~/pmc"},
                          journal_home_ref="repo:applications/docs/journal/demo") == {}
    assert journals_check(str(tmp_path / "empty"), knowledge=KNOWLEDGE,
                          journal_home_ref="repo:applications/docs/journal/demo") == {}
