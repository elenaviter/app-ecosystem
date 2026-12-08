"""W1226: each heartbeat carries the agent's work measures, taken on its machine by project-board-client.

The operator, 8 Dec 2026 about 02:30Z: "also if this goes to board client now. make it an analytics module in go
please". The relay runs ``project-board-client analytics work-measures`` at most once per interval per session, on
its own thread, within a budget, and a beat carries the last answer: numbers only, never text.
"""

from __future__ import annotations

import asyncio
import datetime as dt
import json
import logging
import subprocess
from pathlib import Path
from types import SimpleNamespace

import pytest

from project_board.client import relay, work_measures as wm
from test_attendance_materializes_project import Board, _fresh_host

NOW = dt.datetime(2026, 12, 8, 14, 7, tzinfo=dt.timezone.utc)
ANSWER = {"typed_minutes": {"2026-12-08T13": [2, 9]}, "tokens": {"2026-12-08T13": {"claude-opus-5-5": [1, 2, 3, 4, 5]}},
          "merged": [{"commit": "a" * 40, "at": "2026-12-08T08:00:00Z", "lines": 15, "files": 2}],
          "measured_at": "2026-12-08T14:07:00Z"}


class Clock:
    def __init__(self) -> None:
        self.now = 1000.0

    def __call__(self) -> float:
        return self.now


def _done(stdout: bytes, code: int = 0):
    return SimpleNamespace(returncode=code, stdout=stdout, stderr=b"")


def test_the_program_is_asked_for_this_session_with_its_transcripts_the_projects_clones_and_time(tmp_path):
    transcript = tmp_path / "s1.jsonl"
    transcript.write_text("{}\n")
    clone = tmp_path / "apps"
    clone.mkdir()
    seen = {}

    def run(argv, **kwargs):
        seen["argv"], seen["kwargs"] = argv, kwargs
        return _done(json.dumps({"ok": True, "work_measures": ANSWER, "problems": []}).encode())

    value = wm.measure("claude-code", "s1", repos=(str(clone), str(tmp_path / "not-cloned")), now=NOW, program=lambda: "/bin/pbc",
                       transcripts=lambda kind, session: [transcript, tmp_path / "gone.jsonl"], run=run, timeout=7)
    assert value == ANSWER
    assert seen["argv"] == ["/bin/pbc", "analytics", "work-measures", "--runtime-kind", "claude-code", "--session", "s1",
                            "--now", "2026-12-08T14:07:00Z", "--transcript", str(transcript), "--repo", str(clone)]
    assert seen["kwargs"]["timeout"] == 7 and seen["kwargs"]["stdin"] == subprocess.DEVNULL


@pytest.mark.parametrize("outcome, code", [
    (lambda *a, **k: _done(b'{"ok": false, "error": {"code": "x"}}', 1), "work_measures_program_refused"),
    (lambda *a, **k: _done(b"not json"), "work_measures_answer_invalid"),
    (lambda *a, **k: _done(b" " * (wm.MAX_ANSWER_BYTES + 1)), "work_measures_too_large"),
    ("timeout", "work_measures_slow"),
    ("oserror", "work_measures_program_unrunnable"),
])
def test_each_failure_has_its_code(outcome, code):
    def run(argv, **kwargs):
        if outcome == "timeout":
            raise subprocess.TimeoutExpired(argv, 1)
        if outcome == "oserror":
            raise PermissionError("no")
        return outcome(argv, **kwargs)

    with pytest.raises(wm.Unmeasured) as raised:
        wm.measure("claude-code", "s1", repos=(str(Path.cwd()),), now=NOW, program=lambda: "/bin/pbc",
                   transcripts=lambda kind, session: [], run=run)
    assert raised.value.code == code


def test_a_machine_without_the_program_or_anything_to_read_measures_nothing():
    with pytest.raises(wm.Unmeasured) as raised:
        wm.measure("claude-code", "s1", repos=(), now=NOW, program=lambda: "/bin/pbc",
                   transcripts=lambda kind, session: [])
    assert raised.value.code == "work_measures_nothing_to_read"

    def missing():
        raise wm.Unmeasured("work_measures_program_missing")

    with pytest.raises(wm.Unmeasured) as raised:
        wm.measure("claude-code", "s1", repos=(str(Path.cwd()),), now=NOW, program=missing,
                   transcripts=lambda kind, session: [])
    assert raised.value.code == "work_measures_program_missing"


def test_a_rebuilt_adapter_every_poll_measures_once_per_interval_and_each_beat_carries_the_last_answer(tmp_path):
    host, identity, field, config = _fresh_host(tmp_path)
    clock = Clock()
    calls = []

    def measure_with(runtime_kind, session_id, *, repos, now, timeout):
        calls.append((runtime_kind, session_id, repos))
        return dict(ANSWER)

    measures = wm.WorkMeasures(measure_with=measure_with, clock=clock, now=lambda: NOW)
    board = Board(identity.worker_name)

    async def polls():
        for _ in range(4):
            adapter = relay.ProblemBoardHostRelayAdapter(
                config=config, field=field, client=board, monotonic=clock, work_measures=measures)
            await adapter.poll_attendances_once()
            for _ in range(5):
                await asyncio.sleep(0)
            clock.now += 120

    asyncio.run(polls())

    assert len(calls) == 2, "four polls over 480 s: one measure at the start, one after 300 s"
    assert calls[0] == (config.runtime_kind, config.runtime_session_id,
                        tuple(str(Path(root).expanduser()) for _, root in config.source_repositories))
    beats = [c["payload"] for c in board.calls if c["action"] == "worker.heartbeat" and "work_measures" in c["payload"]]
    assert beats and beats[-1]["work_measures"] == ANSWER


def test_a_failure_sends_nothing_is_logged_once_and_the_next_measure_recovers(caplog):
    clock = Clock()
    answers = [wm.Unmeasured("work_measures_slow"), wm.Unmeasured("work_measures_slow"), dict(ANSWER)]

    def measure_with(*args, **kwargs):
        answer = answers.pop(0)
        if isinstance(answer, Exception):
            raise answer
        return answer

    measures = wm.WorkMeasures(measure_with=measure_with, clock=clock, now=lambda: NOW)

    async def run():
        for _ in range(3):
            await measures.schedule("claude-code", "s2", worker_name="w2")
            if measures.last("claude-code", "s2") is None:
                clock.now += 301

    with caplog.at_level(logging.INFO, logger="project_board.client.work_measures"):
        asyncio.run(run())
    assert measures.last("claude-code", "s2") == ANSWER
    codes = [r.getMessage() for r in caplog.records]
    assert sum("code=work_measures_slow" in m for m in codes) == 1
    assert sum("code=work_measures_measured" in m for m in codes) == 1


def test_the_heartbeat_accepts_the_field():
    from project_board.contract.operation_shapes import _ACCEPTED_UNDESCRIBED_FIELDS

    assert "work_measures" in _ACCEPTED_UNDESCRIBED_FIELDS["worker.heartbeat"]


def test_the_session_transcripts_are_the_console_counters_own(tmp_path):
    from project_board.client import console_counts

    folder = tmp_path / ".claude" / "projects" / "-w-agent"
    folder.mkdir(parents=True)
    (folder / "s9.jsonl").write_text("{}\n")
    assert console_counts.transcripts_of("claude-code", "s9", home=tmp_path) == [folder / "s9.jsonl"]
    assert console_counts.transcripts_of("claude-code", "../x", home=tmp_path) == []
