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

from project_board.client import machine_terminal as mt
from project_board.client.relay import ProblemBoardHostRelayAdapter

ROOM = {"room_id": "a" * 32, "generation": 1}
NEW_ROOM = {"room_id": "b" * 32, "generation": 1}


class RoomClient:
    def __init__(self, join=None, send=None):
        self.join_answer = join or {"ok": True, "role": "card", "generation": 1}
        self.send_answer = send or {"ok": True}
        self.joined: list[str] = []
        self.sent: list[tuple[str, dict, int | None]] = []
        self.hooks: dict = {}

    def set_room_hook(self, key, hook):
        self.hooks[key] = hook

    async def room_join(self, room_id):
        self.joined.append(room_id)
        return dict(self.join_answer)

    async def room_send(self, room_id, data, *, n=None):
        self.sent.append((room_id, dict(data), n))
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


def _key(n, text, terminal_id=None):
    from test_w1183_machine_terminal import TID

    return {"room_id": ROOM["room_id"], "generation": 1, "from": "page", "n": n,
            "data": {"t": "input", "terminal_id": terminal_id or TID, "n": n, "kind": "keys", "text": text}}


def test_it_joins_the_offered_room_and_the_screen_goes_over_it_not_the_board(tmp_path):
    from test_w1183_machine_terminal import TID, push, run, settle

    client = RoomClient()
    world = _world(tmp_path, client)

    async def go():
        world.send(push("open", 1, worker_name="claude-w1183", mode="stream", room=ROOM))
        await settle(0.2)
        assert client.joined == [ROOM["room_id"]]
        assert world.asked[0] == ("claude-w1183", "work:project:p1")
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
        world.send(push("open", 1, worker_name="claude-w1183", mode="stream", room=ROOM))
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
        world.send(push("open", 1, worker_name="claude-w1183", mode="stream", room=ROOM))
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
        world.send(push("open", 1, worker_name="claude-w1183", mode="stream", room=ROOM))
        await settle(0.2)
        assert client.joined and not client.pieces()
        assert not [p for p in world.board if p.get("state") in {"screen", "output"}], "nothing the board's way"
        terminal = world.host.terminals[TID]
        assert not terminal.room_joined and terminal.room_lane
        client.join_answer = {"ok": True, "role": "card", "generation": 1}
        world.send(push("open", 1, worker_name="claude-w1183", mode="stream", room=ROOM))   # the renewal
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
        world.send(push("open", 1, worker_name="claude-w1183", mode="stream", room=ROOM))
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
        world.send(push("open", 1, worker_name="claude-w1183", mode="stream", room=ROOM))
        await settle(0.1)
        world.send(push("open", 1, worker_name="claude-w1183", mode="stream", room=ROOM))
        await settle(0.05)
        assert client.joined == [ROOM["room_id"]], "the same room is not joined twice"
        world.send(push("open", 1, worker_name="claude-w1183", mode="stream", room=NEW_ROOM))
        await settle(0.1)
        assert client.joined == [ROOM["room_id"], NEW_ROOM["room_id"]]
        terminal = world.host.terminals[TID]
        assert terminal.room_id == NEW_ROOM["room_id"] and terminal.room_joined
        client.hear("closed", {"room_id": ROOM["room_id"], "code": "room_closed"})    # the old one: ignored
        assert terminal.room_joined
        client.hear("closed", {"room_id": NEW_ROOM["room_id"], "code": "room_revoked"})
        assert not terminal.room_joined and terminal.room_id == ""
        world.send(push("open", 1, worker_name="claude-w1183", mode="stream", room=ROOM))
        await settle(0.1)
        world.send(push("open", 1, worker_name="claude-w1183", mode="stream"))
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
        world.send(push("open", 1, worker_name="claude-w1183", mode="stream", room=ROOM))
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
        world.send(push("open", 1, worker_name="claude-w1183", mode="stream",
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
        world.send(push("open", 1, worker_name="claude-w1183", mode="stream", room=ROOM))
        await settle(0.2)
        first = world.host.terminals[TID]
        other = push("open", 1, worker_name="claude-w1183", mode="stream", room=NEW_ROOM)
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
