"""W1183, typing echoes fast: the stream sends the agent's output as soon as it arrives, never on a polling tick, and the
pane's foreground check is shared by its views and runs only as often as the pause rule needs.

The operator, 7 Dec 2026 about 17:00Z (relayed by the coordinator): typing lag stops her filming. Her walk measured
input to echo p90 465 ms and max 2654 ms with two views open, while the relay ran at 91-127% CPU: every view woke every
25 ms, and every 250 ms it ran the pane's checks (tmux and ps) before it could send.
"""

from __future__ import annotations

import asyncio
import os
import time

from project_board.client import machine_terminal as mt


def _world(tmp_path):
    from test_w1183_machine_terminal import World

    world = World(tmp_path)
    world.host.host.field_root = str(tmp_path)
    world.tmux.pipe = lambda session_id, command: True
    world.tmux.pane_piped = lambda session_id: False
    checks = {"pane": 0, "in_front": 0}
    pane = world.tmux.pane

    def counted_pane(session_id):
        checks["pane"] += 1
        return pane(session_id)

    def counted_front(session_id, program):
        checks["in_front"] += 1
        return world.front

    world.front = True
    world.tmux.pane = counted_pane
    world.tmux.in_front = counted_front
    sent: list[tuple[float, dict]] = []

    async def route(project_ref, action, payload):
        sent.append((time.monotonic(), dict(payload)))

    world.host.stream_for = lambda name: route if name == "claude-w1183" else None
    return world, checks, sent


def _open(world, terminal_id, seq=1):
    from test_w1183_machine_terminal import push

    world.send(push("open", seq, worker_name="claude-w1183", mode="stream", terminal_id=terminal_id))


def _write(world, data: bytes):
    [shared] = list(world.host._streams.values())
    fd = os.open(shared["output"].path, os.O_WRONLY | os.O_NONBLOCK)
    os.write(fd, data)
    os.close(fd)


def test_output_goes_out_as_soon_as_it_arrives(tmp_path):
    world, _checks, sent = _world(tmp_path)

    async def go():
        _open(world, "term_at_once_one")
        await asyncio.sleep(0.1)
        assert [p["state"] for _, p in sent] == ["screen"]          # the opening screen, at once
        delays = []
        for key in b"abcdefghij":
            key = bytes([key])
            before = len(sent)
            started = time.monotonic()
            _write(world, key)
            for _ in range(200):
                await asyncio.sleep(0.001)
                if len(sent) > before:
                    break
            delays.append(sent[-1][0] - started)
            assert sent[-1][1]["state"] == "output"
            await asyncio.sleep(0.013)                               # off any 25 ms rhythm
        await world.host.aclose()
        return delays

    delays = sorted(asyncio.run(go()))
    # no 25 ms tick (which averaged ~12 ms here): each keystroke's echo leaves within a few milliseconds of the read
    assert delays[len(delays) // 2] < 0.005 and delays[-1] < 0.02, delays


def test_two_views_share_one_pane_check_and_a_burst_costs_at_most_a_few(tmp_path):
    world, checks, sent = _world(tmp_path)

    async def go():
        _open(world, "term_share_one")
        _open(world, "term_share_two")
        await asyncio.sleep(0.1)
        checks["pane"] = checks["in_front"] = 0
        for index in range(60):                                    # 60 echoes in about 600 ms
            _write(world, f"{index}".encode())
            await asyncio.sleep(0.01)
        await asyncio.sleep(0.05)
        await world.host.aclose()

    asyncio.run(go())
    outputs = [p for _, p in sent if p["state"] == "output"]
    assert outputs, "both views received the burst"
    # one check per pane and per STREAM_FRONT_SECONDS, shared by both views (each view checked on its own before: ~6)
    assert checks["in_front"] <= 3 and checks["pane"] <= 3, checks


def test_with_nothing_to_draw_the_pane_is_looked_at_rarely(tmp_path):
    world, checks, _sent = _world(tmp_path)

    async def go():
        _open(world, "term_idle_one")
        await asyncio.sleep(0.1)
        checks["pane"] = checks["in_front"] = 0
        await asyncio.sleep(1.0)                                   # nothing printed for a second
        await world.host.aclose()

    asyncio.run(go())
    assert checks["in_front"] <= 1 and checks["pane"] <= 1, checks   # was 4 a second per view, plus 40 wakes


def test_output_with_the_agent_not_in_front_is_never_sent(tmp_path):
    world, _checks, sent = _world(tmp_path)

    async def go():
        _open(world, "term_front_one")
        await asyncio.sleep(0.1)
        world.front = False                       # a password prompt took the pane's foreground
        await asyncio.sleep(mt.STREAM_FRONT_SECONDS + 0.05)
        _write(world, b"secret-prompt-output")
        await asyncio.sleep(0.1)
        await world.host.aclose()

    asyncio.run(go())
    states = [p["state"] for _, p in sent]
    assert "paused" in states
    assert not any(p.get("state") == "output" for _, p in sent)   # nothing of it left the machine


def test_a_failing_board_is_retried_after_a_backoff_never_in_a_loop(tmp_path):
    """claude-app-eg's review of #1300: a failed send resynced and woke at once, 5,071 sends a second against a 503.
    Every failed send now waits 1 s, doubling, and the screen goes out once the board answers again."""
    from project_board.contract.errors import DomainError

    world, _checks, sent = _world(tmp_path)
    tries: list[float] = []
    failing = [True]

    async def route(project_ref, action, payload):
        tries.append(time.monotonic())
        if failing[0]:
            raise DomainError("work_board_unavailable", "The board is restarting.", status=503)
        sent.append((time.monotonic(), dict(payload)))

    world.host.stream_for = lambda name: route if name == "claude-w1183" else None

    async def go():
        _open(world, "term_backoff_one")
        await asyncio.sleep(1.0)
        during = len(tries)
        for key in b"xyz":                      # typing while the board is down wakes nothing extra
            _write(world, bytes([key]))
            await asyncio.sleep(0.05)
        failing[0] = False                      # the board answers again
        await asyncio.sleep(2.5)
        await world.host.aclose()
        return during

    during = asyncio.run(go())
    assert during <= 3, tries                   # first try, then 1 s later (main: 37 a second; before this fix 5,071)
    assert len(tries) <= 6
    assert [p["state"] for _, p in sent][:1] == ["screen"]   # back: a full screen first
