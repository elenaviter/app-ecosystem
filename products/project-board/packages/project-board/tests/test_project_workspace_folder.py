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
