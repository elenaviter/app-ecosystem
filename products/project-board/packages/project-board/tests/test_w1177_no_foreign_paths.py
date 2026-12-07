"""W1177: program_runs never touches a path outside the agent's workspace.

The operator's Mac, 7 Dec 2026 about 14:00Z: macOS asked whether "python3.11 would like to access files in your
Documents folder", and the same for other folders, while she did nothing. The relay's heartbeat check resolved the
working directory of every Claude Code and Codex process on the machine, the person's own sessions in ~/Documents,
~/Desktop and ~/Downloads included, and each resolution stat'ed those folders. The coordinator's fix: resolve only the
agent's own workspace and compare each process's directory as the text /proc or lsof reports.
"""

from __future__ import annotations

import builtins
import os
import subprocess

import pytest

from project_board.client import agent_process

pytestmark = pytest.mark.agent_process_real

FOREIGN = ("/Users/someone/Documents/novel", "/Users/someone/Desktop", "/Users/someone/Downloads/x")


def _ps(rows):
    def run(argv, **kwargs):
        assert argv[0] == "ps", argv
        text = "".join(f"{pid} {args}\n" for pid, args in rows)
        return subprocess.CompletedProcess(argv, 0, stdout=text, stderr="")
    return run


@pytest.fixture()
def touched(monkeypatch):
    """Every path a filesystem call is made for, while program_runs runs."""

    seen: list[str] = []

    def spy(name, real):
        def call(path, *args, **kwargs):
            seen.append(os.fspath(path) if isinstance(path, (str, bytes, os.PathLike)) else str(path))
            return real(path, *args, **kwargs)
        monkeypatch.setattr(os.path if name in ("realpath", "exists", "isdir", "isfile", "islink", "lexists")
                            else os, name, call)

    for name in ("stat", "lstat", "listdir", "scandir", "readlink", "access"):
        spy(name, getattr(os, name))
    for name in ("realpath", "exists", "isdir", "isfile", "islink", "lexists"):
        spy(name, getattr(os.path, name))
    real_open = builtins.open
    monkeypatch.setattr(builtins, "open", lambda file, *a, **k: (seen.append(os.fspath(file)), real_open(file, *a, **k))[1])
    return seen


def _foreign(seen):
    return [path for path in seen if any(str(path).startswith(root) for root in FOREIGN)]


def test_a_persons_own_sessions_in_protected_folders_are_never_touched(tmp_path, touched):
    workspace = tmp_path / "alias"
    workspace.mkdir()
    rows = [(10, "claude"), (11, "node /usr/local/bin/claude"), (12, "codex"), (13, "codex -C /Users/someone/Desktop")]
    folders = {10: FOREIGN[0], 11: FOREIGN[1], 12: FOREIGN[2], 13: FOREIGN[1]}
    for kind in ("claude-code", "codex"):
        assert agent_process.program_runs(kind, "sid", str(workspace), run=_ps(rows),
                                          cwd_of=folders.get) is False
    assert _foreign(touched) == []
    assert {path for path in touched if "alias" in path} <= {str(workspace)}   # only our own root is resolved


def test_the_agents_own_process_is_still_found_by_its_folder(tmp_path, touched):
    workspace = tmp_path / "alias"
    (workspace / "applications").mkdir(parents=True)
    rows = [(10, "claude"), (20, "claude")]
    folders = {10: FOREIGN[0], 20: str(workspace / "applications")}
    assert agent_process.program_runs("claude-code", "sid", str(workspace), run=_ps(rows), cwd_of=folders.get) is True
    assert _foreign(touched) == []


def test_a_workspace_reached_through_a_link_is_matched_by_its_resolved_form(tmp_path):
    real = tmp_path / "real"
    real.mkdir()
    link = tmp_path / "link"
    link.symlink_to(real)
    rows = [(10, "claude")]
    # /proc and lsof report the resolved directory; the workspace is configured through the link.
    assert agent_process.program_runs("claude-code", "sid", str(link), run=_ps(rows),
                                      cwd_of={10: str(real / "applications")}.get) is True


def test_text_only_comparison_never_matches_a_sibling_or_a_relative_folder(tmp_path):
    workspace = str(tmp_path / "alias")
    roots = agent_process._roots(workspace)
    assert not agent_process._inside(str(tmp_path / "alias-other"), workspace, roots)
    assert not agent_process._inside("alias/applications", workspace, roots)
    assert not agent_process._inside("", workspace, roots)
    assert agent_process._inside(str(tmp_path / "alias" / "x" / ".." / "y"), workspace, roots)
