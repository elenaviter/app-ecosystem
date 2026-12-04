"""PM Center reads run beside the control loop, a few at a time, each with a deadline (4 Dec 2026).

On the operator's board a burst of clicks queued behind each other ("held" until the previous answer, then
"taken"), so 3 to 5 s reads became 14 to 32 s waits.
"""

from __future__ import annotations

import asyncio
from types import SimpleNamespace

from project_board.client import relay as relay_module
from project_board.client.relay import ProblemBoardHostRelayAdapter


def _adapter(serve, settled):
    adapter = object.__new__(ProblemBoardHostRelayAdapter)
    adapter.config = SimpleNamespace(relay_id="relay-1", worker_name="worker-a", project_id="p1")
    adapter._serve_core_view = serve  # noqa: SLF001

    async def settle(command_ref, *, action, kind, payload):
        settled.append((command_ref, action, payload))

    adapter._settle_leased_control = settle  # noqa: SLF001
    return adapter


def test_reads_overlap_the_loop_does_not_wait_and_at_most_three_run_at_once(monkeypatch):
    running = [0]
    peak = [0]
    settled: list = []

    async def serve(control):
        running[0] += 1
        peak[0] = max(peak[0], running[0])
        await asyncio.sleep(0.2)
        running[0] -= 1
        return True, "answered", ""

    adapter = _adapter(serve, settled)

    async def scenario():
        loop = asyncio.get_running_loop()
        began = loop.time()
        for i in range(6):
            adapter._start_core_view({"payload": {}}, f"cmd-{i}", f"lease-{i}", "core.view")  # noqa: SLF001
        started_all = loop.time() - began
        await adapter._drain_core_views(timeout=5)  # noqa: SLF001
        return started_all, loop.time() - began

    started_all, total = asyncio.run(scenario())
    assert started_all < 0.05, "starting reads never waits for one to finish"
    assert peak[0] == relay_module.CORE_VIEW_CONCURRENCY == 3
    assert 0.35 < total < 0.9, f"six 0.2 s reads, three at a time, take about 0.4 s, not 1.2 s ({total:.2f})"
    assert sorted(c for c, _a, _p in settled) == [f"cmd-{i}" for i in range(6)]
    assert {a for _c, a, _p in settled} == {"control.acknowledge"}


def test_a_read_past_its_deadline_is_told_to_the_board_and_the_control_refused(monkeypatch):
    monkeypatch.setattr(relay_module, "CORE_VIEW_DEADLINE_SECONDS", 0.05)
    settled: list = []
    failed: list = []

    async def serve(control):
        await asyncio.sleep(5)
        return True, "answered", ""

    adapter = _adapter(serve, settled)

    async def core_view_failed(project_ref, request_id, tool, code, reason, step, commit, started):
        failed.append((project_ref, request_id, tool, code, step))
        return False, f"Project Core view failed: {code}", code

    adapter._core_view_failed = core_view_failed  # noqa: SLF001

    async def scenario():
        adapter._start_core_view({"payload": {"request_id": "cv_1", "tool": "knowledge_browse"}},  # noqa: SLF001
                                 "cmd-1", "lease-1", "core.view")
        await adapter._drain_core_views(timeout=2)  # noqa: SLF001

    asyncio.run(scenario())
    assert failed == [("work:project:p1", "cv_1", "knowledge_browse", "core_view_deadline_exceeded", "deadline")]
    [(command, action, payload)] = settled
    assert command == "cmd-1" and action == "control.refuse"
    assert payload["result"] == {"core_view": {"refused": "core_view_deadline_exceeded"}}


def test_a_read_whose_settle_fails_logs_a_code_and_does_not_stop_the_others(caplog):
    settled: list = []

    async def serve(control):
        return True, "answered", ""

    adapter = _adapter(serve, settled)
    calls = [0]

    async def settle(command_ref, *, action, kind, payload):
        calls[0] += 1
        if command_ref == "cmd-0":
            raise RuntimeError("boom")
        settled.append(command_ref)

    adapter._settle_leased_control = settle  # noqa: SLF001

    async def scenario():
        for i in range(2):
            adapter._start_core_view({"payload": {}}, f"cmd-{i}", f"lease-{i}", "core.view")  # noqa: SLF001
        await adapter._drain_core_views(timeout=2)  # noqa: SLF001

    with caplog.at_level("WARNING"):
        asyncio.run(scenario())
    assert settled == ["cmd-1"] and calls[0] == 2
    [line] = [r.getMessage() for r in caplog.records if "core view settle" in r.getMessage()]
    assert "outcome=failed code=RuntimeError lease=lease-0 worker=worker-a" in line and "boom" not in line
