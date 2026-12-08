"""W1253: a channel whose agent program is gone publishes that, so the board neither counts the publish as presence
nor shows the agent running.

yaroslav-linux, 8 Dec 2026 about 17:36Z: a relay restart opened the channel of an agent that had quit; the
registration publish refreshed its heartbeat two seconds before the gone check, and the card said Running for three
idle intervals."""
from __future__ import annotations

import asyncio

import pytest

from project_board.client import agent_process, relay


@pytest.mark.parametrize(("answer", "sent"), [(False, {"program_running": False}), (True, {}), (None, {})])
def test_the_publish_says_the_program_is_gone_only_when_it_clearly_is(tmp_path, monkeypatch, answer, sent):
    from test_attendance_materializes_project import _fresh_host

    _host, _identity, field, config = _fresh_host(tmp_path)
    published = []

    class Client:
        async def action(self, *, object_ref, action, payload=None):
            if action == "worker.publish":
                published.append(dict(payload or {}))
            return {"ok": True, "object": {"worker_alias": config.worker_alias}}

    monkeypatch.setattr(agent_process, "program_runs", lambda *args, **kwargs: answer)
    asyncio.run(relay.ProblemBoardHostRelayAdapter(config=config, field=field, client=Client())._publish_worker())  # noqa: SLF001
    [payload] = published
    assert {key: payload[key] for key in ("program_running",) if key in payload} == sent   # unknown sends nothing


def test_a_running_channel_publishes_again_once_when_its_program_goes_gone_and_once_when_it_comes_back(
        tmp_path, monkeypatch):
    from test_attendance_materializes_project import _fresh_host

    _host, _identity, field, config = _fresh_host(tmp_path)
    published = []

    class Client:
        async def action(self, *, object_ref, action, payload=None):
            if action == "worker.publish":
                published.append(dict(payload or {}))
            return {"ok": True, "object": {"worker_alias": config.worker_alias}}

    answer = [True]
    monkeypatch.setattr(agent_process, "program_runs", lambda *args, **kwargs: answer[0])
    monkeypatch.setattr(relay, "_PROGRAM_GONE", {})
    adapter = relay.ProblemBoardHostRelayAdapter(config=config, field=field, client=Client())

    async def cycles():
        await adapter._ensure_registration()      # noqa: SLF001  the connection's first publish
        await adapter._ensure_registration()      # noqa: SLF001  nothing changed: no publish
        answer[0] = False
        adapter._program_gone()                   # noqa: SLF001  the heartbeat gate sees the agent quit
        await adapter._ensure_registration()      # noqa: SLF001  one publish saying so
        await adapter._ensure_registration()      # noqa: SLF001  and only one
        answer[0] = True
        adapter._program_gone()                   # noqa: SLF001  the agent was resumed
        await adapter._ensure_registration()      # noqa: SLF001

    asyncio.run(cycles())
    assert [payload.get("program_running", "running") for payload in published] == ["running", False, "running"]
