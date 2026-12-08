"""W1238: the relay never starts an agent session over the whole disk, the home folder, a volume or a cloud folder.

8 Dec 2026: a session the relay started ran a search from "/" and macOS asked the operator for her network volumes and
Google Drive. Whatever an agent searches, its start line can't hand it those folders. claude-test's review of #1348 added
Codex's -C/--cd, letter case on macOS, relative folders, every folder of a multi-folder --add-dir, and Run.
"""

from __future__ import annotations

import os

import pytest

from project_board.client import machine_agents
from project_board.contract.errors import DomainError

fence = machine_agents.refuse_wide_launch_folders


@pytest.fixture
def home(tmp_path):
    """A real home on disk, so realpath and symlinks are exercised for real."""
    root = tmp_path / "Users" / "someone"
    (root / ".kdcube" / "pb" / "workspaces" / "a").mkdir(parents=True)
    (root / "Library" / "CloudStorage" / "GoogleDrive-x").mkdir(parents=True)
    return root


def refused(cwd, argv, home, **kwargs):
    with pytest.raises(DomainError) as error:
        fence(cwd, argv, home=str(home), **kwargs)
    assert error.value.code == "work_agent_launch_folder_too_wide"


def test_the_disk_the_home_and_anything_holding_it_are_refused(home):
    ws = str(home / ".kdcube/pb/workspaces/a")
    refused("/", ["claude"], home)
    refused(str(home), ["claude"], home)
    refused(str(home.parent), ["claude"], home)
    refused(ws, ["claude", "--add-dir", "/"], home)
    refused(ws, ["claude", "--add-dir", str(home)], home)


def test_mounted_volumes_and_cloud_folders_are_refused(home):
    ws = str(home / ".kdcube/pb/workspaces/a")
    for folder in ("/Volumes/share", "/mnt/nas", "/media/usb", "/run/media/u/disk",
                   str(home / "Library/CloudStorage/GoogleDrive-x"), str(home / "Library/Mobile Documents")):
        refused(ws, ["claude", "--add-dir", folder], home)
    refused(ws, ["claude", "--add-dir=/Volumes/share"], home)


def test_codex_resume_with_a_wide_cd_is_refused(home):
    ws = str(home / ".kdcube/pb/workspaces/a")
    refused("", ["codex", "resume", "s", "-C", "/"], home)
    refused(ws, ["codex", "resume", "s", "--cd", str(home)], home)
    refused(ws, ["codex", "resume", "s", "--cd=/"], home)
    fence("", ["codex", "resume", "s", "-C", ws], home=str(home))


def test_every_folder_of_a_multi_folder_add_dir_is_read(home):
    ws = str(home / ".kdcube/pb/workspaces/a")
    refused(ws, ["claude", "--add-dir", "/tmp", "/", "--dangerously-skip-permissions"], home)


def test_a_relative_folder_is_read_against_the_sessions_own_folder(home):
    ws = str(home / ".kdcube/pb/workspaces/a")
    fence(ws, ["claude", "--add-dir", ".."], home=str(home))                      # .../workspaces: fine
    refused(ws, ["claude", "--add-dir", "../../../.."], home)                     # the home itself
    refused(str(home / ".kdcube"), ["codex", "resume", "s", "-C", "../.."], home)  # -C relative to cwd


def test_letter_case_is_ignored_on_macos(home):
    ws = str(home / ".kdcube/pb/workspaces/a")
    refused(ws, ["claude", "--add-dir", str(home).upper()], home, fold=True)
    refused(ws, ["claude", "--add-dir", "/volumes/x"], home, fold=True)
    fence(ws, ["claude", "--add-dir", "/volumes/x"], home=str(home), fold=False)   # Linux: a different folder


def test_a_symlink_to_the_home_is_refused_and_a_symlinked_workspace_is_fine(home, tmp_path):
    (tmp_path / "to-home").symlink_to(home)
    (tmp_path / "to-ws").symlink_to(home / ".kdcube/pb/workspaces/a")
    refused(str(home / ".kdcube/pb/workspaces/a"), ["claude", "--add-dir", str(tmp_path / "to-home")], home)
    fence(str(tmp_path / "to-ws"), ["claude", "--add-dir", str(home / ".kdcube")], home=str(home))


def test_an_agents_own_workspace_and_the_kdcube_folder_are_fine(home):
    fence(str(home / ".kdcube/pb/workspaces/a"), ["claude", "--resume", "s1", "--add-dir", str(home / ".kdcube"),
                                                 "--dangerously-skip-permissions"], home=str(home))


def test_run_adds_only_the_workspaces_folder_and_it_passes(home, monkeypatch):
    assert f"--add-dir {machine_agents.RUN_ADDED_FOLDER} " in machine_agents.CLAUDE_TMUX   # the folder Run's script adds
    monkeypatch.setenv("HOME", str(home))
    fence(str(home / ".kdcube/pb/workspaces/a"), ["--add-dir", machine_agents.RUN_ADDED_FOLDER], home=str(home))


def test_home_comes_from_the_account_not_an_overridden_HOME(monkeypatch):
    monkeypatch.setenv("HOME", "/tmp/elsewhere")
    assert machine_agents._real_home() != os.path.realpath("/tmp/elsewhere")


def test_start_refuses_before_tmux_runs(home, monkeypatch):
    ran = []
    sessions = machine_agents.Tmux.__new__(machine_agents.Tmux)
    sessions._run_scoped = lambda *args, **kwargs: ran.append(args)
    monkeypatch.setattr(machine_agents, "_real_home", lambda: str(home))
    with pytest.raises(DomainError):
        sessions.start("agent", "/", ["claude"])
    assert ran == []
