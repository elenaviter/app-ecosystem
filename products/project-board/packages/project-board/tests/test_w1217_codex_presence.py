"""W1217: a Codex thread's presence from its writer lock, when the thread has no process of its own.

A Codex thread inside a shared `codex app-server` (the Codex app) never gets a pid in its binding, so the board read
its session as "unknown". Codex keeps ``$CODEX_HOME/thread-writer-locks/<thread id>.lock`` only while the thread is
open and holds an exclusive flock on it (claude-e-main's check on dev-main, 8 Dec 2026). The relay reads that, never
taking the lock itself.
"""

from __future__ import annotations

import fcntl
import os
import subprocess
import sys
from pathlib import Path

import pytest

from project_board.client.runtime_launch import Probes, capture_session_binding, codex_thread_state, observe_session

THREAD = "01a213cc-97a0-77a0-af6c-a1020186658d"


def _lock_file(home: Path, thread: str = THREAD) -> Path:
    folder = home / "thread-writer-locks"
    folder.mkdir(parents=True, exist_ok=True)
    path = folder / f"{thread}.lock"
    path.touch()
    return path


def _proc_with_locks(tmp_path: Path, lines: list[str]) -> Path:
    proc = tmp_path / "proc"
    proc.mkdir()
    (proc / "locks").write_text("\n".join(lines) + "\n")
    return proc


def _lock_line(path: Path, *, waiting: bool = False) -> str:
    info = path.stat()
    device = f"{os.major(info.st_dev):02x}:{os.minor(info.st_dev):02x}:{info.st_ino}"
    return f"1: {'-> ' if waiting else ''}FLOCK  ADVISORY  WRITE 4242 {device} 0 EOF"


def test_a_codex_binding_keeps_its_home_and_an_app_thread_reads_running_while_its_lock_is_held(tmp_path):
    home = tmp_path / "codex-home"
    path = _lock_file(home)
    probes = Probes(proc=_proc_with_locks(tmp_path, [_lock_line(path)]), env={"CODEX_HOME": str(home)})
    # pb worker listen from a tool shell of the Codex app: the process above it is `codex app-server`, so no pid
    binding = capture_session_binding("codex", THREAD, probes=probes, start_pid=1)
    assert binding["codex_home"] == str(home)
    assert "pid" not in binding
    assert observe_session(binding, probes=probes) == "running"


def test_no_lock_file_or_a_file_nobody_holds_is_absent(tmp_path):
    home = tmp_path / "codex-home"
    other = _lock_file(home, "01a10955-0000-7000-8000-000000000000")
    probes = Probes(proc=_proc_with_locks(tmp_path, [_lock_line(other)]), env={})
    binding = {"session_id": THREAD, "codex_home": str(home)}
    assert observe_session(binding, probes=probes) == "absent"        # the thread closed: Codex removed its file
    _lock_file(home)
    assert observe_session(binding, probes=probes) == "absent"        # a file left behind that nobody holds


def test_a_lock_table_that_cant_be_read_is_unknown_and_so_is_an_odd_thread_id(tmp_path):
    home = tmp_path / "codex-home"
    _lock_file(home)
    def no_lsof(argv):
        return None
    probes = Probes(proc=tmp_path / "no-proc", run=no_lsof, env={})
    assert codex_thread_state(str(home), THREAD, probes=probes) == "unknown"
    assert codex_thread_state(str(home), "../../etc/passwd", probes=probes) == "unknown"
    assert codex_thread_state("", THREAD, probes=probes) == "unknown"
    assert observe_session({"session_id": THREAD}, probes=probes) == "unknown"   # a binding from before W1217
    # a Codex that keeps no writer locks (or another home): no folder, so no evidence, never absent
    assert codex_thread_state(str(tmp_path / "bare-home"), THREAD, probes=Probes(proc=tmp_path / "no-proc")) == "unknown"


def test_without_proc_locks_lsof_says_who_holds_it(tmp_path):
    home = tmp_path / "codex-home"
    path = _lock_file(home)
    seen = []
    def lsof(answer: str, code: int):
        def run(argv):
            seen.append(list(argv))
            return subprocess.CompletedProcess(argv, code, stdout=answer, stderr="")
        return run
    assert Probes(proc=tmp_path / "no-proc", run=lsof("92782\n", 0)).lock_held(path) is True
    assert Probes(proc=tmp_path / "no-proc", run=lsof("", 1)).lock_held(path) is False
    assert Probes(proc=tmp_path / "no-proc", run=lsof("", 2)).lock_held(path) is None
    assert seen[0] == ["lsof", "-t", "--", str(path)]


def test_a_dedicated_codex_process_still_decides_by_its_pid(tmp_path):
    home = tmp_path / "codex-home"
    probes = Probes(proc=_proc_with_locks(tmp_path, []), env={})
    binding = {"session_id": THREAD, "codex_home": str(home), "pid": 999_999_999, "start": "boot:1"}
    # the lock isn't consulted when the binding has its own process
    assert observe_session(binding, probes=probes) != "running"


@pytest.mark.skipif(not sys.platform.startswith("linux"), reason="reads the kernel's /proc/locks")
def test_a_real_flock_is_seen_in_proc_locks_and_its_release_too(tmp_path):
    home = tmp_path / "codex-home"
    path = _lock_file(home)
    probes = Probes(env={})
    binding = {"session_id": THREAD, "codex_home": str(home)}
    assert observe_session(binding, probes=probes) == "absent"
    with path.open("r+") as handle:
        fcntl.flock(handle, fcntl.LOCK_EX | fcntl.LOCK_NB)
        assert observe_session(binding, probes=probes) == "running"
        fcntl.flock(handle, fcntl.LOCK_UN)
    assert observe_session(binding, probes=probes) == "absent"
