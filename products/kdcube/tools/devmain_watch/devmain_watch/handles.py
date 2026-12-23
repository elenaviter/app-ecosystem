"""Who holds the host's open files, read-only: the dev-main watch names the holders before the system runs out.

On 22 Dec 2026 dev-main answered "too many open files in system" with 63 % of ``kern.maxfiles`` in use, and minutes
later macOS panicked and restarted. Nobody had recorded who held the files.

``holders`` asks libproc for each process's list of descriptors and counts them. It reads no path and no content, and
starts one bounded ``ps`` for the names. ``lsof`` is not used: it stopped at 10,000 descriptors for one process.
"""
from __future__ import annotations

import ctypes
from typing import Callable, Optional

from .checks import bounded_run

PROC_PIDLISTFDS = 1
FD_INFO_BYTES = 8                 # struct proc_fdinfo: int32 fd, uint32 type
SPARE_FDS = 4096                  # room for descriptors opened between sizing the buffer and reading it
TOP = 5


def open_file_counter() -> Optional[Callable[[int], Optional[int]]]:
    """A function from a pid to its number of open descriptors; None when libproc cannot be loaded (not macOS).

    The function answers None for a process this user may not read, or one that has gone."""
    try:
        lib = ctypes.CDLL("/usr/lib/libproc.dylib")
        call = lib.proc_pidinfo
    except (OSError, AttributeError):
        return None
    call.argtypes = [ctypes.c_int, ctypes.c_int, ctypes.c_uint64, ctypes.c_void_p, ctypes.c_int]
    call.restype = ctypes.c_int

    def count(pid: int) -> Optional[int]:
        estimate = call(pid, PROC_PIDLISTFDS, 0, None, 0)      # bytes the list may need, never the count itself
        if estimate <= 0:
            return None
        size = estimate + SPARE_FDS * FD_INFO_BYTES
        got = call(pid, PROC_PIDLISTFDS, 0, ctypes.create_string_buffer(size), size)
        return got // FD_INFO_BYTES if got > 0 else None
    return count


def parse_processes(ps_text: str) -> list[tuple[int, str]]:
    """``ps -axo pid=,comm=`` lines -> (pid, the program's file name)."""
    found = []
    for line in ps_text.splitlines():
        pid, _, comm = line.strip().partition(" ")
        if pid.isdigit() and comm.strip():
            found.append((int(pid), comm.strip().rsplit("/", 1)[-1]))
    return found


def holders(*, top: int = TOP, run: Callable = bounded_run,
            counter: Callable[[], Optional[Callable]] = open_file_counter) -> Optional[dict]:
    """The processes with the most open files, largest first, and how many processes could not be read.

    None when nothing could be read. A system process of another user counts in ``unread``, so a holder that is not
    listed is never mistaken for one that does not exist."""
    count = counter()
    if count is None:
        return None
    rc, text = run(["ps", "-axo", "pid=,comm="], 5)
    if rc != 0:
        return None
    found, unread = [], 0
    for pid, name in parse_processes(text):
        n = count(pid)
        if n is None:
            unread += 1
        else:
            found.append({"pid": pid, "name": name, "open_files": n})
    if not found:
        return None
    found.sort(key=lambda h: (-h["open_files"], h["pid"]))
    return {"top": found[:top], "counted": sum(h["open_files"] for h in found), "unread_processes": unread}


def summary(reading: dict, top: int = 3) -> str:
    named = ", ".join(f"{h['name']} (pid {h['pid']}) {h['open_files']}" for h in reading["top"][:top])
    return f"most open files: {named}; {reading['unread_processes']} processes not readable"
