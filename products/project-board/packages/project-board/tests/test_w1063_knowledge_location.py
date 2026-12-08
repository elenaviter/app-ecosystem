"""W1063: the knowledge location on the card, as this agent sees it (W1062's design, addition 1)."""

from __future__ import annotations

import subprocess
from pathlib import Path

import pytest

from project_board.client import knowledge_location as kl
from project_board.contract.errors import DomainError

INDEX = """\
version: 1
hosts:
  - host_id: build-1
    name: build-1
    kind: worker
    os: Linux
    agents: [agent@build-1]
    page: build-1.md
  - host_id: main-mac
    name: main-mac
    kind: kdcube-runtime
    os: macOS
    agents: [me@main-mac, other@main-mac]
    page: main-mac.md
"""


def _workspace(tmp_path: Path, *, index: str | None = INDEX, clone: bool = True) -> str:
    repo = tmp_path / "ws" / "apps"
    repo.mkdir(parents=True)
    if clone:
        (repo / ".git").mkdir()
    if index is not None:
        (repo / "proj" / "hosts").mkdir(parents=True)
        (repo / "proj" / "hosts" / "hosts.yaml").write_text(index, encoding="utf-8")
    return str(tmp_path / "ws")


def _record(location: str = "", release: str = "0.2.0", *, index_listed: bool = True) -> dict:
    files = [{"alias": "apps", "path": "proj/project-facts.md", "purpose": "facts"}]
    if index_listed:
        files.append({"alias": "apps", "path": "proj/hosts/hosts.yaml"})
    return {"files": files, "knowledge": {"location": location, "release": release}}


@pytest.mark.parametrize(
    ("uri", "parts"),
    [
        ("git:apps/proj/knowledge", ("git", "apps", "", "proj/knowledge")),
        ("git:apps/proj/knowledge/", ("git", "apps", "", "proj/knowledge")),
        ("host:build-1:~/knowledge/proj", ("host", "", "build-1", "~/knowledge/proj")),
        ("host:build-1:/data/k", ("host", "", "build-1", "/data/k")),
    ],
)
def test_both_forms_parse(uri, parts):
    location = kl.parse_location(uri)
    assert (location.kind, location.alias, location.host_id, location.path) == parts


@pytest.mark.parametrize(
    "uri",
    [
        "git:apps", "git:apps/", "host:build-1:", "host:build-1/~/k",  # no path; the slash form
        "host:Build_1:~/k", "host:build-1:rel/path", "host:build-1:~/../etc", "git:apps/../x",
        "git:apps//abs", "s3:bucket/k", "", "host:build-1:/", "host:build-1:~/",
    ],
)
def test_every_other_form_is_refused_by_name(uri):
    with pytest.raises(DomainError) as caught:
        kl.parse_location(uri)
    assert caught.value.code == "knowledge_location_invalid"


def test_unset(tmp_path):
    fields = kl.knowledge_context(_workspace(tmp_path), _record(""), "me@main-mac")
    assert fields["knowledge_state"] == "unset"
    assert fields["knowledge_release"] == "0.2.0"


def test_git_present_missing_and_not_cloned(tmp_path):
    ws = _workspace(tmp_path)
    assert kl.knowledge_context(ws, _record("git:apps/proj/knowledge"), "me@main-mac")["knowledge_state"] == "missing"
    (Path(ws) / "apps" / "proj" / "knowledge").mkdir()
    fields = kl.knowledge_context(ws, _record("git:apps/proj/knowledge"), "me@main-mac")
    assert fields["knowledge_state"] == "present"
    assert fields["knowledge_local_path"] == str(Path(ws) / "apps" / "proj" / "knowledge")
    assert (fields["knowledge_kind"], fields["knowledge_alias"], fields["knowledge_path"]) == ("git", "apps", "proj/knowledge")
    assert kl.knowledge_context(ws, _record("git:other/k"), "me@main-mac")["knowledge_state"] == "not_cloned"


def test_host_on_this_host_present_and_missing(tmp_path):
    ws, home = _workspace(tmp_path), tmp_path / "home"
    record = _record("host:main-mac:~/knowledge/proj")
    fields = kl.knowledge_context(ws, record, "me@main-mac", home=str(home))
    assert fields["knowledge_state"] == "missing"
    (home / "knowledge" / "proj").mkdir(parents=True)
    fields = kl.knowledge_context(ws, record, "me@main-mac", home=str(home))
    assert fields["knowledge_state"] == "present"
    assert fields["knowledge_local_path"] == str(home / "knowledge" / "proj")
    assert fields["knowledge_host_id"] == "main-mac"


def test_host_elsewhere_is_served_there_and_never_given_a_local_path(tmp_path):
    fields = kl.knowledge_context(_workspace(tmp_path), _record("host:build-1:~/k"), "me@main-mac")
    assert fields["knowledge_state"] == "elsewhere"
    assert fields["knowledge_local_path"] == ""


def test_an_agent_in_no_hosts_list_is_unmatched_not_elsewhere(tmp_path):
    fields = kl.knowledge_context(_workspace(tmp_path), _record("host:build-1:~/k"), "new@somewhere")
    assert fields["knowledge_state"] == "host_unmatched"
    assert fields["knowledge_local_path"] == ""


def test_an_unknown_host_and_a_missing_index(tmp_path):
    ws = _workspace(tmp_path)
    assert kl.knowledge_context(ws, _record("host:gone:~/k"), "me@main-mac")["knowledge_state"] == "host_unknown"
    assert kl.knowledge_context(ws, _record("host:build-1:~/k", index_listed=False), "me@main-mac")["knowledge_state"] == "hosts_index_missing"
    bare = _workspace(tmp_path / "bare", index=None)
    assert kl.knowledge_context(bare, _record("host:build-1:~/k"), "me@main-mac")["knowledge_state"] == "hosts_index_missing"
    broken = _workspace(tmp_path / "broken", index="hosts: [: nope")
    assert kl.knowledge_context(broken, _record("host:build-1:~/k"), "me@main-mac")["knowledge_state"] == "hosts_index_missing"


def test_a_stored_value_that_does_not_parse_is_reported_not_raised(tmp_path):
    assert kl.knowledge_context(_workspace(tmp_path), _record("host:build-1/~/k"), "me@main-mac")["knowledge_state"] == "invalid"


def test_set_time_refuses_an_unknown_host_with_the_known_ones(tmp_path):
    ws = _workspace(tmp_path)
    kl.require_known_host(ws, _record(), "build-1")
    with pytest.raises(DomainError) as caught:
        kl.require_known_host(ws, _record(), "gone")
    assert caught.value.code == "knowledge_host_unknown"
    assert caught.value.details == {"known_hosts": ["build-1", "main-mac"]}
    with pytest.raises(DomainError) as caught:
        kl.require_known_host(ws, _record(index_listed=False), "build-1")
    assert caught.value.code == "knowledge_hosts_index_missing"


def test_every_state_is_named():
    assert set(kl.KNOWLEDGE_STATES) == {
        "present", "missing", "not_cloned", "elsewhere", "host_unmatched", "host_unknown",
        "hosts_index_missing", "invalid", "unset",
    }


def test_the_store_keeps_the_newest_section_by_revision(tmp_path):
    from project_board.client.store import SharedFieldStore

    field = SharedFieldStore(tmp_path / "field")
    project = "demo-project-0a1b2c3d"
    field.create_project(project_id=project, title="Demo", goal="Demo", owner="control-plane")
    assert field.read_project_knowledge(project)["known"] is False
    assert field.sync_project_knowledge(project, knowledge={"location": "git:apps/k", "release": "0.2.0"}, revision=2)
    assert not field.sync_project_knowledge(project, knowledge={"location": "git:apps/old", "release": "0.1.0"}, revision=1)
    assert not field.sync_project_knowledge(project, knowledge={"location": "git:apps/same", "release": "0.1.0"}, revision=2)
    assert field.read_project_knowledge(project) == {
        "known": True, "location": "git:apps/k", "release": "0.2.0", "keeper_host": "", "knowledge_revision": 2,
    }
    assert field.sync_project_knowledge(project, knowledge={"location": "host:build-1:~/k", "release": "0.3.0"}, revision=3)
    assert field.read_project_knowledge(project)["location"] == "host:build-1:~/k"


def test_worker_context_shows_the_section_once_the_board_has_sent_it(tmp_path, monkeypatch):
    import test_project_files as files_tests
    from test_project_files import FILES, PROJECT_REF, _cli, _setup

    # A board that predates the section: no knowledge fields, so unknown reads as unknown, not unset.
    old_identity, *_ = _setup(tmp_path / "old", monkeypatch, files=FILES)
    assert "knowledge_state" not in _cli(old_identity, "context", "--project-ref", PROJECT_REF)

    # W1062: the heartbeat's project row carries the section; the relay keeps it by revision.
    original = files_tests.FilesBoard.action

    async def with_knowledge(self, *, object_ref, action, payload=None):
        answer = await original(self, object_ref=object_ref, action=action, payload=payload)
        if action == "worker.heartbeat" and (payload or {}).get("project_ref"):
            answer["object"]["assignment_project"].update(
                {"knowledge": {"location": "git:applications/docs", "release": "0.2.0"}, "knowledge_revision": 1}
            )
        return answer

    monkeypatch.setattr(files_tests.FilesBoard, "action", with_knowledge)
    identity, field, config, workspace, adapter, board = _setup(tmp_path / "new", monkeypatch, files=FILES)
    context = _cli(identity, "context", "--project-ref", PROJECT_REF)
    assert context["knowledge_state"] == "present"
    assert context["knowledge_local_path"] == str(workspace / "applications" / "docs")
    assert (context["knowledge_kind"], context["knowledge_alias"], context["knowledge_path"]) == ("git", "applications", "docs")
    assert context["knowledge_release"] == "0.2.0" and context["knowledge_revision"] == 1
    assert context["knowledge_keeper_host"] == "" and context["knowledge_keeper_here"] is False

    # W1264: the built-ins copy this machine holds, beside the relay's config, is named too
    import hashlib

    from test_w1219_builtins_cache import FILES as BUILTIN_FILES, _archive, _push
    from project_board.client import builtins_cache

    assert context["builtins_state"] in ("missing", "unknown") and context["builtins_folder"] == ""
    from project_board.client import cli

    root = tmp_path / "relay" / "pm-center-builtins"  # beside the relay's config, wherever this test keeps it
    monkeypatch.setattr(cli, "_board_builtins_root", lambda _config: root)
    archive = _archive(BUILTIN_FILES)
    assert builtins_cache.accept(root, _push(archive)) == "accepted"
    context = _cli(identity, "context", "--project-ref", PROJECT_REF)
    digest = hashlib.sha256(archive).hexdigest()
    assert (context["builtins_state"], context["builtins_digest"]) == ("current", digest)
    assert context["builtins_folder"] == str(root / digest / "data")


def test_coordinate_refuses_an_unknown_host_before_calling_the_board(tmp_path, monkeypatch):
    import json as _json

    from project_board.client import cli
    from test_project_files import FILES, PROJECT_REF, _setup

    listed = [*FILES, {"purpose": "", "alias": "applications", "path": "docs/hosts/hosts.yaml", "description": ""}]
    identity, field, config, workspace, adapter, board = _setup(tmp_path, monkeypatch, files=listed)
    (workspace / "applications" / "docs" / "hosts").mkdir(parents=True, exist_ok=True)
    (workspace / "applications" / "docs" / "hosts" / "hosts.yaml").write_text(INDEX, encoding="utf-8")

    def preflight(location):
        payload = {"knowledge": {"location": location, "release": "0.2.0"}, "expected_revision": 0, "idempotency_key": "k"}
        args = cli.build_parser().parse_args([
            "coordinate", "project.knowledge.set", "--object-ref", PROJECT_REF, "--payload-json", _json.dumps(payload),
            "--runtime-kind", identity.runtime_kind, "--runtime-session-id", identity.runtime_session_id,
        ])
        cli._knowledge_set_preflight(args, PROJECT_REF, payload)  # noqa: SLF001

    preflight("host:build-1:~/k")  # listed: the board decides the rest
    preflight("git:applications/docs")  # git: the board checks the alias
    with pytest.raises(DomainError) as caught:
        preflight("host:gone:~/k")
    assert caught.value.code == "knowledge_host_unknown"
    assert caught.value.details == {"known_hosts": ["build-1", "main-mac"]}
    with pytest.raises(DomainError) as caught:
        preflight("host:build-1/~/k")
    assert caught.value.code == "knowledge_location_invalid"
    preflight("")  # clearing the location is the board's to decide


# W1064: the knowledge keeper's host, folded into W1062's section.

def test_the_keeper_host_and_whether_it_is_this_agents(tmp_path):
    ws = _workspace(tmp_path)
    record = {**_record("git:apps/proj/knowledge"), "knowledge": {"location": "git:apps/proj/knowledge", "release": "0.2.0", "keeper_host": "main-mac"}}
    here = kl.knowledge_context(ws, record, "me@main-mac")
    assert (here["knowledge_keeper_host"], here["knowledge_keeper_here"]) == ("main-mac", True)
    away = kl.knowledge_context(ws, record, "agent@build-1")
    assert (away["knowledge_keeper_host"], away["knowledge_keeper_here"]) == ("main-mac", False)
    unset = kl.knowledge_context(ws, _record("git:apps/proj/knowledge"), "me@main-mac")
    assert (unset["knowledge_keeper_host"], unset["knowledge_keeper_here"]) == ("", False)


def test_a_host_location_is_kept_by_a_keeper_on_that_host(tmp_path):
    ws = _workspace(tmp_path)
    record = {**_record(), "knowledge": {"location": "host:build-1:~/k", "release": "0.2.0", "keeper_host": ""}}
    on_it = kl.knowledge_context(ws, record, "agent@build-1", home=str(tmp_path / "home"))
    assert (on_it["knowledge_keeper_host"], on_it["knowledge_keeper_here"]) == ("build-1", True)
    off_it = kl.knowledge_context(ws, record, "me@main-mac")
    assert (off_it["knowledge_keeper_host"], off_it["knowledge_keeper_here"]) == ("build-1", False)


def test_the_store_keeps_the_keeper_host(tmp_path):
    from project_board.client.store import SharedFieldStore

    field = SharedFieldStore(tmp_path / "field")
    project = "demo-project-0a1b2c3d"
    field.create_project(project_id=project, title="Demo", goal="Demo", owner="control-plane")
    field.sync_project_knowledge(project, knowledge={"location": "git:apps/k", "release": "0.2.0", "keeper_host": "build-1"}, revision=1)
    assert field.read_project_knowledge(project)["keeper_host"] == "build-1"


def test_coordinate_refuses_an_unlisted_keeper_host_before_calling_the_board(tmp_path, monkeypatch):
    import json as _json

    from project_board.client import cli
    from test_project_files import FILES, PROJECT_REF, _setup

    listed = [*FILES, {"purpose": "", "alias": "applications", "path": "docs/hosts/hosts.yaml", "description": ""}]
    identity, field, config, workspace, adapter, board = _setup(tmp_path, monkeypatch, files=listed)
    (workspace / "applications" / "docs" / "hosts").mkdir(parents=True, exist_ok=True)
    (workspace / "applications" / "docs" / "hosts" / "hosts.yaml").write_text(INDEX, encoding="utf-8")

    def preflight(knowledge):
        payload = {"knowledge": knowledge, "expected_revision": 0}
        args = cli.build_parser().parse_args([
            "coordinate", "project.knowledge.set", "--object-ref", PROJECT_REF, "--payload-json", _json.dumps(payload),
            "--runtime-kind", identity.runtime_kind, "--runtime-session-id", identity.runtime_session_id,
        ])
        cli._knowledge_set_preflight(args, PROJECT_REF, payload)  # noqa: SLF001

    preflight({"location": "git:applications/docs", "release": "", "keeper_host": "build-1"})
    preflight({"location": "", "release": "", "keeper_host": ""})
    with pytest.raises(DomainError) as caught:
        preflight({"location": "git:applications/docs", "release": "", "keeper_host": "gone"})
    assert caught.value.code == "knowledge_host_unknown"


def test_knowledge_projects_lists_what_a_viewer_here_can_serve(tmp_path, monkeypatch):
    # W1065: one viewer serves the attended projects whose package is on this machine.
    import test_project_files as files_tests
    from test_project_files import FILES, PROJECT_REF, _cli, _setup

    old_identity, *_ = _setup(tmp_path / "old", monkeypatch, files=FILES)
    before = _cli(old_identity, "knowledge-projects")
    assert before["servable"] == [] and [row["knowledge_state"] for row in before["projects"]] == ["unknown"]

    original = files_tests.FilesBoard.action

    async def with_knowledge(self, *, object_ref, action, payload=None):
        answer = await original(self, object_ref=object_ref, action=action, payload=payload)
        if action == "worker.heartbeat" and (payload or {}).get("project_ref"):
            answer["object"]["assignment_project"].update(
                {"knowledge": {"location": "git:applications/docs", "release": "0.2.0"}, "knowledge_revision": 1}
            )
        return answer

    monkeypatch.setattr(files_tests.FilesBoard, "action", with_knowledge)
    identity, field, config, workspace, adapter, board = _setup(tmp_path / "new", monkeypatch, files=FILES)
    listed = _cli(identity, "knowledge-projects")
    assert listed["servable"] == [PROJECT_REF]
    [row] = listed["projects"]
    assert row["project_ref"] == PROJECT_REF and row["knowledge_state"] == "present"
    assert row["knowledge_local_path"] == str(workspace / "applications" / "docs")
    assert row["knowledge_release"] == "0.2.0"


def test_core_view_discovery_uses_the_upstream_and_card_results_route(tmp_path, caplog):
    from project_board.client.experiment_settings import core_view_sources

    clone = tmp_path / "applications"
    clone.mkdir()

    def git(*args):
        return subprocess.check_output(["git", "-C", str(clone), *args], text=True).strip()

    git("init", "--initial-branch=main")
    git("config", "user.name", "Fixture")
    git("config", "user.email", "fixture@example.test")
    git("remote", "add", "origin", str(tmp_path / "upstream"))
    settings = clone / "project" / "data" / "project.yaml"
    settings.parent.mkdir(parents=True)
    settings.write_text("experiments:\n  results: {repository: results, path: projects/demo, branch: records}\n")
    git("add", "project/data/project.yaml")
    git("commit", "-m", "Upstream settings")
    git("update-ref", "refs/remotes/origin/main", "HEAD")
    git("branch", "--set-upstream-to=origin/main")
    settings.write_text("experiments:\n  results: {repository: elsewhere, path: projects/demo, branch: draft}\n")

    row = kl.knowledge_context(str(tmp_path), _record("git:applications/project"), "worker")
    row["project_ref"] = "work:project:demo"
    card = {"role": "experiment-results", "alias": "results", "path": "projects/demo"}
    expected_checkout = {"path": str(clone), "branch": "main", "upstream": "refs/remotes/origin/main"}
    caplog.set_level("INFO", logger="project_board.client.experiment_settings")
    discovery = core_view_sources(str(tmp_path), row, [card], worker_name="worker")
    assert discovery["core_checkout"] == expected_checkout
    assert discovery["results_home"] == {"repository": "results", "path": "projects/demo", "branch": "records"}
    assert discovery["core_view_diagnostics"][-1]["code"] == "work_core_view_results_ready"
    mismatch = core_view_sources(str(tmp_path), row, [{**card, "path": "another/project"}], worker_name="worker")
    assert mismatch["core_checkout"] == expected_checkout
    assert "results_home" not in mismatch
    reason = mismatch["core_view_diagnostics"][-1]
    assert reason["code"] == "work_core_view_results_route_mismatch"
    assert f"code={reason['code']} step=core_view_discovery project_ref=work:project:demo worker=worker reason={reason['reason']}" in caplog.text
    git("checkout", "--detach")
    detached = core_view_sources(str(tmp_path), row, [card], worker_name="worker")
    assert "core_checkout" not in detached
    assert detached["core_view_diagnostics"][0]["code"] == "work_core_view_upstream_unavailable"


def test_knowledge_projects_reads_a_further_project_in_its_own_folder(tmp_path):
    # W1065 review F2: a further project's package is found in <alias>/<project>/, not the common folder.
    from types import SimpleNamespace

    from project_board.client import cli, host_config
    from relay_helpers import make_host

    first, further = "work:project:alpha", "work:project:beta"
    host, identity, _channel = make_host(tmp_path)
    host_config.set_worker_project_profile(host.path, identity=identity, project_ref=further, profile="p-beta")
    host = host_config.HostRelayConfig.load(host.path)
    common = Path(cli._agent_workspace_for(host, identity))
    folder = Path(host_config.project_workspace_folder(str(common), further))
    (folder / "applications" / "docs").mkdir(parents=True)
    (common / "applications" / "docs").mkdir(parents=True)  # the first project's clone, in the common folder
    for clone in (folder / "applications", common / "applications"):
        (clone / ".git").mkdir()
    section = {"known": True, "location": "git:applications/docs", "release": "0.2.0",
               "keeper_host": "", "knowledge_revision": 1}
    field = SimpleNamespace(
        read_worker=lambda _name: {"attended_project_refs": [further, first]},
        _project_path=lambda _id: SimpleNamespace(exists=lambda: True),
        read_project_knowledge=lambda _id: section,
        read_project=lambda project_id: {"title": project_id},
        read_project_files=lambda _id: {"files": []},
        read_project_repositories=lambda _id: {"repositories": []},
    )
    listed = cli._knowledge_projects(host, field, identity)
    rows = {row["project_ref"]: row for row in listed["projects"]}
    assert rows[further]["knowledge_state"] == "present"
    assert rows[further]["knowledge_local_path"] == str(folder / "applications" / "docs")
    assert rows[first]["knowledge_local_path"] == str(common / "applications" / "docs")
    assert listed["servable"] == [first, further]


# W1179: a project with no repository has no hosts index; this relay's own host id still says its folder is here.
def test_a_project_with_no_repository_finds_its_folder_on_this_machine(tmp_path):
    bare, home = _workspace(tmp_path / "bare", index=None, clone=False), tmp_path / "home"
    record = {"files": [], "knowledge": {"location": "host:main-mac:~/knowledge/proj", "release": ""}}
    assert kl.knowledge_context(bare, record, "me@main-mac", home=str(home))["knowledge_state"] == "hosts_index_missing"
    fields = kl.knowledge_context(bare, record, "me@main-mac", home=str(home), this_host="main-mac")
    assert fields["knowledge_state"] == "missing" and fields["knowledge_keeper_here"] is True
    (home / "knowledge" / "proj").mkdir(parents=True)
    fields = kl.knowledge_context(bare, record, "me@main-mac", home=str(home), this_host="main-mac")
    assert fields["knowledge_state"] == "present"
    assert fields["knowledge_local_path"] == str(home / "knowledge" / "proj")


def test_this_hosts_id_never_claims_another_hosts_folder(tmp_path):
    bare = _workspace(tmp_path / "bare", index=None, clone=False)
    record = {"files": [], "knowledge": {"location": "host:build-1:~/k", "release": ""}}
    fields = kl.knowledge_context(bare, record, "me@main-mac", this_host="main-mac")
    assert fields["knowledge_state"] == "hosts_index_missing" and fields["knowledge_local_path"] == ""
    fields = kl.knowledge_context(_workspace(tmp_path), _record("host:build-1:~/k"), "me@main-mac",
                                  this_host="main-mac")
    assert fields["knowledge_state"] == "elsewhere" and fields["knowledge_local_path"] == ""
