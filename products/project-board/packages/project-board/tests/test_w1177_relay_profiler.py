"""W1177, the relay's idle cost: the built-in sampling profiler, off until asked (pb relay-profile)."""

from __future__ import annotations

import json
import os
import threading
import time
from types import SimpleNamespace

from project_board.client import relay_profiler


def _frame(file, line, name, back=None):
    return SimpleNamespace(f_code=SimpleNamespace(co_filename=file, co_firstlineno=line, co_name=name), f_back=back)


def test_sample_counts_busy_functions_and_leaves_idle_waits_out():
    root = _frame("/x/relay.py", 10, "poll_once")
    busy = _frame("/x/store.py", 99, "read_worker", back=_frame("/x/relay.py", 50, "_turn", back=root))
    idle = _frame("/usr/lib/threading.py", 1, "wait", back=root)
    ticks = iter([0.0, 0.0, 0.5, 1.0, 1.5])
    result = relay_profiler.sample(1.0, clock=lambda: next(ticks), sleep=lambda s: None,
                                   frames=lambda: {1: busy, 2: idle})
    assert result["thread_samples"] == 4 and result["busy_samples"] == 2 and result["rounds"] == 2
    assert result["self"] == [["store.py:99:read_worker", 2]]
    assert dict(map(tuple, result["cumulative"])) == {"store.py:99:read_worker": 2, "relay.py:50:_turn": 2,
                                                      "relay.py:10:poll_once": 2}


def test_a_request_starts_one_profile_and_its_result_is_written_beside_it(tmp_path, monkeypatch):
    monkeypatch.setattr(relay_profiler, "sample", lambda seconds: {"seconds": seconds, "busy_samples": 3,
                                                                    "thread_samples": 5, "self": [["a.py:1:f", 3]],
                                                                    "cumulative": []})
    lines: list[str] = []
    stale = tmp_path / relay_profiler.REQUEST_FILENAME
    stale.write_text("{}", encoding="utf-8")
    os.utime(stale, (1000, 1000))
    requests = relay_profiler.ProfileRequests(tmp_path, log=lines.append)
    assert requests.check() is False                                   # left from before the start: not run
    stale.unlink()
    assert requests.check() is False                                   # no request: nothing, one stat
    (tmp_path / relay_profiler.REQUEST_FILENAME).write_text(json.dumps({"seconds": 9999}), encoding="utf-8")
    os.utime(tmp_path / relay_profiler.REQUEST_FILENAME, (2000, 2000))
    assert requests.check() is True
    requests._thread.join(2)
    result = json.loads((tmp_path / relay_profiler.RESULT_FILENAME).read_text(encoding="utf-8"))
    assert result["seconds"] == relay_profiler.MAX_SECONDS                # capped
    assert result["requested_mtime"] == (tmp_path / relay_profiler.REQUEST_FILENAME).stat().st_mtime
    assert requests.check() is False                                   # the same request is not run twice
    assert any("outcome=done" in line and "a.py:1:f=3" in line for line in lines)


def test_the_real_sampler_sees_a_busy_thread(tmp_path):
    stop = threading.Event()

    def spin():
        while not stop.is_set():
            sum(range(2000))

    worker = threading.Thread(target=spin, daemon=True)
    worker.start()
    try:
        result = relay_profiler.sample(0.3, interval=0.005)
    finally:
        stop.set()
        worker.join(1)
    names = [name for name, _ in result["cumulative"]]
    assert any(name.endswith(":spin") for name in names), names


def test_the_command_writes_the_request_and_returns_the_matching_result(tmp_path, monkeypatch):
    from project_board.client import cli

    config = tmp_path / "relay.json"
    config.write_text("{}", encoding="utf-8")
    monkeypatch.setattr(cli, "resolve_host_config_path", lambda value, profile=None: config)

    def answer(_seconds):
        requested = (tmp_path / relay_profiler.REQUEST_FILENAME).stat().st_mtime
        (tmp_path / relay_profiler.RESULT_FILENAME).write_text(json.dumps(
            {"requested_mtime": requested, "busy_samples": 7, "thread_samples": 9,
             "self": [["b.py:2:g", 7]], "cumulative": [["b.py:2:g", 7]]}), encoding="utf-8")

    args = SimpleNamespace(config=None, kdcube_profile=None, seconds=5)
    result = cli._relay_profile_command(args, wait=answer)
    assert result["state"] == "done" and result["self"] == [["b.py:2:g", 7]]
    request = json.loads((tmp_path / relay_profiler.REQUEST_FILENAME).read_text(encoding="utf-8"))
    assert request["seconds"] == 5
