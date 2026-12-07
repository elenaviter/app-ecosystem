"""W1183: the agent's terminal as a stream of the program's output (the operator, 7 Dec 2026: "we need data, not
picture"). Unit tests with fakes; the real tmux check is in the PR's evidence (the test guard keeps tests off tmux)."""

from __future__ import annotations

import asyncio
import base64
import os
import stat

import pytest

from project_board.client import terminal_stream as ts


def _queue(screen=b"SCREEN", clock=None):
    sent = []

    async def send(payload):
        sent.append(payload)
        return True

    async def full():
        return {"raw": screen, "cols": 80, "rows": 24, "cursor_x": 2, "cursor_y": 3}

    q = ts.ChunkQueue(send=send, full_screen=full, clock=clock or (lambda: 1000.0), wall=lambda: 1.5)
    return q, sent


def _data(payload):
    return base64.b64decode(payload["data"])


def test_a_full_screen_first_then_the_output_in_order_with_one_seq():
    q, sent = _queue()

    async def go():
        await q.flush()
        q.add(b"echo hi\r\n")
        q.add(b"hi\r\n")
        await q.flush()

    asyncio.run(go())
    assert [p["state"] for p in sent] == ["screen", "output"]
    assert [p["seq"] for p in sent] == [1, 2]
    assert _data(sent[0]) == b"SCREEN" and sent[0]["cols"] == 80 and sent[0]["cursor_y"] == 3
    assert _data(sent[1]) == b"echo hi\r\nhi\r\n" and sent[1]["bytes"] == 13     # merged into one message


def test_output_is_cut_at_the_chunk_bound_and_a_split_utf8_character_survives():
    q, sent = _queue()
    text = ("é" * ts.CHUNK_MAX).encode("utf-8")          # 2 bytes each: a cut falls inside characters

    async def go():
        await q.flush()
        q.add(text)
        await q.flush()

    asyncio.run(go())
    outputs = [p for p in sent if p["state"] == "output"]
    assert all(p["bytes"] <= ts.CHUNK_MAX for p in outputs) and len(outputs) == 2
    assert b"".join(_data(p) for p in outputs).decode("utf-8") == "é" * ts.CHUNK_MAX


def test_over_the_rate_the_burst_is_dropped_and_a_full_screen_follows():
    q, sent = _queue()

    async def go():
        await q.flush()
        q.add(b"x" * (ts.RATE_MAX + 1))
        await q.flush()

    asyncio.run(go())
    assert [p["state"] for p in sent] == ["screen", "screen"]     # no output of the burst, a fresh screen instead
    assert q.dropped == ts.RATE_MAX + 1


def test_paused_output_is_dropped_and_resume_sends_a_full_screen():
    q, sent = _queue()

    async def go():
        await q.flush()
        q.pause()
        q.add(b"Password: ")
        await q.flush()
        q.resume()
        await q.flush()

    asyncio.run(go())
    assert [p["state"] for p in sent] == ["screen", "screen"]
    assert all(b"Password" not in _data(p) for p in sent)


def test_a_resync_sends_a_full_screen():
    q, sent = _queue()

    async def go():
        await q.flush()
        q.resync()
        await q.flush()

    asyncio.run(go())
    assert [p["state"] for p in sent] == ["screen", "screen"] and sent[-1]["seq"] == 2


def test_the_fifo_reader_gets_what_the_pane_writes_and_cleans_up(tmp_path):
    got = []

    class Tmux:
        def __init__(self):
            self.piped = []
            self.has_pipe = False

        def pane_piped(self, session_id):
            return self.has_pipe

        def pipe(self, session_id, command):
            self.piped.append(command)
            self.has_pipe = bool(command)
            return True

    tmux = Tmux()
    folder = ts.stream_folder(tmp_path)
    assert stat.S_IMODE(folder.stat().st_mode) == 0o700

    async def go():
        stream = ts.OutputStream(tmux, "$1", folder, "term_abcdefgh1234", got.append)
        assert stream.start()
        assert stat.S_ISFIFO(stream.path.stat().st_mode) and stat.S_IMODE(stream.path.stat().st_mode) == 0o600
        assert "exec cat >> " in tmux.piped[0] and str(stream.path) in tmux.piped[0]
        fd = os.open(stream.path, os.O_WRONLY | os.O_NONBLOCK)     # the pane's writer
        os.write(fd, b"hello\r\n")
        os.close(fd)
        for _ in range(50):
            await asyncio.sleep(0.01)
            if got:
                break
        stream.stop()
        assert tmux.piped[-1] == "" and not stream.path.exists()

    asyncio.run(go())
    assert b"".join(got) == b"hello\r\n"


def test_a_stale_fifo_is_swept(tmp_path):
    folder = ts.stream_folder(tmp_path)
    os.mkfifo(folder / "term_old.fifo", 0o600)
    (folder / "keep.txt").write_text("x")
    assert ts.sweep(tmp_path) == 1 and (folder / "keep.txt").exists()


def test_an_open_asking_for_the_stream_sends_through_the_stream_route(tmp_path):
    from test_w1183_machine_terminal import World, push, run, settle

    world = World(tmp_path)
    world.host.host.field_root = str(tmp_path)
    world.tmux.pipe = lambda session_id, command: True
    world.tmux.pane_piped = lambda session_id: False
    world.tmux.in_front = lambda session_id, program: True
    streamed = []

    async def route(project_ref, action, payload):
        streamed.append(dict(payload))

    world.host.stream_for = lambda name: route if name == "claude-w1183" else None

    async def go():
        world.send(push("open", 1, worker_name="claude-w1183", mode="stream"))
        await settle(0.2)
        await world.host.aclose()

    run(go())
    assert streamed and streamed[0]["state"] == "screen" and streamed[0]["seq"] == 1
    assert base64.b64decode(streamed[0]["data"]).startswith(b"\x1b[H\x1b[2J")
    assert not world.frames()        # no screen copies for a streamed terminal


class _PipeTmux:
    def __init__(self, has_pipe):
        self.has_pipe, self.piped = has_pipe, []

    def pane_piped(self, session_id):
        return self.has_pipe

    def pipe(self, session_id, command):
        self.piped.append(command)
        return True


def test_a_pane_that_already_has_a_pipe_keeps_it_and_no_stream_starts(tmp_path):
    # Review of #1283: a person's own pipe-pane logging, or a second tab's stream, is never replaced or closed.
    for state in (True, None):                       # piped, or unreadable
        tmux = _PipeTmux(state)

        async def go():
            stream = ts.OutputStream(tmux, "$1", ts.stream_folder(tmp_path), "term_abcdefgh1234", lambda b: None)
            assert stream.start() is False
            stream.stop()

        asyncio.run(go())
        assert tmux.piped == []                      # neither replaced nor closed


def test_stop_closes_only_the_pipe_this_stream_started(tmp_path):
    tmux = _PipeTmux(False)

    async def go():
        stream = ts.OutputStream(tmux, "$1", ts.stream_folder(tmp_path), "term_abcdefgh1234", lambda b: None)
        assert stream.start()
        tmux.has_pipe = False                        # someone closed it meanwhile: nothing of ours to close
        stream.stop()

    asyncio.run(go())
    assert len(tmux.piped) == 1 and tmux.piped[0]    # only the start, never a close of someone else's state


def _world(tmp_path):
    from test_w1183_machine_terminal import World

    world = World(tmp_path)
    world.host.host.field_root = str(tmp_path)
    world.tmux.pipe = lambda session_id, command: True
    world.tmux.pane_piped = lambda session_id: False
    world.tmux.in_front = lambda session_id, program: True
    return world


def test_without_a_data_bus_socket_the_panel_is_told_once_and_nothing_streams_by_https(tmp_path):
    # The coordinator's decision on #1283: no screen-copy fallback, no web call per chunk; the panel says so and
    # the stream retries.
    from project_board.contract.errors import DomainError
    from test_w1183_machine_terminal import push, run, settle

    world = _world(tmp_path)
    tries = []

    async def no_socket(project_ref, action, payload):
        tries.append(payload["state"])
        raise DomainError("work_agent_terminal_stream_no_socket", "no socket", status=503)

    world.host.stream_for = lambda name: no_socket

    async def go():
        world.send(push("open", 1, worker_name="claude-w1183", mode="stream"))
        await settle(0.6)
        await world.host.aclose()

    run(go())
    told = [p for p in world.published if p.get("state") == "unavailable"]
    assert told == [{"terminal_id": told[0]["terminal_id"], "state": "unavailable",
                     "code": "work_agent_terminal_stream_unavailable"}]
    assert not world.frames()                         # no screen copies
    assert len(tries) <= 2                            # backing off, not one try per 25 ms tick


def test_a_busy_pane_refuses_the_terminal_with_its_reason(tmp_path):
    from test_w1183_machine_terminal import push, run, settle

    world = _world(tmp_path)
    world.tmux.pane_piped = lambda session_id: True   # someone else's pipe
    world.host.stream_for = lambda name: None

    async def go():
        world.send(push("open", 1, worker_name="claude-w1183", mode="stream"))
        await settle(0.2)
        await world.host.aclose()

    run(go())
    assert [p.get("code") for p in world.published] == ["work_agent_terminal_stream_pipe_busy"]
    assert not world.frames()


def test_two_terminals_of_one_pane_share_its_pipe_and_the_last_one_closes_it(tmp_path):
    world = _world(tmp_path)
    started, closed = [], []
    world.tmux.pipe = lambda session_id, command: (started if command else closed).append(session_id) or True
    world.tmux.pane_piped = lambda session_id: bool(started) and not closed

    class Viewer:
        def __init__(self, tid):
            self.terminal_id, self.session_id, self.chunks = tid, "$9", None

    host = world.host

    async def go():
        a, b = Viewer("term_aaaaaaaaaaaa"), Viewer("term_bbbbbbbbbbbb")
        for viewer in (a, b):
            host.terminals[viewer.terminal_id] = viewer
            assert host._start_stream(viewer) == ""
        assert started == ["$9"]                      # one pipe for both
        host._leave_stream(a)
        assert closed == []                           # b still follows it
        host._leave_stream(b)
        assert closed == ["$9"]

    asyncio.run(go())


def test_the_stream_answers_on_the_client_the_terminal_input_arrived_on(tmp_path):
    # The operator's first live try (11:40Z): a multi-project agent's stream went with another of its Cards and the
    # board refused it (work_agent_terminal_wrong_sender). The client a push arrives on holds the Card the board
    # pushes to, the agent principal it recorded at open; the stream answers on exactly that client.
    from types import SimpleNamespace

    from project_board.client import machine_terminal as mt
    from project_board.client import relay
    from test_w1183_machine_terminal import TID, push

    sent = {}

    class Client:
        def __init__(self, name):
            self.name, self.connected = name, True

        async def action(self, *, object_ref, action, payload):
            sent.setdefault(self.name, []).append((object_ref, action, payload["state"]))
            return {}

    own, further = Client("own-card"), Client("further-card")
    adapter = relay.ProblemBoardHostRelayAdapter.__new__(relay.ProblemBoardHostRelayAdapter)
    adapter.config = SimpleNamespace(worker_name="claude-w1183", project_id="quickstart")
    adapter._attendance_cache = {"items": [{"project_ref": "work:project:quickstart"}]}
    adapter.client = further                                  # the client this push arrives on
    adapter.terminal_input = lambda worker, project, event: True
    event = push("open", 1, worker_name="claude-w1183")
    event["data"]["refs"]["project_ref"] = "work:project:quickstart"
    adapter._on_terminal_input(event)
    assert mt.push_client(TID) is further

    supervisor = relay.ProblemBoardRelaySupervisor.__new__(relay.ProblemBoardRelaySupervisor)
    supervisor._sessions = {"claude-w1183": SimpleNamespace(adapter=SimpleNamespace(
        config=SimpleNamespace(project_id="quickstart"), own_client=own, client=own), project_clients={})}
    supervisor._core_view_direct_call = lambda host, channel: None
    route = supervisor._terminal_stream_call(None, SimpleNamespace(worker_name="claude-w1183"))
    asyncio.run(route("work:project:quickstart", mt.SCREEN_ACTION, {"terminal_id": TID, "state": "screen"}))
    assert sent == {"further-card": [("work:project:quickstart", mt.SCREEN_ACTION, "screen")]}
    mt.PUSH_CLIENTS.pop(TID, None)
