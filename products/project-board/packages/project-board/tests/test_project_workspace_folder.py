"""W1060: the agent's common folder, and one folder per project inside it.

Operator, 2 Dec: "<root>/<alias>/ for that "common" use and
<root>/<alias>/<project-A>/ AGENTS.md(A) clones wt/ rv/ scratch/
<root>/<alias>/<project-B>/ AGENTS.md(B) clones wt/ rv/ scratch/ for per project".
Every further project (one with its own Card) uses its folder from the start;
the first project keeps ``<alias>/`` until the agent migrates it, after which
the channel's layout is ``per_project``.
"""

from __future__ import annotations

from dataclasses import replace
from pathlib import Path

import pytest

from project_board.client import host_config
from project_board.client.workspace_instructions import ensure_project_files_block
from project_board.contract.errors import DomainError
from relay_helpers import make_host

FIRST = "work:project:alpha"
FURTHER = "work:project:beta"


def test_a_projects_folder_is_its_id_inside_the_common_folder(tmp_path):
    assert host_config.project_workspace_folder(tmp_path / "ops", FURTHER) == str(tmp_path / "ops" / "beta")
    assert host_config.project_workspace_folder(tmp_path / "ops", "beta") == str(tmp_path / "ops" / "beta")
    for bad in ("", "work:project:", "work:project:a/b", "work:project:.."):
        with pytest.raises(DomainError):
            host_config.project_workspace_folder(tmp_path / "ops", bad)


def test_further_projects_use_their_folder_and_the_first_waits_for_migration(tmp_path):
    _host, _identity, channel = make_host(tmp_path)
    with_further = replace(channel, project_profiles={FURTHER: "p-beta"})
    assert with_further.uses_project_folder(FURTHER)
    assert not with_further.uses_project_folder(FIRST)
    migrated = replace(with_further, workspace_layout=host_config.WORKSPACE_LAYOUT_PER_PROJECT)
    assert migrated.uses_project_folder(FIRST) and migrated.uses_project_folder(FURTHER)


def test_the_layout_round_trips_and_only_per_project_is_accepted(tmp_path):
    _host, _identity, channel = make_host(tmp_path)
    assert "workspace_layout" not in channel.to_mapping()
    migrated = host_config.WorkerChannelConfig.from_mapping(
        {**channel.to_mapping(), "workspace_layout": "per_project"})
    assert migrated.workspace_layout == "per_project"
    assert migrated.to_mapping()["workspace_layout"] == "per_project"
    with pytest.raises(DomainError):
        host_config.WorkerChannelConfig.from_mapping({**channel.to_mapping(), "workspace_layout": "nested"})


def _files():
    return [{"path": "docs/project-facts.md", "kind": "facts", "description": "Facts", "present": True,
             "repository": "journal", "absolute_path": "/x"}]


def test_a_project_folder_gets_its_own_files_block_and_the_common_folder_none(tmp_path):
    common = tmp_path / "ops"
    folder = Path(host_config.project_workspace_folder(common, FURTHER))
    folder.mkdir(parents=True)
    result = ensure_project_files_block(folder, alias="ops", runtime_kind="claude-code", project_id="beta",
                                        files_revision=1, files=_files())
    assert result["state"] != "workspace_is_not_an_alias_folder"
    assert not (common / "AGENTS.md").exists()


def test_a_folder_outside_the_alias_folder_is_still_refused(tmp_path):
    stray = tmp_path / "somewhere" / "beta"
    stray.mkdir(parents=True)
    result = ensure_project_files_block(stray, alias="ops", runtime_kind="claude-code", project_id="beta",
                                        files_revision=1, files=_files())
    assert result["state"] == "workspace_is_not_an_alias_folder"


def test_every_command_acting_for_a_further_project_uses_its_one_folder(monkeypatch, tmp_path):
    """connect-project, context, the files fingerprint, the journal and the sweep agree (review F1)."""

    import argparse
    from types import SimpleNamespace

    from project_board.client import cli
    SharedFieldStore = cli.SharedFieldStore

    host, identity, _channel = make_host(tmp_path)
    host_config.set_worker_project_profile(host.path, identity=identity, project_ref=FURTHER, profile="p-beta")
    host = host_config.HostRelayConfig.load(host.path)
    channel = host.worker(identity)
    common = cli._agent_workspace_for(host, identity)
    expected = host_config.project_workspace_folder(common, FURTHER)

    # connect-project and workspace-report
    field = SimpleNamespace(read_project_repositories=lambda _id: {"revision": 1, "repositories": []})
    monkeypatch.setattr(cli, "_commit_email", lambda *a, **k: ("", ""))
    args = argparse.Namespace(project_ref=FURTHER)
    assert cli._project_workspace(args, host, field, identity)[3] == expected
    # context
    context = cli._worker_project_context(host, SharedFieldStore(host.field_root), FURTHER, channel=channel)
    assert context["workspace"] == expected
    # the files fingerprint and the files-changed signal
    assert cli._agent_workspace_for(host, identity, FURTHER) == expected
    # the journal
    seen = {}
    monkeypatch.setattr(cli, "_journals_in", lambda config, *, worker_name, workspace: seen.setdefault("j", workspace))
    monkeypatch.setattr(cli, "_identity", lambda _args: identity)
    cli._worker_journals(host, argparse.Namespace(project_ref=FURTHER))
    assert seen["j"] == expected
    # the sweep
    field_reader = SimpleNamespace(read_worker=lambda _name: {"attended_project_refs": [FIRST, FURTHER]})
    assert cli._sweep_project_folders(Path(common), host, field_reader, identity) == [Path(expected)]
    # The first project, not migrated, stays in the common folder.
    assert cli._agent_workspace_for(host, identity, FIRST) == common
    # Once migrated, the sweep finds the attended first project's folder too.
    migrated = replace(channel, workspace_layout=host_config.WORKSPACE_LAYOUT_PER_PROJECT)
    migrated_host = SimpleNamespace(worker=lambda _identity: migrated)
    assert cli._sweep_project_folders(Path(common), migrated_host, field_reader, identity) == sorted(
        [Path(host_config.project_workspace_folder(common, FIRST)), Path(expected)])


def test_the_sweep_finds_clones_in_a_project_folder(tmp_path):
    import subprocess

    from project_board.client import workspace_sweep

    common = tmp_path / "ops"
    project = common / "beta"
    for clone in (common / "app", project / "app"):
        clone.mkdir(parents=True)
        subprocess.run(["git", "init", "-q", str(clone)], check=True)
    trees = workspace_sweep.inspect_workspace(common, project_folders=[project], measure=False)
    assert {str(tree.path) for tree in trees if tree.kind == "clone"} == {str(common / "app"), str(project / "app")}
