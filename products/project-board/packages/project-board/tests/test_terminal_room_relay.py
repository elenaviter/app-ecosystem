"""An agent terminal's keys and screen over a Data Bus room between the page and this relay.

The board opens the room and names it in its open push (``room: {room_id, generation}``, never the token). The relay
joins it as the card member with the agent's live client, sends the screen's pieces over it, and types the page's
keys in the room's own order (``n``). A terminal the board gave a room never sends its screen the board's way: a piece
the room doesn't carry is dropped, and the next join sends a whole screen."""

from __future__ import annotations

import asyncio
import base64
import inspect
import logging

import pytest

from project_board.client import machine_terminal as mt
from project_board.client.relay import ProblemBoardHostRelayAdapter
from project_board.client.terminal_stream import TAIL_QUIET_SECONDS

ROOM = {"room_id": "a" * 32, "generation": 1}
NEW_ROOM = {"room_id": "b" * 32, "generation": 1}


class RoomClient:
    def __init__(self, join=None, send=None):
        self.join_answer = join or {"ok": True, "role": "card", "generation": 1}
        self.send_answer = send or {"ok": True}
        self.joined: list[str] = []
        self.sent: list[tuple[str, dict, int | None]] = []
        self.hooks: dict = {}
        self.snapshots: list[tuple[str, str, int | None, dict]] = []

    def set_room_hook(self, key, hook):
        self.hooks[key] = hook

    async def room_join(self, room_id):
        self.joined.append(room_id)
        return dict(self.join_answer)

    async def room_send(self, room_id, data, *, n=None, snapshot_member=None, snapshot_generation=None):
        self.sent.append((room_id, dict(data), n))
        if snapshot_member is not None:
            self.snapshots.append((snapshot_member, snapshot_generation, n, dict(data)))
        return dict(self.send_answer)

    def hear(self, kind, data):
        self.hooks[mt.ROOM_HOOK_KEY](kind, data)

    def pieces(self):
        return [data for _, data, _ in self.sent if data.get("t") == "piece"]


def _world(tmp_path, client):
    from test_w1313_terminal_send_bound import _streaming_history_world

    world = _streaming_history_world(tmp_path)
    world.board: list[dict] = []

    async def board(project_ref, action, payload):
        world.board.append(dict(payload))

    world.host.stream_for = lambda name: board
    world.asked: list[tuple[str, str]] = []

    def room_for(name, project):
        world.asked.append((name, project))
        return client

    world.host.room_for = room_for
    return world


def _key(n, text, terminal_id=None, member=None, generation="g1"):
    from test_w1183_machine_terminal import TID

    message = {"room_id": ROOM["room_id"], "generation": 1, "from": "page", "n": n,
               "data": {"t": "input", "terminal_id": terminal_id or TID, "n": n, "kind": "keys", "text": text}}
    if member:   # a room open to the owner's browsers: the platform names the sending member on every message
        message.update(member_id=member, member_generation=generation)
    return message


def test_it_joins_the_offered_room_and_the_screen_goes_over_it_not_the_board(tmp_path):
    from test_w1183_machine_terminal import TID, push, run, settle

    client = RoomClient()
    world = _world(tmp_path, client)

    async def go():
        world.send(push("open", 1, worker_name="agent-a", mode="stream", room=ROOM))
        await settle(0.2)
        assert client.joined == [ROOM["room_id"]]
        assert world.asked[0] == ("agent-a", "work:project:p1")
        pieces = client.pieces()
        assert pieces and pieces[0]["state"] == "screen" and pieces[0]["terminal_id"] == TID
        assert base64.b64decode(pieces[0]["data"]) and pieces[0]["stream"] == world.host.terminals[TID].stream_id
        assert [n for _, data, n in client.sent if data.get("t") == "piece"] == list(range(1, len(pieces) + 1))
        assert not [p for p in world.board if p.get("state") in {"screen", "output"}], "nothing the board's way"
        await world.host.aclose()

    run(go())


def test_keys_are_typed_in_the_rooms_order_once_and_never_logged(tmp_path, caplog):
    from test_w1183_machine_terminal import TYPED_SECRET, push, run, settle

    caplog.set_level(logging.INFO, logger=mt.logger.name)
    client = RoomClient()
    world = _world(tmp_path, client)

    async def go():
        world.send(push("open", 1, worker_name="agent-a", mode="stream", room=ROOM))
        await settle(0.1)
        client.hear("message", _key(2, "b"))
        client.hear("message", _key(1, TYPED_SECRET))
        client.hear("message", _key(1, "again"))                       # a repeat (a resend that crossed the key)
        client.hear("message", _key(3, "x", terminal_id="term_otherterminal1"))   # another terminal: refused
        await settle(0.1)
        typed = [text for kind, text in world.tmux.sent if kind == "text"]
        assert typed == [TYPED_SECRET, "b"], typed
        await world.host.aclose()

    run(go())
    assert TYPED_SECRET not in caplog.text and "work_agent_terminal_wrong_room" in caplog.text


def test_a_missing_key_is_asked_for_once_then_skipped(tmp_path, monkeypatch, caplog):
    from test_w1183_machine_terminal import push, run, settle

    monkeypatch.setattr(mt, "GAP_SECONDS", 0.05)
    caplog.set_level(logging.INFO, logger=mt.logger.name)
    client = RoomClient()
    world = _world(tmp_path, client)

    async def go():
        world.send(push("open", 1, worker_name="agent-a", mode="stream", room=ROOM))
        await settle(0.1)
        client.hear("message", _key(2, "late"))
        await settle(0.08)
        nacks = [data for _, data, _ in client.sent if data.get("t") == "nack"]
        assert nacks and nacks[0]["n"] == 1
        assert ("text", "late") not in world.tmux.sent
        await settle(0.15)
        assert ("text", "late") in world.tmux.sent
        assert len([data for _, data, _ in client.sent if data.get("t") == "nack"]) == 1, "asked for once"
        await world.host.aclose()

    run(go())
    assert "work_agent_terminal_keys_out_of_order" in caplog.text


def test_a_refused_join_sends_nothing_the_boards_way_and_the_next_offer_joins_with_a_whole_screen(tmp_path, caplog):
    from test_w1183_machine_terminal import TID, push, run, settle

    caplog.set_level(logging.INFO, logger=mt.logger.name)
    client = RoomClient(join={"ok": False, "error": "room_member_mismatch"})
    world = _world(tmp_path, client)

    async def go():
        world.send(push("open", 1, worker_name="agent-a", mode="stream", room=ROOM))
        await settle(0.2)
        assert client.joined and not client.pieces()
        assert not [p for p in world.board if p.get("state") in {"screen", "output"}], "nothing the board's way"
        terminal = world.host.terminals[TID]
        assert not terminal.room_joined and terminal.room_lane
        client.join_answer = {"ok": True, "role": "card", "generation": 1}
        world.send(push("open", 1, worker_name="agent-a", mode="stream", room=ROOM))   # the renewal
        await settle(0.2)
        assert terminal.room_joined and client.pieces()[0]["state"] == "screen", "a whole screen first"
        assert not [p for p in world.board if p.get("state") in {"screen", "output"}]
        await world.host.aclose()

    run(go())
    assert "terminal_room_member_mismatch" in caplog.text


def test_a_piece_the_room_refuses_is_dropped_and_a_gone_room_sends_nothing_the_boards_way(tmp_path):
    from test_w1183_machine_terminal import TID, push, run, settle

    client = RoomClient(send={"ok": False, "error": "room_peer_absent"})
    world = _world(tmp_path, client)

    async def go():
        world.send(push("open", 1, worker_name="agent-a", mode="stream", room=ROOM))
        await settle(0.2)
        terminal = world.host.terminals[TID]
        assert client.pieces() and not [p for p in world.board if p.get("state") in {"screen", "output"}]
        assert terminal.room_joined, "the page is reconnecting: the room stays"
        client.send_answer = {"ok": False, "error": "room_not_joined"}     # another terminal took the socket's room
        terminal.chunks.resync()
        await settle(0.2)
        assert not terminal.room_joined and terminal.room_id == "" and terminal.room_lane
        sent = len(client.sent)
        terminal.chunks.resync()
        await settle(0.2)
        assert len(client.sent) == sent, "no room: nothing is tried until the board offers one"
        assert not [p for p in world.board if p.get("state") in {"screen", "output"}], "nothing the board's way"
        await world.host.aclose()

    run(go())


def test_a_renewal_keeps_the_room_replaces_it_or_ends_it_and_the_platform_closing_it_is_heard(tmp_path):
    from test_w1183_machine_terminal import TID, push, run, settle

    client = RoomClient()
    world = _world(tmp_path, client)

    async def go():
        world.send(push("open", 1, worker_name="agent-a", mode="stream", room=ROOM))
        await settle(0.1)
        world.send(push("open", 1, worker_name="agent-a", mode="stream", room=ROOM))
        await settle(0.05)
        assert client.joined == [ROOM["room_id"]], "the same room is not joined twice"
        world.send(push("open", 1, worker_name="agent-a", mode="stream", room=NEW_ROOM))
        await settle(0.1)
        assert client.joined == [ROOM["room_id"], NEW_ROOM["room_id"]]
        terminal = world.host.terminals[TID]
        assert terminal.room_id == NEW_ROOM["room_id"] and terminal.room_joined
        client.hear("closed", {"room_id": ROOM["room_id"], "code": "room_closed"})    # the old one: ignored
        assert terminal.room_joined
        client.hear("closed", {"room_id": NEW_ROOM["room_id"], "code": "room_revoked"})
        assert not terminal.room_joined and terminal.room_id == ""
        world.send(push("open", 1, worker_name="agent-a", mode="stream", room=ROOM))
        await settle(0.1)
        world.send(push("open", 1, worker_name="agent-a", mode="stream"))
        await settle(0.05)
        assert terminal.room_id == "" and not terminal.room_joined, "no room in the renewal: today's path"
        assert not terminal.room_lane, "the board's own choice, not a fallback"
        await world.host.aclose()

    run(go())


def test_a_resync_from_the_page_sends_a_whole_screen_over_the_room(tmp_path):
    from test_w1183_machine_terminal import TID, push, run, settle

    client = RoomClient()
    world = _world(tmp_path, client)

    async def go():
        world.send(push("open", 1, worker_name="agent-a", mode="stream", room=ROOM))
        await settle(0.15)
        before = len([p for p in client.pieces() if p["state"] == "screen"])
        client.hear("message", {"room_id": ROOM["room_id"], "from": "page",
                                "data": {"t": "resync", "terminal_id": TID}})
        await settle(0.15)
        assert len([p for p in client.pieces() if p["state"] == "screen"]) > before
        await world.host.aclose()

    run(go())


def test_a_malformed_room_offer_is_no_room_and_the_terminal_still_opens(tmp_path):
    from test_w1183_machine_terminal import TID, push, run, settle

    client = RoomClient()
    world = _world(tmp_path, client)

    async def go():
        world.send(push("open", 1, worker_name="agent-a", mode="stream",
                        room={"room_id": "../x", "generation": True}))
        await settle(0.15)
        assert TID in world.host.terminals and not client.joined
        assert [p for p in world.board if p.get("state") == "screen"]
        await world.host.aclose()

    run(go())


def test_the_relay_publishes_the_terminal_room_capability():
    assert mt.TERMINAL_ROOM_CAPABILITY == "terminal-room"     # what the board's terminal_room.py reads
    assert "TERMINAL_ROOM_CAPABILITY" in inspect.getsource(ProblemBoardHostRelayAdapter._publish_worker)


def test_a_second_terminal_for_a_session_already_shown_is_refused_and_the_first_keeps_its_stream(tmp_path):
    """One agent session, one terminal, one capture: every view of it is the browser's. A second terminal id for the same
    session (a race, or a bug) is refused with its code; the open one is never ended or copied for it."""
    from test_w1183_machine_terminal import TID, push, run, settle

    client = RoomClient()
    world = _world(tmp_path, client)

    async def go():
        world.send(push("open", 1, worker_name="agent-a", mode="stream", room=ROOM))
        await settle(0.2)
        first = world.host.terminals[TID]
        other = push("open", 1, worker_name="agent-a", mode="stream", room=NEW_ROOM)
        other["data"]["payload"]["terminal_id"] = "term_zzzzzzzzzzzz"
        world.send(other)
        await settle(0.2)
        assert "term_zzzzzzzzzzzz" not in world.host.terminals
        refused = [p.get("code") for p in world.published if p.get("state") == "refused"]
        assert refused == ["work_agent_terminal_already_open"]
        assert world.host.terminals[TID] is first and first.room_joined and client.joined == [ROOM["room_id"]]
        sent = len(client.pieces())
        first.chunks.resync()
        await settle(0.2)
        assert len(client.pieces()) > sent, "the first terminal still streams"
        await world.host.aclose()

    run(go())


def test_each_browser_that_asks_gets_its_own_whole_screen_at_its_own_n_and_the_nack_carries_n(tmp_path, monkeypatch):
    """In a room open to the owner's browsers (kdcube data_bus rooms), a browser's member becomes ready only after a whole
    screen addressed to it (snapshot_member and snapshot_generation, at its n): each asking browser gets one copy, the
    others none; every Card send, a nack too, carries its n."""
    from test_w1183_machine_terminal import TID, push, run, settle

    monkeypatch.setattr(mt, "GAP_SECONDS", 0.05)
    client = RoomClient()
    world = _world(tmp_path, client)

    def ask(member, generation):
        return {"room_id": ROOM["room_id"], "generation": 1, "from": "page", "member_id": member,
                "member_generation": generation, "owner_client_control": "snapshot_request",
                "data": {"t": "resync", "terminal_id": TID}}

    async def go():
        world.send(push("open", 1, worker_name="agent-a", mode="stream", room=ROOM))
        await settle(0.15)
        client.hear("message", ask("m-laptop", "g1"))
        client.hear("message", ask("m-phone", "g7"))
        await settle(0.15)
        targeted = [(member, generation) for member, generation, _, data in client.snapshots]
        assert sorted(targeted) == [("m-laptop", "g1"), ("m-phone", "g7")], targeted
        assert all(data["state"] == "screen" and data["terminal_id"] == TID for *_, data in client.snapshots)
        ns = [n for _, _, n, _ in client.snapshots]
        assert len(set(ns)) == 2 and all(isinstance(n, int) for n in ns)
        later = [n for _, data, n in client.sent if data.get("t") == "piece"]
        assert later == sorted(later), "one n per Card send, increasing"
        client.hear("message", _key(2, "late", member="m-laptop"))
        await settle(0.08)
        nacks = [(data, n) for _, data, n in client.sent if data.get("t") == "nack"]
        assert nacks and nacks[0][0]["n"] == 1 and nacks[0][0]["member_id"] == "m-laptop"
        assert isinstance(nacks[0][1], int) and nacks[0][1] > max(ns)
        await world.host.aclose()

    run(go())


def test_each_browser_numbers_its_own_keys_and_a_new_generation_starts_again(tmp_path):
    """Keys from any window arrive: two browsers each send n=1, 2 and all four are typed once; a browser's new leader tab
    (a new member generation) numbers from 1 again and is typed, never dropped as a repeat."""
    from test_w1183_machine_terminal import push, run, settle

    client = RoomClient()
    world = _world(tmp_path, client)

    async def go():
        world.send(push("open", 1, worker_name="agent-a", mode="stream", room=ROOM))
        await settle(0.1)
        client.hear("message", _key(1, "a1", member="m-laptop"))
        client.hear("message", _key(1, "b1", member="m-phone"))
        client.hear("message", _key(2, "b2", member="m-phone"))
        client.hear("message", _key(2, "a2", member="m-laptop"))
        client.hear("message", _key(2, "a2", member="m-laptop"))            # a repeat of the laptop's 2
        client.hear("message", _key(1, "new-tab", member="m-laptop", generation="g2"))
        await settle(0.1)
        typed = [text for kind, text in world.tmux.sent if kind == "text"]
        assert typed == ["a1", "b1", "b2", "a2", "new-tab"], typed
        await world.host.aclose()

    run(go())


def test_a_screen_one_browser_asks_for_takes_no_shared_seq_and_drops_nothing_the_others_wait_for():
    """The browsers already drawing see one contiguous stream across a later browser's targeted screen; what waited went
    to everyone first, and the targeted screen sits at the shared seq, so the late browser's next piece is seq + 1."""
    from project_board.client.terminal_stream import ChunkQueue

    sent: list[dict] = []

    async def send(payload):
        sent.append(dict(payload))
        return True

    async def full_screen():
        return {"raw": b"screen", "cols": 80, "rows": 24}

    stream = ChunkQueue(send=send, full_screen=full_screen)

    async def go():
        await stream.flush()                      # the first whole screen, for everyone
        stream.add(b"a")
        await stream.flush()
        stream.add(b"b")                          # waiting when a browser asks
        stream.resync_targeted()
        await stream.flush()
        stream.add(b"c")
        await stream.flush()

    asyncio.run(go())
    shared = [p for p in sent if not p.get("targeted")]
    targeted = [p for p in sent if p.get("targeted")]
    assert [p["seq"] for p in shared] == [1, 2, 3, 4], "contiguous for the browsers already drawing"
    assert [p["state"] for p in shared] == ["screen", "output", "output", "output"], "nothing dropped"
    assert len(targeted) == 1 and targeted[0]["state"] == "screen" and targeted[0]["seq"] == 3
    assert sent.index(targeted[0]) == 3, "after what waited (seq 3), before what follows (seq 4)"


def test_the_targeted_screen_goes_only_to_the_asking_browser_and_the_room_keeps_its_seq(tmp_path):
    from test_w1183_machine_terminal import TID, push, run, settle

    client = RoomClient()
    world = _world(tmp_path, client)

    async def go():
        world.send(push("open", 1, worker_name="agent-a", mode="stream", room=ROOM))
        await settle(0.15)
        shared_before = [data["seq"] for _, data, _ in client.sent if data.get("t") == "piece"]
        client.hear("message", {"room_id": ROOM["room_id"], "generation": 1, "from": "page", "member_id": "m-late",
                                "member_generation": "g1", "owner_client_control": "snapshot_request",
                                "data": {"t": "resync", "terminal_id": TID}})
        await settle(0.15)
        assert len(client.snapshots) == 1
        member, generation, n, data = client.snapshots[0]
        assert (member, generation) == ("m-late", "g1") and data["state"] == "screen" and "targeted" not in data
        targeted_n = {n}
        shared = [data["seq"] for _, data, sent_n in client.sent if data.get("t") == "piece" and sent_n not in targeted_n]
        assert shared == shared_before, "the room's shared stream took no seq for it"
        assert data["seq"] == shared_before[-1], "the late browser's base is the shared seq"
        await world.host.aclose()

    run(go())


def test_output_during_a_targeted_capture_goes_first_and_the_screen_is_taken_again():
    """Bytes read while the pane is captured are in the screen and also wait for everyone: the asking viewer would draw
    them twice. They go to everyone first (seq + 1), then the screen is taken again at that seq; under output that never
    pauses, one whole screen for everyone instead."""
    from project_board.client.terminal_stream import TARGETED_TRIES, ChunkQueue

    sent: list[dict] = []
    stream: ChunkQueue

    async def send(payload):
        sent.append(dict(payload))
        return True

    printing = {"on": True}

    async def full_screen():
        if printing["on"]:
            stream.add(b"x")          # the agent prints while the capture runs
        return {"raw": b"screen", "cols": 80, "rows": 24}

    stream = ChunkQueue(send=send, full_screen=full_screen)

    async def go():
        printing["on"] = False
        await stream.flush()                       # seq 1, the first whole screen
        printing["on"] = True
        stream.resync_targeted()
        await stream.flush()                       # output came during the capture: no targeted screen yet
        assert not [p for p in sent if p.get("targeted")]
        printing["on"] = False
        await stream.flush()                       # that output to everyone (seq 2), then the screen at seq 2
        targeted = [p for p in sent if p.get("targeted")]
        assert [p["seq"] for p in sent if not p.get("targeted")] == [1, 2]
        assert len(targeted) == 1 and targeted[0]["seq"] == 2 and sent[-1] is not None
        assert sent.index(targeted[0]) == len(sent) - 1

        sent.clear()
        printing["on"] = True
        stream.resync_targeted()
        for _ in range(TARGETED_TRIES):
            await stream.flush()
        assert stream.need_screen and not stream.need_targeted, "output never paused: a screen for everyone"
        printing["on"] = False
        await stream.flush()
        assert sent[-1]["state"] == "screen" and not sent[-1].get("targeted")

    asyncio.run(go())


def test_a_quiet_terminal_says_its_last_seq_over_the_room_and_never_the_boards_way(tmp_path):
    """W1183 S5 (the operator, 11 Dec 2026 about 10:40Z: the second view "frozen" until her next input): a page that
    missed the last pieces learns the stream went further and asks for a whole screen."""
    from test_w1183_machine_terminal import TID, push, run, settle

    client = RoomClient()
    world = _world(tmp_path, client)

    async def go():
        world.send(push("open", 1, worker_name="agent-a", mode="stream", room=ROOM))
        await settle(0.2)
        pieces = client.pieces()
        last = max(p["seq"] for p in pieces if p.get("state") in {"screen", "output"})
        await settle(TAIL_QUIET_SECONDS + 0.6)
        tails = [p for p in client.pieces() if p.get("state") == "tail"]
        assert tails and tails[0]["seq"] == last and tails[0]["terminal_id"] == TID
        assert tails[0]["stream"] == world.host.terminals[TID].stream_id
        assert len(tails) == 1, "once per quiet stretch"
        assert not [p for p in world.board if p.get("state") == "tail"], "never the board's way"
        await world.host.aclose()

    run(go())


def test_a_terminal_without_a_room_says_no_tail_at_all(tmp_path):
    from test_w1183_machine_terminal import push, run, settle

    client = RoomClient()
    world = _world(tmp_path, client)

    async def go():
        world.send(push("open", 1, worker_name="agent-a", mode="stream"))
        await settle(TAIL_QUIET_SECONDS + 0.6)
        assert not [p for p in world.board if p.get("state") == "tail"]
        assert not client.sent
        await world.host.aclose()

    run(go())


# A held terminal the board forgot (its close lost while the agent's channel reconnected) never locks the agent out,
# whatever its lane or pause: a refused open asks the board about it the board's way; not_found ends it, and the board's
# renewal of the open then opens.

def _forgetting(world):
    from project_board.contract.errors import DomainError

    forgotten: set[str] = set()

    async def board(project_ref, action, payload):
        world.board.append(dict(payload))
        if payload.get("terminal_id") in forgotten:
            raise DomainError("work_agent_terminal_not_found", "gone")

    world.host.stream_for = lambda name: board
    return forgotten


def _lock_then_clear(tmp_path, client, prepare):
    from test_w1183_machine_terminal import TID, push, run, settle

    world = _world(tmp_path, client)
    forgotten = _forgetting(world)
    second = "term_zzzzzzzzzzzz"

    async def go():
        world.send(push("open", 1, worker_name="agent-a", mode="stream", room=ROOM))
        await settle(0.2)
        held = world.host.terminals[TID]
        await prepare(world, held)
        forgotten.add(TID)
        other = push("open", 1, worker_name="agent-a", mode="stream", room=NEW_ROOM)
        other["data"]["payload"]["terminal_id"] = second
        world.send(other)
        await settle(0.3)
        assert [p.get("code") for p in world.published if p.get("state") == "refused"] == [
            "work_agent_terminal_already_open"]
        assert TID not in world.host.terminals, "asked the board's way, not_found, ended"
        renewal = push("open", 2, worker_name="agent-a", mode="stream", room=NEW_ROOM)
        renewal["data"]["payload"]["terminal_id"] = second
        world.send(renewal)
        await settle(0.2)
        assert set(world.host.terminals) == {second}
        await world.host.aclose()

    run(go())


def test_a_held_terminal_on_a_joined_room_the_board_forgot_ends_when_another_open_is_refused(tmp_path):
    client = RoomClient()

    async def prepare(world, held):
        assert held.room_joined and not [p for p in world.board if p.get("state") in {"screen", "output"}]

    _lock_then_clear(tmp_path, client, prepare)


def test_a_held_terminal_whose_room_was_left_the_board_forgot_ends_when_another_open_is_refused(tmp_path):
    from test_w1183_machine_terminal import settle

    client = RoomClient()

    async def prepare(world, held):
        client.send_answer = {"ok": False, "error": "room_not_joined"}
        held.chunks.resync()
        await settle(0.2)
        assert not held.room_joined and held.room_lane

    _lock_then_clear(tmp_path, client, prepare)


def test_a_paused_held_terminal_the_board_forgot_ends_when_another_open_is_refused(tmp_path):
    from test_w1183_machine_terminal import settle

    client = RoomClient()

    async def prepare(world, held):
        # a password prompt in front: the relay pauses it and says so once (as _pump does), then sends nothing
        world.tmux.in_front = lambda session_id, program: False
        held.chunks.pause()
        await world.host._send_stream(held, {"state": "paused", "code": "work_agent_terminal_paused"})
        said = len(world.board)
        await settle(0.3)
        assert held.chunks.paused and len(world.board) == said, "nothing more while paused"

    _lock_then_clear(tmp_path, client, prepare)


def test_a_held_terminal_on_a_room_the_board_still_has_stays_and_redraws_once_the_boards_way(tmp_path):
    from test_w1183_machine_terminal import TID, push, run, settle

    client = RoomClient()
    world = _world(tmp_path, client)

    async def go():
        world.send(push("open", 1, worker_name="agent-a", mode="stream", room=ROOM))
        await settle(0.2)
        held = world.host.terminals[TID]
        other = push("open", 1, worker_name="agent-a", mode="stream", room=NEW_ROOM)
        other["data"]["payload"]["terminal_id"] = "term_zzzzzzzzzzzz"
        world.send(other)
        await settle(0.3)
        assert world.host.terminals[TID] is held and held.room_joined
        assert [p["state"] for p in world.board if p.get("state") in {"screen", "output"}] == ["screen"], \
            "one whole screen the board's way"
        sent = len(client.pieces())
        held.chunks.resync()
        await settle(0.2)
        assert len(client.pieces()) > sent and len([p for p in world.board if p.get("state") == "screen"]) == 1, \
            "then the room again"
        await world.host.aclose()

    run(go())


# --- a paste over the room (W1183, the operator 11 Dec 2026 about 13:55Z: "the big text buffeer must be solved now";
# and "we do not want old path": a paste goes over the room, never around it) ------------------------------------

def _paste(n, paste_id, part, parts, text, member=None):
    message = _key(n, text, member=member)
    message["data"].update(paste=True, paste_id=paste_id, part=part, parts=parts)
    return message


def _box_table(rows):
    return "\n".join(["┌" + "─" * 40 + "┐"] + ["│ " + f"row {i:03d}".ljust(38) + " │" for i in range(rows)]
                     + ["└" + "─" * 40 + "┘"]) + "\n"


@pytest.mark.parametrize("rows", [48, 100])   # 2.5 KB (typed before, its lines run together) and 5.1 KB (refused before)
def test_a_box_table_pasted_over_the_room_arrives_as_one_bracketed_paste_with_its_lines(tmp_path, rows):
    from test_w1183_machine_terminal import push, run, settle

    BOX_TABLE = _box_table(rows)
    client = RoomClient()
    world = _world(tmp_path, client)

    async def go():
        world.send(push("open", 1, worker_name="agent-a", mode="stream", room=ROOM))
        await settle(0.1)
        client.hear("message", _paste(1, "p1", 1, 1, BOX_TABLE))
        await settle(0.1)
        assert [text for _, text in world.tmux.pastes] == [BOX_TABLE]
        assert not [kind for kind, _ in world.tmux.sent if kind == "text"], "nothing typed"
        assert not [d for _, d, _ in client.sent if d.get("t") == "refused"]
        await world.host.aclose()

    run(go())


def test_a_40_kb_paste_in_parts_over_the_room_arrives_whole_in_order_between_the_keys_around_it(tmp_path):
    from test_w1183_machine_terminal import push, run, settle

    text = "".join(f"line {i:05d} " + "x" * 60 + "\n" for i in range(560))   # about 40 KB
    parts = [text[i:i + 12 * 1024] for i in range(0, len(text), 12 * 1024)]
    assert len(parts) == 4
    client = RoomClient()
    world = _world(tmp_path, client)
    order: list[str] = []
    world.tmux.paste = lambda session, buffer, value: order.append("paste") or world.tmux.pastes.append((buffer, value)) or True

    async def go():
        world.send(push("open", 1, worker_name="agent-a", mode="stream", room=ROOM))
        await settle(0.1)
        messages = [_key(1, "a")] + [_paste(2 + i, "p40", i + 1, 4, part) for i, part in enumerate(parts)] + [_key(6, "z")]
        for message in [messages[0], messages[3], messages[2], messages[4], messages[1], messages[5]]:   # out of order
            client.hear("message", message)
        await settle(0.2)
        assert [value for _, value in world.tmux.pastes] == [text]
        assert [text for kind, text in world.tmux.sent if kind == "text"] == ["a", "z"]
        await world.host.aclose()

    run(go())


def test_a_refused_room_input_is_answered_over_the_room_with_its_code_and_n(tmp_path):
    from test_w1183_machine_terminal import push, run, settle

    client = RoomClient()
    world = _world(tmp_path, client)

    async def go():
        world.send(push("open", 1, worker_name="agent-a", mode="stream", room=ROOM))
        await settle(0.1)
        client.hear("message", _key(1, "k" * (mt.KEYS_MAX + 1), member="m1"))     # typing too long
        big = "y" * (mt.PASTE_MAX // 2 + 1)
        client.hear("message", _paste(2, "pbig", 1, 2, big, member="m1"))          # a paste over the cap
        client.hear("message", _paste(3, "pbig", 2, 2, big, member="m1"))
        client.hear("message", _paste(4, "bad id!", 1, 1, "z", member="m1"))       # malformed
        client.hear("message", _key(5, "ok", member="m1"))
        await settle(0.2)
        refused = sorted((d["n"], d["code"], d.get("member_id")) for _, d, _ in client.sent if d.get("t") == "refused")
        assert refused == [(1, "work_agent_terminal_keys_too_large", "m1"), (3, "work_agent_terminal_paste_too_large", "m1"),
                           (4, "work_agent_terminal_input_invalid", "m1")], refused
        assert world.tmux.pastes == []
        assert [text for kind, text in world.tmux.sent if kind == "text"] == ["ok"], "later keys still typed"
        assert all(n is not None for _, d, n in client.sent if d.get("t") == "refused"), "every card send carries its n"
        await world.host.aclose()

    run(go())


def test_typed_text_tmux_refuses_is_answered_over_the_room_and_logged_with_its_reason(tmp_path, caplog):
    # The 12 Dec 2026 report: typed text tmux refused was only logged, with no reason, and the page said
    # nothing. Now the page is told over the room, and the log says why (tmux's exit code and first line), never the text.
    from test_w1183_machine_terminal import push, run, settle

    client = RoomClient()
    world = _world(tmp_path, client)

    def refuse(session_id, text):
        world.tmux.last_failure = "rc=1 command send-keys: unknown flag -x"
        return False

    world.tmux.send_text = refuse

    async def go():
        world.send(push("open", 1, worker_name="agent-a", mode="stream", room=ROOM))
        await settle(0.1)
        with caplog.at_level(logging.WARNING, logger=mt.logger.name):
            client.hear("message", _key(1, "-x secret words", member="m1"))
            await settle(0.2)
        refused = [(d["n"], d["code"], d.get("member_id")) for _, d, _ in client.sent if d.get("t") == "refused"]
        assert refused == [(1, "work_agent_terminal_keys_failed", "m1")], refused
        line = next(r.getMessage() for r in caplog.records if "work_agent_terminal_keys_failed" in r.getMessage())
        assert 'reason="rc=1 command send-keys: unknown flag -x"' in line and "bytes=15" in line, line
        assert "secret words" not in line, "the text is never logged"
        await world.host.aclose()

    run(go())


def test_the_pages_key_to_screen_time_is_logged_in_ms_with_the_agent_kind_and_nothing_typed(tmp_path, caplog):
    from test_w1183_machine_terminal import TYPED_SECRET, push, run, settle

    caplog.set_level(logging.INFO, logger=mt.logger.name)
    client = RoomClient()
    world = _world(tmp_path, client)

    def timed(n, value):
        message = _key(n, TYPED_SECRET)
        message["data"]["last_key_ms"] = value
        return message

    async def go():
        world.send(push("open", 1, worker_name="agent-a", mode="stream", room=ROOM))
        await settle(0.1)
        client.hear("message", timed(1, 137))
        client.hear("message", timed(1, 137))             # the page's resend of the same key: timed once
        for n, value in enumerate((True, -1, mt.KEY_TO_SCREEN_MAX_MS + 1, "90", 2.5), start=2):
            client.hear("message", timed(n, value))       # never a number the page could have measured
        await settle(0.1)
        await world.host.aclose()

    run(go())
    lines = [record.getMessage() for record in caplog.records if "step=key_to_screen" in record.getMessage()]
    assert len(lines) == 1, lines
    assert "outcome=timed code=- step=key_to_screen ms=137 agent=other " in lines[0] and "lane=room" in lines[0]
    assert TYPED_SECRET not in caplog.text


@pytest.mark.parametrize("name, kind", [
    ("codex-01a261d9-19b5-7060-80a7-1c9d0fe56262", "codex"),
    ("claude-code-046f3cb9-cb29-4b2d-aad2-a2670ee5627d", "claude"),
    ("agent-a", "other"),
])
def test_the_agent_kind_comes_from_the_stable_name_prefix(name, kind):
    assert mt._agent_kind(name) == kind
