"""W1313: a message the board never answers holds a terminal for at most SEND_SECONDS, never the Data Bus's 60 s.

9 Dec 2026, dev-main: during each board reload one stream message got no outcome, and the terminal's history asks
and keys waited behind it for 60 s. The operator: "now it says every time it cannot read. while i wrote this i get
back couple of times and scroleld noramlly"."""

from __future__ import annotations

import asyncio

from project_board.client import machine_terminal as mt


def _streaming_history_world(tmp_path):
    from test_w1183_machine_terminal import HistoryTmux, World

    world = World(tmp_path)
    world.tmux = HistoryTmux()
    world.host.tmux = world.tmux
    world.host.host.field_root = str(tmp_path)
    world.tmux.pipe = lambda session_id, command: True
    world.tmux.pane_piped = lambda session_id: False
    world.tmux.in_front = lambda session_id, program: True
    return world


def test_a_stream_message_the_board_never_answers_does_not_hold_history_or_keys(tmp_path, monkeypatch):
    from test_w1183_machine_terminal import push, run, settle

    monkeypatch.setattr(mt, "SEND_SECONDS", 0.1)
    world = _streaming_history_world(tmp_path)
    tries = []

    async def lost(project_ref, action, payload):
        tries.append(payload["state"])
        await asyncio.Event().wait()          # in flight while the board reloads: no outcome, ever

    world.host.stream_for = lambda name: lost

    async def go():
        world.send(push("open", 1, worker_name="claude-w1183", mode="stream"))
        await settle(0.05)
        world.send(push("history", 2, before=0, count=100))
        world.send(push("keys", 3, text="b"))
        await settle(0.4)
        answers = [p for p in world.published if p["state"] == "history"]
        assert len(answers) == 1 and answers[0]["count"] == 100, "history answered once the lost message gave up"
        assert ("text", "b") in world.tmux.sent, world.tmux.sent
        await world.host.aclose()

    run(go())
    assert tries and tries[0] == "screen"
    assert len(tries) <= 2, "backing off after the lost message, not one try per tick"


def test_a_history_answer_the_board_never_takes_returns_its_code_in_time(tmp_path, monkeypatch):
    from test_w1183_machine_terminal import World, run

    monkeypatch.setattr(mt, "SEND_SECONDS", 0.05)
    world = World(tmp_path)

    async def lost(project_ref, action, payload):
        await asyncio.Event().wait()

    world.host.publish_for = lambda name: lost

    async def go():
        loop = asyncio.get_running_loop()
        started = loop.time()
        code = await world.host._send("claude-w1183", "work:project:p1", {"terminal_id": "t", "state": "history"})
        return code, loop.time() - started

    code, took = run(go())
    assert code == "work_agent_terminal_send_timeout"
    assert took < 1.0
