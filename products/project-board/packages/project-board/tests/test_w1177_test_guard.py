"""W1177: no test may start the live tmux, claude or codex (the coordinator, 7 Dec 2026, after the 10:21Z incident on
dev-main: a test created sessions on the live tmux server and started a real claude with the join prompt)."""

from __future__ import annotations

import os
import shutil
import stat
import subprocess

import pytest

from conftest import _started_program


def _stub(folder, name):
    folder.mkdir(parents=True, exist_ok=True)
    path = folder / name
    path.write_text("#!/bin/sh\nexit 0\n", encoding="utf-8")
    path.chmod(path.stat().st_mode | stat.S_IXUSR)
    return path


@pytest.mark.skipif(shutil.which("tmux") is None, reason="no tmux on this machine")
def test_the_real_tmux_is_refused():
    with pytest.raises(AssertionError, match="real tmux"):
        subprocess.run(["tmux", "-V"], capture_output=True, check=False)


def test_a_stub_under_tmp_path_runs(tmp_path):
    stub = _stub(tmp_path / "bin", "tmux")
    env = {**os.environ, "PATH": f"{stub.parent}{os.pathsep}{os.environ.get('PATH', '')}"}
    assert subprocess.run(["tmux", "-V"], env=env, check=False).returncode == 0
    assert subprocess.run([str(_stub(tmp_path / "bin", "claude"))], check=False).returncode == 0


def test_env_prefixed_programs_are_seen_through(tmp_path):
    outside = "/usr/bin/claude-not-really"     # a path, not under the temp folder, named like nothing guarded
    assert _started_program(["env", "CLAUDE_CONFIG_DIR=/x", "/opt/x/claude", "--resume", "s"], {}) == \
        os.path.realpath("/opt/x/claude")
    assert _started_program(["git", "status"], {}) == ""
    assert _started_program(["env", "A=1", outside], {}) == ""


def test_other_programs_are_untouched():
    assert subprocess.run(["true"], check=False).returncode == 0


def test_a_link_in_tmp_path_named_like_the_agent_runs_though_it_points_outside(tmp_path):
    # #1276's real-table test: a link named claude in a temp folder, pointing at /bin/sleep or the runner's Python.
    import sys

    link = tmp_path / "claude"
    link.symlink_to(sys.executable)
    assert subprocess.run([str(link), "-c", "pass"], check=False).returncode == 0
