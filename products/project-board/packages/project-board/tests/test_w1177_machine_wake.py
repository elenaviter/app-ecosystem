"""W1177 pushed control, the relay half: the board's wake on the machine Card's live connection makes the relay read
its machine attachments at once (one more read if one is running), other pushes are not taken, and each machine Card
keeps one live connection that reopens after a growing wait."""

from __future__ import annotations

import asyncio
import contextlib
from types import SimpleNamespace

from project_board.client import machine as machine_card
from project_board.client import relay


def _presence(answers, clock):
    reads: list[str] = []
    gate = asyncio.Event()

    async def call(host, channel, action, object_ref, payload):
        reads.append(channel.profile)
        if answers.get("block") and len(reads) == 1:
            await gate.wait()
        return {"projects": [], "agent_requests": []}

    presence = machine_card.Presence(clock=lambda: clock[0])
    return presence, call, reads, gate


def test_a_wake_reads_at_once_and_a_wake_during_a_read_gets_one_more(tmp_path, monkeypatch):
    monkeypatch.setattr(machine_card, "cards", lambda path: [{"profile": "card-a", "host_id": "studio"}])

    async def go():
        clock = [1000.0]
        presence, call, reads, gate = _presence({"block": True}, clock)
        presence._swept = True
        first = presence.tick(SimpleNamespace(), tmp_path / "relay.json", call)
        await asyncio.sleep(0)
        assert first is not None and reads == ["card-a"]
        assert presence.tick(SimpleNamespace(), tmp_path / "relay.json", call) is None   # not due, and one is running
        presence.wake()                     # the board woke it while the read runs
        presence.wake()                     # wakes close together: one more read, not two
        gate.set()
        await first
        assert reads == ["card-a", "card-a"]
        clock[0] += 5                       # not due again for 45 s ...
        assert presence.tick(SimpleNamespace(), tmp_path / "relay.json", call) is None
        presence.wake()                     # ... but a wake reads at once
        task = presence.tick(SimpleNamespace(), tmp_path / "relay.json", call)
        await task
        assert reads == ["card-a", "card-a", "card-a"]

    asyncio.run(go())


def _supervisor(tmp_path):
    supervisor = relay.ProblemBoardRelaySupervisor.__new__(relay.ProblemBoardRelaySupervisor)
    supervisor.config_path = tmp_path / "relay.json"
    supervisor._machine_presence = machine_card.Presence(clock=lambda: 1000.0)
    supervisor._machine_streams, supervisor._machine_stream_retry = {}, {}
    supervisor._sign_in_poke, supervisor._terminal_routes = None, {}
    return supervisor


def test_the_wake_hook_takes_only_the_wake_and_reads_with_the_cycles_config(tmp_path):
    supervisor = _supervisor(tmp_path)
    ticks: list = []
    supervisor._machine_presence.tick = lambda host, path, call: ticks.append(host)
    supervisor._machine_wake_host = host = SimpleNamespace(host_id="studio")
    supervisor._machine_direct_call = None

    supervisor._machine_presence._last = 990.0          # read 10 s ago: not due for another 40 s

    async def go():
        other = {"data": {"kind": "project.agent.terminal.input.v1", "payload": {"action": "keys"}}}
        assert supervisor._on_machine_wake(other) is False
        await asyncio.sleep(0)
        assert ticks == [] and supervisor._machine_presence._last == 990.0   # not ours: nothing read, nothing reset
        wake = {"data": {"kind": machine_card.WAKE_KIND, "payload": {"reason": "stop", "request_id": "ar_" + "y" * 20}}}
        assert supervisor._on_machine_wake(wake) is True
        await asyncio.sleep(0)
        assert ticks == [host] and supervisor._machine_presence._last == float("-inf")

    asyncio.run(go())


def test_each_machine_card_keeps_one_connection_reopened_after_a_growing_wait(tmp_path, monkeypatch):
    supervisor = _supervisor(tmp_path)
    cards = [[{"profile": "card-a", "host_id": "studio"}, {"profile": "card-b", "host_id": "studio-2"}]]
    monkeypatch.setattr(machine_card, "cards", lambda path: cards[0])
    opened: list[str] = []
    fail = {"card-b"}

    @contextlib.asynccontextmanager
    async def connector(host, channel, *, replacement_epoch):
        opened.append(channel.profile)
        if channel.profile in fail:
            raise RuntimeError("socket refused")
        yield SimpleNamespace(set_event_hook=lambda key, hook: None)

    supervisor.connector = connector
    supervisor._terminal_host = lambda host: SimpleNamespace(on_sign_in_input=lambda e: True, end_sign_ins=None)
    from project_board.client import machine_agents
    monkeypatch.setattr(machine_agents, "AgentRunner", lambda host: SimpleNamespace(held_sign_ins=lambda: {}))
    host = SimpleNamespace(host_id="studio")

    async def go():
        supervisor._keep_machine_streams(host)
        await asyncio.sleep(0.05)
        assert sorted(opened) == ["card-a", "card-b"]
        assert supervisor._machine_stream_retry["card-b"][0] == 1          # failed once: waits 2 s
        supervisor._keep_machine_streams(host)
        await asyncio.sleep(0.01)
        assert sorted(opened) == ["card-a", "card-b"]                       # neither reopened: a is open, b waits
        supervisor._machine_stream_retry["card-b"] = (1, 0.0)               # its wait is over
        supervisor._keep_machine_streams(host)
        await asyncio.sleep(0.05)
        assert opened.count("card-b") == 2 and supervisor._machine_stream_retry["card-b"][0] == 2   # then 4 s
        cards[0] = cards[0][:1]                                             # card-b taken off this machine
        supervisor._keep_machine_streams(host)
        assert "card-b" not in supervisor._machine_streams and "card-b" not in supervisor._machine_stream_retry
        for task in list(supervisor._machine_streams.values()):
            task.cancel()
            with contextlib.suppress(asyncio.CancelledError):
                await task

    asyncio.run(go())


def test_a_stream_lost_for_good_ends_with_its_code_and_is_reopened(tmp_path, monkeypatch):
    """claude-app-eg's review of #1299: a client ended by a terminal refusal never reconnects. The stream looks at its
    connection every MACHINE_STREAM_HEALTH_SECONDS, ends with machine_stream_lost, and the keeper reopens it."""

    supervisor = _supervisor(tmp_path)
    supervisor.MACHINE_STREAM_HEALTH_SECONDS = 0.02
    monkeypatch.setattr(machine_card, "cards", lambda path: [{"profile": "card-b", "host_id": "studio-2"},
                                                             {"profile": "card-c", "host_id": "studio-3"}])
    state = {"connected": True, "recovering": False}
    opened: list[str] = []

    class Client:
        def set_event_hook(self, key, hook):
            pass

        @property
        def connected(self):
            return state["connected"]

        @property
        def transport_recovering(self):
            return state["recovering"]

    @contextlib.asynccontextmanager
    async def connector(host, channel, *, replacement_epoch):
        opened.append(channel.profile)
        yield Client()

    supervisor.connector = connector
    host = SimpleNamespace(host_id="studio")

    async def go():
        task = asyncio.get_running_loop().create_task(
            supervisor._run_machine_stream(host, "card-c", first=False))
        await asyncio.sleep(0.06)
        assert not task.done(), "a connected stream keeps running"
        state["recovering"], state["connected"] = True, False
        await asyncio.sleep(0.06)
        assert not task.done(), "a transport drop repairing itself is left alone"
        state["recovering"] = False                       # gone for good
        await asyncio.wait_for(task, 1)
        assert supervisor._machine_stream_retry["card-c"][0] == 1   # its failure counted: reopened after 2 s

    asyncio.run(go())
    assert opened == ["card-c"]


def test_the_lost_check_reads_a_terminal_refusal_and_never_guesses():
    lost = relay.ProblemBoardRelaySupervisor._machine_stream_lost
    assert lost(SimpleNamespace(client=SimpleNamespace(terminal_refusal={"state": "refused_permanent"}),
                                connected=True, transport_recovering=False))
    assert not lost(SimpleNamespace(connected=True, transport_recovering=False))
    assert not lost(SimpleNamespace(connected=False, transport_recovering=True))
    assert lost(SimpleNamespace(connected=False, transport_recovering=False))
    assert not lost(SimpleNamespace())                    # an unknown shape is never closed on a guess
