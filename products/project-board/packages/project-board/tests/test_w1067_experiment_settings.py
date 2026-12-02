"""W1067 PR (a): the knowledge package's experiment settings checked against the board.

Design note and amendment 1 on W1067 (GO by claude-ops@spark1): the results repository is the card's
experiment-results repository with the same path; experiment hosts are in the project's hosts index and their ops
agents attend the project; no hosts index is refused by name; a package without hosts needs none.
"""

from __future__ import annotations

from pathlib import Path

import yaml

from project_board.client.experiment_settings import experiments_check
from project_board.client.store import SharedFieldStore

LOCATION = "git:apps/projects/demo"
INDEX = "version: 1\nhosts:\n  - host_id: build-1\n    agents: [alias]\n"
CARD = [{"alias": "apps", "url": "https://example.test/apps.git", "role": "work"},
        {"alias": "results", "url": "https://example.test/results.git", "role": "experiment-results",
         "path": "projects/demo"}]
TEAM = [{"worker_name": "claude-code-ops", "worker_alias": "ops@build-1"}]


def _workspace(tmp_path: Path, experiments: dict | None, *, index: bool = True) -> tuple[str, list[dict]]:
    data = tmp_path / "alias" / "apps" / "projects" / "demo"
    data.mkdir(parents=True)
    if experiments is not None:
        (data / "project.yaml").write_text(yaml.safe_dump({"experiments": experiments}), encoding="utf-8")
    files = []
    if index:
        (tmp_path / "alias" / "apps" / "hosts").mkdir()
        (tmp_path / "alias" / "apps" / "hosts" / "hosts.yaml").write_text(INDEX, encoding="utf-8")
        files = [{"alias": "apps", "path": "hosts/hosts.yaml"}]
    return str(tmp_path / "alias"), files


def _check(workspace, files, *, repositories=CARD, team=TEAM, location=LOCATION):
    return experiments_check(workspace, knowledge={"location": location}, files=files,
                             repositories=repositories, team=team)


GOOD = {"results": {"repository": "results", "path": "projects/demo", "push": "each-unit"},
        "hosts": [{"host": "build-1", "ops_agent": "claude-code-ops", "provides": ["kdcube"],
                   "capacity": {"instances": 1}}]}


def test_settings_that_match_the_card_and_the_hosts_index_are_ok(tmp_path):
    workspace, files = _workspace(tmp_path, GOOD)
    assert _check(workspace, files) == {"experiments_state": "ok", "experiments_refusals": []}


def test_the_results_repository_must_be_the_cards_with_the_same_path(tmp_path):
    workspace, files = _workspace(tmp_path, {**GOOD, "results": {"repository": "results", "path": "other"}})
    result = _check(workspace, files)
    assert result["experiments_state"] == "refused"
    [refusal] = result["experiments_refusals"]
    assert refusal["code"] == "work_relay_experiments_results_mismatch"
    assert refusal["card"] == {"repository": "results", "path": "projects/demo"}
    no_role = _check(workspace, files, repositories=CARD[:1])
    assert [r["code"] for r in no_role["experiments_refusals"]] == ["work_relay_experiments_results_role_missing"]


def test_hosts_need_the_index_a_listed_host_and_an_attending_ops_agent(tmp_path):
    workspace, files = _workspace(tmp_path, {"hosts": [{"host": "nowhere", "ops_agent": "claude-code-gone"}]})
    codes = [r["code"] for r in _check(workspace, files)["experiments_refusals"]]
    assert codes == ["work_relay_experiments_host_unknown", "work_relay_experiments_ops_agent_not_attending"]


def test_hosts_without_a_hosts_index_are_refused_by_name(tmp_path):
    workspace, files = _workspace(tmp_path, GOOD, index=False)
    codes = [r["code"] for r in _check(workspace, files)["experiments_refusals"]]
    assert codes[0] == "work_relay_experiments_hosts_index_missing"


def test_a_package_without_hosts_needs_no_index_and_one_without_experiments_is_quiet(tmp_path):
    workspace, files = _workspace(tmp_path, {"results": GOOD["results"]}, index=False)
    assert _check(workspace, files)["experiments_state"] == "ok"
    other = tmp_path / "second"
    other.mkdir()
    workspace2, files2 = _workspace(other, None)
    assert _check(workspace2, files2)["experiments_state"] == "no_settings"
    assert _check(workspace2, files2, location="")["experiments_state"] == "unset"
    assert _check(workspace2, files2, location="host:build-1:~/k")["experiments_state"] == "not_git"


def test_the_client_keeps_the_experiment_results_role_it_receives(tmp_path):
    """The client used to drop a repository whose role it did not know; the results role must survive the sync."""
    field = SharedFieldStore(tmp_path / "field")
    field.create_project(project_id="demo-project-0a1b2c3d", title="Demo", goal="Demo", owner="control-plane")
    assert field.sync_project_repositories("demo-project-0a1b2c3d", CARD, revision=2) is True
    kept = field.read_project_repositories("demo-project-0a1b2c3d")["repositories"]
    assert [(r["alias"], r["role"], r.get("path", "")) for r in kept] == [
        ("apps", "work", ""), ("results", "experiment-results", "projects/demo")]
