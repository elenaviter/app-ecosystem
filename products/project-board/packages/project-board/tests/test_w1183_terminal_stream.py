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


def test_over_the_bucket_the_burst_is_dropped_and_a_full_screen_follows():
    q, sent = _queue()

    async def go():
        await q.flush()
        q.add(b"x" * (ts.BURST_MAX + 1))
        await q.flush()

    asyncio.run(go())
    assert [p["state"] for p in sent] == ["screen", "screen"]     # no output of the burst, a fresh screen instead
    assert q.dropped == ts.BURST_MAX + 1


def test_a_burst_within_the_bucket_passes_whole_and_the_bucket_refills_at_the_rate():
    now = [1000.0]
    q, sent = _queue(clock=lambda: now[0])

    async def go():
        await q.flush()
        q.add(b"x" * (ts.BURST_MAX - 10))       # a screenful of output at once: not dropped
        await q.flush()
        q.add(b"y" * 100)                       # the bucket is empty now: over it
        await q.flush()
        now[0] += 1.0                            # a second later the bucket holds RATE_MAX again
        q.add(b"z" * (ts.RATE_MAX - 10))
        await q.flush()

    asyncio.run(go())
    states = [p["state"] for p in sent]
    assert states[0] == "screen" and states.count("screen") == 2 and states[-1] == "output"
    assert q.dropped == 100 and not q.capped


def test_while_over_the_bucket_one_whole_screen_at_most_every_quarter_second():
    now = [1000.0]
    q, sent = _queue(clock=lambda: now[0])

    async def go():
        await q.flush()
        q.add(b"x" * (ts.BURST_MAX + 1))
        await q.flush()                          # the first screen goes at once
        for _ in range(20):                      # the agent keeps printing within the same instant
            q.add(b"x" * 4096)
            await q.flush()
        assert q.screen_in() == ts.CAPPED_SCREEN_SECONDS
        now[0] += ts.CAPPED_SCREEN_SECONDS
        assert q.screen_in() is None             # its turn has come: nothing held back any more
        await q.flush()                          # one more screen

    asyncio.run(go())
    assert [p["state"] for p in sent] == ["screen", "screen", "screen"]   # not one capture per read


def test_a_terminal_room_has_the_larger_bucket():
    q, sent = _queue()
    q.use_room_rate(True)

    async def go():
        await q.flush()
        q.add(b"x" * (ts.BURST_MAX + 1))        # over the durable lane's bucket, within the room's
        await q.flush()

    asyncio.run(go())
    assert [p["state"] for p in sent][-1] == "output" and q.dropped == 0
    q.use_room_rate(False)
    assert (q.rate, q.burst) == (ts.RATE_MAX, ts.BURST_MAX) and q.tokens <= ts.BURST_MAX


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

    world.host.stream_for = lambda name: route if name == "agent-a" else None

    async def go():
        world.send(push("open", 1, worker_name="agent-a", mode="stream"))
        await settle(0.2)
        await world.host.aclose()

    run(go())
    assert streamed and streamed[0]["state"] == "screen" and streamed[0]["seq"] == 1
    assert base64.b64decode(streamed[0]["data"]).startswith(b"\x1b[H\x1b[2J")
    assert not world.frames()        # no screen copies for a streamed terminal


def test_every_stream_message_carries_its_opening_id_and_a_restarted_relay_sends_a_new_one(tmp_path):
    """W1258, the keeper's review of #2098: delivery is at least once, so the page can't tell a restarted stream from a
    late copy of the old first screen by its number. Each opening of the terminal has its own stream id, sent with
    every stream message; a restarted relay (a new TerminalHost) opening it again uses a new one."""

    from test_w1183_machine_terminal import push, run, settle

    def opening():
        world = _world(tmp_path / f"w{len(ids)}")
        streamed = []

        async def route(project_ref, action, payload):
            streamed.append(dict(payload))

        world.host.stream_for = lambda name: route if name == "agent-a" else None

        async def go():
            world.send(push("open", 1 if not ids else 7, worker_name="agent-a", mode="stream"))
            await settle(0.2)
            await world.host.aclose()

        run(go())
        assert streamed and streamed[0]["state"] == "screen"
        assert len({m["stream"] for m in streamed}) == 1, streamed     # one id for every message of the opening
        assert all(len(m["stream"]) <= 64 and m["stream"].replace("-", "").replace("_", "").isalnum() for m in streamed)
        ids.append(streamed[0]["stream"])

    ids: list[str] = []
    opening()
    opening()                        # the relay restarted: the board's renewal opens the terminal again
    assert ids[0] != ids[1]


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
        world.send(push("open", 1, worker_name="agent-a", mode="stream"))
        await settle(0.6)
        await world.host.aclose()

    run(go())
    told = [p for p in world.published if p.get("state") == "unavailable"]
    assert told == [{"terminal_id": told[0]["terminal_id"], "state": "unavailable",
                     "code": "work_agent_terminal_stream_unavailable"}]
    assert not world.frames()                         # no screen copies
    assert len(tries) <= 2                            # backing off, not one try per 25 ms tick


def test_a_pane_with_someone_elses_pipe_follows_the_screen_by_copies_and_keeps_that_pipe(tmp_path):
    from test_w1183_machine_terminal import push, run, settle

    world = _world(tmp_path)
    calls = []
    world.tmux.pane_piped = lambda session_id: True   # someone else's pipe, no record of ours
    world.tmux.pipe = lambda session_id, command: calls.append(command) or True
    world.host.stream_for = lambda name: None

    async def go():
        world.send(push("open", 1, worker_name="agent-a", mode="stream"))
        await settle(0.2)
        await world.host.aclose()

    run(go())
    assert [p.get("code") for p in world.published if p.get("code")] == []    # not refused, not ended
    assert world.frames()                                                      # the screen, by copies
    assert calls == []                                                         # the pipe neither replaced nor closed


def test_a_relay_killed_with_its_pipe_open_is_followed_by_one_that_opens_the_terminal(tmp_path):
    from test_w1183_machine_terminal import push, run, settle

    folder = ts.stream_folder(tmp_path)
    killed = _PipeTmux(False)

    async def before_the_kill():
        stream = ts.OutputStream(killed, "$3", folder, "term_killedrelay1234", lambda b: None)
        assert stream.start()                    # the pipe is open, and then the relay is killed: no stop()

    asyncio.run(before_the_kill())
    assert ts.sweep(tmp_path) == 1               # the next relay's start removes the FIFO; the record stays
    assert [path.name for path in folder.glob("*.pane")] == ["term_killedrelay1234.pane"]

    world = _world(tmp_path)
    pipe = {"open": True, "calls": []}
    world.tmux.pane_piped = lambda session_id: pipe["open"]

    def piping(session_id, command):
        pipe["calls"].append(command)
        pipe["open"] = bool(command)
        return True

    world.tmux.pipe = piping

    async def go():
        world.send(push("open", 1, worker_name="agent-a", mode="stream"))
        await settle(0.2)
        codes = [p.get("code") for p in world.published]
        assert "work_agent_terminal_stream_pipe_busy" not in codes      # opened as a stream (no socket in this world)
        assert pipe["calls"][0] == "" and pipe["calls"][1].startswith("exec cat >> ")   # closed, then ours again
        assert [path.name for path in folder.glob("*.pane")] != ["term_killedrelay1234.pane"]
        await world.host.aclose()

    run(go())
    assert list(folder.glob("*.pane")) == []      # the new stream's record goes with its stop


def test_the_start_sweep_closes_a_dead_relays_pipes_and_leaves_no_record(tmp_path):
    folder = ts.stream_folder(tmp_path)
    (folder / "term_piped0000000001.pane").write_text("$3\n", encoding="utf-8")
    (folder / "term_quiet0000000002.pane").write_text("$4\n", encoding="utf-8")
    os.mkfifo(folder / "term_piped0000000001.fifo")
    piped = {"$3": True, "$4": False}
    closed = []

    class Tmux:
        def pane_piped(self, session_id):
            return piped[session_id]

        def pipe(self, session_id, command):
            closed.append((session_id, command))
            piped[session_id] = bool(command)
            return True

    assert ts.sweep(tmp_path, Tmux()) == 1
    assert closed == [("$3", "")]                 # only the pane still piped, and only closed
    assert list(folder.iterdir()) == []           # no record outlives the restart, so none can close a later pipe


def test_a_record_for_another_pane_never_closes_this_panes_pipe(tmp_path):
    folder = ts.stream_folder(tmp_path)
    (folder / "term_otherpane12345.pane").write_text("$7\n", encoding="utf-8")
    tmux = _PipeTmux(True)

    async def go():
        stream = ts.OutputStream(tmux, "$1", folder, "term_abcdefgh1234", lambda b: None)
        assert stream.start() is False

    asyncio.run(go())
    assert tmux.piped == [] and (folder / "term_otherpane12345.pane").exists()


def test_one_pane_has_one_terminal_its_pipe_starts_once_and_ends_with_it(tmp_path):
    """One agent session, one terminal: the pane's output is captured once and goes to that terminal only; leaving the
    stream closes the pipe."""
    world = _world(tmp_path)
    started, closed = [], []
    world.tmux.pipe = lambda session_id, command: (started if command else closed).append(session_id) or True
    world.tmux.pane_piped = lambda session_id: bool(started) and not closed

    class Viewer:
        def __init__(self, tid):
            self.terminal_id, self.session_id, self.chunks = tid, "$9", None

    host = world.host

    async def go():
        a = Viewer("term_aaaaaaaaaaaa")
        host.terminals[a.terminal_id] = a
        assert host._start_stream(a) == ""
        assert started == ["$9"] and host._streams["$9"]["terminals"] == {a.terminal_id}
        host._leave_stream(a)
        assert closed == ["$9"]

    asyncio.run(go())


# ---- W1183 S5: the stream says its last seq once it is quiet ------------------------------------------------------

class _Clock:
    def __init__(self, now=1000.0):
        self.now = now

    def __call__(self):
        return self.now


def test_a_quiet_stream_says_its_last_seq_once_after_the_quiet_bound_and_takes_no_seq():
    clock = _Clock()
    q, sent = _queue(clock=clock)

    async def go():
        await q.flush()                        # the screen, seq 1
        q.add(b"one\r\n")
        await q.flush()                        # output, seq 2
        clock.now += ts.TAIL_QUIET_SECONDS - 0.01
        await q.flush()
        assert [p["state"] for p in sent] == ["screen", "output"], "not yet quiet long enough"
        clock.now += 0.02
        await q.flush()
        await q.flush()                        # due once: a second flush says nothing more
        q.add(b"two\r\n")
        await q.flush()

    asyncio.run(go())
    assert [p["state"] for p in sent] == ["screen", "output", "tail", "output"]
    tail = sent[2]
    assert tail["seq"] == 2 and "data" not in tail and set(tail) == {"state", "seq", "at_ms"}
    assert sent[3]["seq"] == 3, "the tail took no seq: the next piece follows on"


def test_while_output_flows_no_tail_is_said_and_a_quiet_stream_repeats_it_only_after_the_repeat_bound():
    clock = _Clock()
    q, sent = _queue(clock=clock)

    async def go():
        await q.flush()
        for _ in range(5):                     # a piece every half second: never quiet for the bound
            clock.now += ts.TAIL_QUIET_SECONDS / 2
            q.add(b"x")
            await q.flush()
        assert not [p for p in sent if p["state"] == "tail"]
        clock.now += ts.TAIL_QUIET_SECONDS
        await q.flush()
        clock.now += ts.TAIL_REPEAT_SECONDS - 0.01
        await q.flush()
        clock.now += 0.02
        await q.flush()

    asyncio.run(go())
    tails = [p for p in sent if p["state"] == "tail"]
    assert [p["seq"] for p in tails] == [6, 6], "said once when quiet, again only after the repeat bound"
    assert q.tail_in() == pytest.approx(ts.TAIL_REPEAT_SECONDS)


def test_no_tail_before_anything_was_sent_while_paused_or_while_a_screen_is_due():
    clock = _Clock()
    q, sent = _queue(clock=clock)
    assert q.tail_in() is None                 # nothing sent yet

    async def go():
        await q.flush()
        q.pause()
        clock.now += ts.TAIL_REPEAT_SECONDS * 2
        await q.flush()
        assert q.tail_in() is None
        q.resume()                             # a whole screen is due first
        assert q.tail_in() is None

    asyncio.run(go())
    assert [p["state"] for p in sent] == ["screen"]


def test_a_tail_the_carrier_refuses_stops_the_flush_like_any_send():
    clock = _Clock()
    answers = []

    async def send(payload):
        answers.append(payload["state"])
        return payload["state"] != "tail"

    async def full():
        return {"raw": b"S", "cols": 80, "rows": 24, "cursor_x": 0, "cursor_y": 0}

    q = ts.ChunkQueue(send=send, full_screen=full, clock=clock, wall=lambda: 1.5)

    async def go():
        await q.flush()
        clock.now += ts.TAIL_QUIET_SECONDS
        return await q.flush()

    assert asyncio.run(go()) is False and answers == ["screen", "tail"]


def test_a_quiet_streamed_terminal_the_board_forgot_ends_when_another_open_is_refused(tmp_path):
    """The lock seen live: the agent's channel reconnected, the board ended its terminal but the close never reached
    the relay, and the agent's pane stayed quiet, so nothing was sent for it. The next open (a new id) is refused, and
    asks the one held for a whole screen at once: the board's not_found ends it, and the board's renewal then opens."""
    from project_board.contract.errors import DomainError
    from test_w1183_machine_terminal import World, push, run, settle

    world = World(tmp_path)
    world.host.host.field_root = str(tmp_path)
    world.tmux.pipe = lambda session_id, command: True
    world.tmux.pane_piped = lambda session_id: False
    world.tmux.in_front = lambda session_id, program: True
    forgotten, streamed = set(), []
    first, second = "term_abcdefgh1234", "term_zyxwvuts9876"

    async def route(project_ref, action, payload):
        streamed.append(dict(payload))
        if payload["terminal_id"] in forgotten:
            raise DomainError("work_agent_terminal_not_found", "gone")

    world.host.stream_for = lambda name: route if name == "agent-a" else None

    async def go():
        world.send(push("open", 1, worker_name="agent-a", mode="stream"))
        await settle(0.2)
        assert set(world.host.terminals) == {first}
        sent = len(streamed)
        await settle(0.3)
        assert len(streamed) == sent, "a quiet pane sends nothing"
        forgotten.add(first)
        world.send(push("open", 1, worker_name="agent-a", mode="stream", terminal_id=second))
        await settle(0.3)
        assert [p.get("code") for p in world.published if p.get("state") == "refused"] == [
            "work_agent_terminal_already_open"]
        assert first not in world.host.terminals, "asked for a screen, the board said not_found, it ended"
        world.send(push("open", 2, worker_name="agent-a", mode="stream", terminal_id=second))
        await settle(0.2)
        assert set(world.host.terminals) == {second}
        await world.host.aclose()

    run(go())
