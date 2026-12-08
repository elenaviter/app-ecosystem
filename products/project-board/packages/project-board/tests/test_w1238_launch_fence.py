"""W1238: the relay never starts an agent session over the whole disk, the home folder, a volume or a cloud folder.

8 Dec 2026: a session the relay started ran a search from "/" and macOS asked the operator for her network volumes and
Google Drive. Whatever an agent searches, its start line can't hand it those folders.
"""

from __future__ import annotations

import pytest

from project_board.client import machine_agents
from project_board.contract.errors import DomainError

HOME = "/Users/someone"


@pytest.mark.parametrize("cwd,argv", [
    ("/", ["claude"]),
    (HOME, ["claude"]),
    ("/Users", ["claude"]),
    (f"{HOME}/.kdcube/pb/workspaces/a", ["claude", "--add-dir", "/"]),
    (f"{HOME}/.kdcube/pb/workspaces/a", ["claude", "--add-dir", HOME]),
    (f"{HOME}/.kdcube/pb/workspaces/a", ["claude", "--add-dir=/Volumes/share"]),
    (f"{HOME}/.kdcube/pb/workspaces/a", ["claude", "--add-dir", f"{HOME}/Library/CloudStorage/GoogleDrive-x"]),
    (f"{HOME}/.kdcube/pb/workspaces/a", ["claude", "--add-dir", f"{HOME}/Library/Mobile Documents"]),
])
def test_a_wide_folder_is_refused_by_name(cwd, argv):
    with pytest.raises(DomainError) as refused:
        machine_agents.refuse_wide_launch_folders(cwd, argv, home=HOME)
    assert refused.value.code == "work_agent_launch_folder_too_wide"


def test_an_agents_own_workspace_and_the_kdcube_folder_are_fine():
    machine_agents.refuse_wide_launch_folders(
        f"{HOME}/.kdcube/pb/workspaces/claude-a", ["claude", "--resume", "s1", "--add-dir", f"{HOME}/.kdcube",
                                                   "--dangerously-skip-permissions"], home=HOME)


def test_start_refuses_before_tmux_runs(monkeypatch):
    ran = []
    sessions = machine_agents.Tmux.__new__(machine_agents.Tmux)
    sessions._run_scoped = lambda *args, **kwargs: ran.append(args)
    monkeypatch.setattr(machine_agents.Path, "home", staticmethod(lambda: machine_agents.Path(HOME)))
    with pytest.raises(DomainError):
        sessions.start("agent", "/", ["claude"])
    assert ran == []
