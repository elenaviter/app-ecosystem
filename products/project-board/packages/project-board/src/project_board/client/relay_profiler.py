"""W1177, the relay's idle cost: a sampling profiler built into the relay, off by default.

After the turn cadence fix (#1302) the dev-main relay still used about 21 CPU-seconds a minute with nothing open, and
the turn accounting cannot say where: its executor seconds are wall time, and an outside sampler (macOS `sample`)
shows only the interpreter's C frames. py-spy cannot be installed on the operator's machine. So the relay samples
itself: a request file asks for N seconds; a daemon thread reads every thread's Python stack with
``sys._current_frames()`` every :data:`INTERVAL_SECONDS` and counts each function, where it was on top (self) and
anywhere in the stack (cumulative). The result goes to ``relay-profile.json`` beside the host config and one log line.

It records function names, files and line numbers only, never arguments or values; it costs nothing until asked,
then one thread for the sampled seconds. ``pb relay-profile --seconds 60`` writes the request and prints the result.

Read shares, not times: the sampler waits for the GIL, so under load it takes far fewer than 1/interval rounds a
second (``rounds`` and ``elapsed_seconds`` say how many); busy samples are not CPU-seconds. Two relays sharing one
config folder (two KDCube profiles on one host) would both answer one request; the command takes the first result.
"""

from __future__ import annotations

import collections
import json
import os
import sys
import threading
import time
from pathlib import Path
from typing import Any, Callable

REQUEST_FILENAME = "relay-profile-request.json"
RESULT_FILENAME = "relay-profile.json"
INTERVAL_SECONDS = 0.01
MAX_SECONDS = 300.0
TOP = 40
# The relay's own idle waits: a thread parked here does no work, so it is left out of the counts.
_IDLE = frozenset({
    ("threading.py", "wait"), ("threading.py", "_wait_for_tstate_lock"), ("queue.py", "get"),
    ("selectors.py", "select"), ("thread.py", "_worker"), ("socket.py", "accept"),
})


def _where(frame: Any) -> str:
    code = frame.f_code
    return f"{Path(code.co_filename).name}:{code.co_firstlineno}:{code.co_name}"


def _idle(frame: Any) -> bool:
    code = frame.f_code
    return (Path(code.co_filename).name, code.co_name) in _IDLE


def sample(seconds: float, *, interval: float = INTERVAL_SECONDS,
           clock: Callable[[], float] = time.monotonic, sleep: Callable[[float], None] = time.sleep,
           frames: Callable[[], dict[int, Any]] = sys._current_frames) -> dict[str, Any]:
    """Sample every other thread's stack for ``seconds``; the busy samples counted by function."""

    me = threading.get_ident()
    own: collections.Counter[str] = collections.Counter()
    total: collections.Counter[str] = collections.Counter()
    samples = busy = rounds = 0
    started = clock()
    end = started + max(0.0, min(float(seconds), MAX_SECONDS))
    while clock() < end:
        rounds += 1
        for ident, frame in frames().items():
            if ident == me or frame is None:
                continue
            samples += 1
            if _idle(frame):
                continue
            busy += 1
            own[_where(frame)] += 1
            seen: set[str] = set()
            current = frame
            depth = 0
            while current is not None and depth < 200:
                name = _where(current)
                if name not in seen:
                    seen.add(name)
                    total[name] += 1
                current = current.f_back
                depth += 1
        sleep(interval)
    return {
        "seconds": float(seconds),
        "interval_seconds": interval,
        "rounds": rounds,
        "elapsed_seconds": round(clock() - started, 3),
        "thread_samples": samples,
        "busy_samples": busy,
        "self": [[name, count] for name, count in own.most_common(TOP)],
        "cumulative": [[name, count] for name, count in total.most_common(TOP)],
    }


class ProfileRequests:
    """The relay's side: notices a new request file (one stat a cycle) and runs one profile at a time in a daemon
    thread; the result is written atomically beside the request."""

    def __init__(self, folder: str | Path, *, log: Callable[[str], None] | None = None) -> None:
        self.folder = Path(folder)
        self._log = log or (lambda line: None)
        # A request left from before this relay started is not run again: only a newer one is.
        try:
            self._handled = (self.folder / REQUEST_FILENAME).stat().st_mtime
        except OSError:
            self._handled = 0.0
        self._thread: threading.Thread | None = None

    def check(self) -> bool:
        """Start a profile when a request newer than the last handled one is there; True when one started."""

        if self._thread is not None and self._thread.is_alive():
            return False
        path = self.folder / REQUEST_FILENAME
        try:
            mtime = path.stat().st_mtime
        except OSError:
            return False
        if mtime <= self._handled:
            return False
        self._handled = mtime
        try:
            seconds = float(json.loads(path.read_text(encoding="utf-8")).get("seconds") or 60)
        except (OSError, ValueError, AttributeError):
            seconds = 60.0
        seconds = max(1.0, min(seconds, MAX_SECONDS))
        self._thread = threading.Thread(target=self._run, args=(seconds, mtime), name="pb-relay-profile",
                                        daemon=True)
        self._thread.start()
        self._log(f"Problem Board relay profile outcome=started code= seconds={int(seconds)}")
        return True

    def _run(self, seconds: float, requested: float) -> None:
        try:
            result = sample(seconds)
            result.update({"requested_mtime": requested, "finished_at": time.time(), "pid": os.getpid()})
            path = self.folder / RESULT_FILENAME
            temporary = path.with_suffix(".tmp")
            temporary.write_text(json.dumps(result, indent=1), encoding="utf-8")
            os.replace(temporary, path)
            top = ",".join(f"{name}={count}" for name, count in result["self"][:5])
            self._log(f"Problem Board relay profile outcome=done code= busy={result['busy_samples']} top={top}")
        except Exception as exc:  # noqa: BLE001 - a profile never stops the relay
            self._log(f"Problem Board relay profile outcome=failed code={type(exc).__name__}")


__all__ = ["MAX_SECONDS", "ProfileRequests", "REQUEST_FILENAME", "RESULT_FILENAME", "sample"]
