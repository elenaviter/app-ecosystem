"""Docker Desktop's open files, kept away from macOS's limit for one process (184,320).

Docker's Linux keeps every file of a shared folder open on the Mac for as long as it remembers it, so ordinary reading
fills the table. ``echo 2 > /proc/sys/vm/drop_caches`` makes it forget the unused ones; no file is deleted and nothing
stops. On 23 Dec 2026 that took dev-main from 165,733 to 127,017 in 13 seconds.

A stopgap until fewer folders are shared with the containers. Off unless ``DOCKER_FILES_ON`` exists in the watch's
folder: remove that file to switch it off. Each run is one line in ``docker_files.jsonl``; the count a minute later is
taken by a later pass, so no pass waits. Two runs in a row that free little stop it, with a warning, until a person
removes ``docker_files.json``.
"""
from __future__ import annotations

import json
import subprocess
import time
from pathlib import Path
from typing import Callable, Optional

from .checks import bounded_run
from .handles import open_file_counter, parse_processes

LINE = 120_000
EVERY_SECONDS = 3600
AGAIN_SECONDS = 5 * 60              # once, after a run that freed little: something was reading the files just then
SETTLE_SECONDS = 60
LATE_SECONDS = 5 * 60               # a count later than this says nothing about the run
LITTLE = 10_000
URGENT = 150_000                    # from here it does not wait for the hour, when URGENT_SWITCH exists too
TIMEOUT = 60
URGENT_SWITCH = "DOCKER_FILES_URGENT_ON"
SWITCH, STATE, LOG = "DOCKER_FILES_ON", "docker_files.json", "docker_files.jsonl"
STOPPED = "docker_files_stopped"
MACHINE = "com.apple.Virtualization.VirtualMachine"
# One exact image that is on dev-main already, by its digest: it runs with full rights, so no newer `alpine` may take
# its place. It is never fetched.
COMMAND = ["docker", "run", "--rm", "--pull=never", "--network", "none", "--privileged", "--entrypoint", "sh",
           "alpine@sha256:deacde40308b959536d03736c06b3d40e090189155a25fe244ec5c606cf9dc2e",
           "-c", "echo 2 > /proc/sys/vm/drop_caches"]


def docker_open_files(*, run: Callable = bounded_run,
                      counter: Callable[[], Optional[Callable]] = open_file_counter) -> Optional[int]:
    """The open files of Docker's virtual machine; None when it does not run or cannot be read."""
    count = counter()
    rc, text = run(["ps", "-axo", "pid=,comm="], 5) if count else (1, "")
    found = [count(pid) for pid, name in parse_processes(text) if name == MACHINE] if rc == 0 else []
    return max((n for n in found if n is not None), default=None)


def load(home: Path) -> dict:
    try:
        value = json.loads((home / STATE).read_text())
        return value if isinstance(value, dict) else {}
    except (OSError, ValueError):
        return {}


def warnings(home: Path) -> set:
    return {STOPPED} if (home / SWITCH).exists() and load(home).get("stopped") else set()


def keep_low(home: Path, *, now: float, total: Optional[int], blocked: Optional[str], dry_run: bool, runner: Callable,
             measure: Callable[[], Optional[int]] = docker_open_files) -> Optional[dict]:
    """One pass of it. ``total`` is the whole Mac's count, which is never below Docker's: most passes end there.
    ``blocked`` names why nothing may run now."""
    if not (home / SWITCH).exists():
        return None
    state = load(home)
    before_state = dict(state)
    lines: list = []
    pending = state.get("pending")
    if pending:
        if now - pending["at"] < SETTLE_SECONDS:
            return None
        after = measure()
        late = now - pending["at"] > LATE_SECONDS        # the Mac slept, or the watch stood still
        freed = 0 if pending["rc"] != 0 else None if after is None or late else pending["before"] - after
        line = {**pending, "after": after, "freed": freed}
        lines.append(line)
        state["pending"] = None
        second = pending.get("second_try", False)
        urgent = pending.get("urgent", False)            # beside the hourly runs: it judges nothing
        poor = freed is not None and freed < LITTLE
        # A run that went well but freed little gets one more try soon. That try can only help: when it frees little too,
        # it doesn't count towards the stop, and the next one is an hour later.
        state["again"] = poor and pending["rc"] == 0 and not second and not urgent
        if freed is not None and not urgent and not (second and poor):  # a late count, or Docker gone, says nothing about the run
            state["little"] = state.get("little", 0) + 1 if poor else 0
        state["stopped"] = line["stopped"] = state.get("little", 0) >= 2
    since = now - state.get("last_at", 0)
    due = not pending and not state.get("stopped") and since >= (AGAIN_SECONDS if state.get("again") else EVERY_SECONDS)
    # A search in a container opened 47,000 files in under a minute on 24 Dec 2026: an hour is too long to wait then.
    hurry = not due and (total or 0) >= URGENT and since >= SETTLE_SECONDS and (home / URGENT_SWITCH).exists()
    if (due or hurry) and total is not None and total >= LINE:
        count = measure()
        if count is not None and count >= (LINE if due else URGENT):
            if blocked:
                if state.get("skipped") != blocked:      # said once for each reason, not every minute
                    lines.append({"at": now, "before": count, "skipped": blocked})
                state["skipped"] = blocked
            elif dry_run:
                lines.append({"at": now, "before": count, "dry_run": True})
                state.update(last_at=now, skipped=None, again=False)
            else:
                second = due and state.get("again", False)
                state.update(last_at=now, skipped=None, again=False)
                _save(home, state)                       # first, so a run that hangs is not started again
                started = time.time()
                try:
                    rc = getattr(runner(COMMAND, capture_output=True, text=True, timeout=TIMEOUT), "returncode", None)
                except subprocess.TimeoutExpired:
                    rc = 124
                except OSError:
                    rc = 127
                state["pending"] = {"at": now, "before": count, "rc": rc, "seconds": round(time.time() - started, 1)}
                if second:
                    state["pending"]["second_try"] = True
                if hurry:
                    state["pending"]["urgent"] = True
    if state != before_state:
        _save(home, state)
    if lines:
        try:
            with (home / LOG).open("a") as out:
                for line in lines:
                    out.write(json.dumps({"time": time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime(line["at"])), **line},
                                         sort_keys=True) + "\n")
        except OSError:
            pass
    return lines[-1] if lines else None


def _save(home: Path, state: dict) -> None:
    path = home / STATE
    tmp = path.with_suffix(".json.tmp")
    tmp.write_text(json.dumps(state, sort_keys=True))
    tmp.replace(path)
