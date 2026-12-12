"""W1183: the agent's terminal on the relay, with a fake tmux and a fake run record (no tmux, no board)."""

from __future__ import annotations

import asyncio
import base64
import hashlib
import logging
import os
import stat
import subprocess
from pathlib import Path
from types import SimpleNamespace

import pytest

from project_board.client import machine_terminal as mt
from project_board.contract.errors import DomainError

TID = "term_abcdefgh1234"
SCREEN_SECRET = "screen-secret-text"
TYPED_SECRET = "typed-secret-words"


def push(action: str, seq: int, **fields):
    return {"data": {"kind": mt.INPUT_KIND, "refs": {"project_ref": "work:project:p1"},
                     "payload": {"action": action, "terminal_id": TID, "seq": seq, **fields}}}


class FakeTmux(mt.TerminalTmux):
    def __init__(self):
        self.command = "claude"
        self.screen = f"hello {SCREEN_SECRET}"
        self.alive = True
        self.name = "claude-one"
        self.sent: list[tuple[str, str]] = []
        self.pastes: list[tuple[str, str]] = []
        self.cursor: tuple[int, int] | None = None
        self.sizes: list[tuple[int, int]] = []
        self.unsized: list[str] = []
        self.pane_modes: dict | None = None

    def has_session(self, target):
        return self.alive

    def name_of(self, session_id):
        return self.name if self.alive else ""

    def commands(self, session_id):
        return [self.command] if self.alive else []

    def runs(self, session_id, program):
        return self.alive and self.command == program

    def in_front(self, session_id, program):
        return self.alive and self.command == program

    def pane(self, session_id):
        if not self.alive:
            return None
        return (self.command, 80, 24) if self.cursor is None else (self.command, 80, 24, *self.cursor)

    def resize(self, session_id, cols, rows):
        self.sizes.append((cols, rows))
        return True

    def unsize(self, session_id):
        self.unsized.append(session_id)
        return True

    def capture(self, session_id, *, colours):
        return self.screen if self.alive else None

    def modes(self, session_id):
        return dict(self.pane_modes) if self.alive and self.pane_modes is not None else None

    def send_text(self, session_id, text):
        self.sent.append(("text", text))
        return True

    def send_key(self, session_id, key):
        self.sent.append(("key", key))
        return True

    def paste(self, session_id, buffer, text):
        self.pastes.append((buffer, text))
        return True


class FakeRecord:
    def __init__(self, rows):
        self.rows = rows

    def read(self):
        return dict(self.rows)


class FakeRunner:
    def __init__(self, root: Path, folder: Path, row=None):
        self.root = root
        self.row = row if row is not None else {"session_id": "$3", "name": "claude-one", "program": "claude",
                                                "folder": str(folder)}
        self.record = FakeRecord({"agent-a": self.row})

    def _channel(self, worker_name):
        if worker_name != "agent-a":
            raise DomainError("work_agent_not_recorded_here", "no")
        return SimpleNamespace(worker_name=worker_name, runtime_kind="claude-code", working_directory="")

    def _known(self, channel):
        return channel.worker_name, dict(self.row)

    def _inside_root(self, path):
        return bool(path) and str(path).startswith(str(self.root))


class World:
    def __init__(self, tmp_path: Path, row=None, refuse_screen: str = ""):
        self.root = tmp_path / "agents"
        self.folder = self.root / "claude-1"
        self.folder.mkdir(parents=True)
        self.tmux = FakeTmux()
        self.published: list[dict] = []
        self.refuse_screen = refuse_screen
        runner = FakeRunner(self.root, self.folder, row)

        async def publish(project_ref, action, payload):
            assert (project_ref, action) == ("work:project:p1", mt.SCREEN_ACTION)
            self.published.append(dict(payload))
            if self.refuse_screen:
                raise DomainError(self.refuse_screen, "refused")

        self.host = mt.TerminalHost(SimpleNamespace(), lambda name: publish if name == "agent-a" else None,
                                    tmux=self.tmux, runner=lambda host: runner, capture_seconds=0.01)

    def send(self, event):
        assert self.host.on_input("agent-a", "work:project:p1", event) is True

    def frames(self):
        return [p for p in self.published if p["state"] == "frame"]


def run(coro):
    return asyncio.run(coro)


async def settle(seconds: float = 0.08):
    await asyncio.sleep(seconds)


# --- what may pass ----------------------------------------------------------------------------------------------

def test_typed_text_drops_control_characters_and_paste_keeps_only_newline_and_tab():
    assert mt.typed_text("a\x1b[2Jb\nc\td\x7f") == "a[2Jbcd"
    assert mt.pasted_text("one\ntwo\tthree\x1b[201~four\x7f\r") == "one\ntwo\tthree[201~four"


@pytest.mark.parametrize("page_name, expected", [
    ("Report (1).PDF", "paste-0a1b2c3d-report-1.pdf"),
    ("../../etc/passwd", "paste-0a1b2c3d-passwd"),
    (".bashrc", "paste-0a1b2c3d.bashrc"),
    ("run.sh", "paste-0a1b2c3d-run.sh"),
    ("", "paste-0a1b2c3d"),
    ("..", "paste-0a1b2c3d"),
    ("C:\\Users\\x\\shot.png", "paste-0a1b2c3d-shot.png"),
])
def test_the_saved_name_is_the_relays_and_never_a_path(page_name, expected):
    name = mt.saved_name(page_name, "0a1b2c3d")
    assert name == expected
    assert "/" not in name and not name.startswith(".") and ".." not in name


@pytest.mark.parametrize("payload, code", [
    ({"action": "jump", "terminal_id": TID, "seq": 1}, "work_agent_terminal_input_invalid"),
    ({"action": "keys", "terminal_id": "x", "seq": 1}, "work_agent_terminal_input_invalid"),
    ({"action": "keys", "terminal_id": TID, "seq": 0}, "work_agent_terminal_input_invalid"),
    ({"action": "keys", "terminal_id": TID, "seq": 2, "key": "C-z"}, "work_agent_terminal_key_unknown"),
    ({"action": "keys", "terminal_id": TID, "seq": 2, "text": "a" * (mt.KEYS_MAX + 1)},
     "work_agent_terminal_keys_too_large"),
    ({"action": "file", "terminal_id": TID, "seq": 2, "file_id": "f1", "part": 1, "parts": 1,
      "size": mt.FILE_MAX + 1, "sha256": "0" * 64, "data": ""}, "work_agent_terminal_file_too_large"),
    ({"action": "file", "terminal_id": TID, "seq": 2, "file_id": "f1", "part": 1, "parts": 1, "size": 3,
      "sha256": "nope", "data": ""}, "work_agent_terminal_input_invalid"),
    ({"action": "paste", "terminal_id": TID, "seq": 2, "paste_id": "p", "part": 3, "parts": 2, "text": ""},
     "work_agent_terminal_input_invalid"),
])
def test_a_malformed_input_is_refused_by_code(payload, code):
    with pytest.raises(DomainError) as refused:
        mt.input_from({"data": {"kind": mt.INPUT_KIND, "payload": payload}})
    assert refused.value.code == code


def test_another_kind_is_not_consumed():
    world_host = mt.TerminalHost(SimpleNamespace(), lambda name: None, tmux=FakeTmux(),
                                 runner=lambda host: FakeRunner(Path("/x"), Path("/x/y")))

    async def go():
        return world_host.on_input("a", "work:project:p1", {"data": {"kind": "core.view.input"}})

    assert run(go()) is False


# --- open, screen, pause ----------------------------------------------------------------------------------------

def test_open_sends_the_screen_once_then_only_when_it_changes(tmp_path):
    world = World(tmp_path)

    async def go():
        world.send(push("open", 1, worker_name="agent-a"))
        await settle()
        assert len(world.frames()) == 1
        first = world.frames()[0]
        assert first["text"] == world.tmux.screen and (first["cols"], first["rows"]) == (80, 24)
        world.tmux.screen = "changed"
        await settle()
        assert [f["text"] for f in world.frames()] == [first["text"], "changed"]
        await world.host.aclose()

    run(go())


def test_a_frame_over_the_cap_goes_plain_then_refused(tmp_path, monkeypatch):
    world = World(tmp_path)
    monkeypatch.setattr(mt, "FRAME_MAX", 10)
    world.tmux.screen = "x" * 50

    async def go():
        world.send(push("open", 1, worker_name="agent-a"))
        await settle()
        assert [p["state"] for p in world.published] == ["refused"]
        assert world.published[0]["code"] == "work_agent_terminal_screen_too_large"
        await world.host.aclose()

    run(go())


def test_paused_sends_no_screen_and_refuses_keys_then_resumes(tmp_path):
    world = World(tmp_path)

    async def go():
        world.send(push("open", 1, worker_name="agent-a"))
        await settle()
        world.tmux.command = "sudo"
        await settle()
        paused = [p for p in world.published if p["state"] == "paused"]
        assert len(paused) == 1 and "text" not in paused[0]
        world.send(push("keys", 2, text="password", key="Enter"))
        await settle()
        assert world.tmux.sent == []
        world.tmux.command = "claude"
        world.tmux.screen = "back"
        await settle()
        assert world.frames()[-1]["text"] == "back"
        await world.host.aclose()

    run(go())


def test_an_agent_not_started_from_the_board_or_not_running_is_refused(tmp_path):
    world = World(tmp_path, row={})

    async def go():
        world.send(push("open", 1, worker_name="agent-a"))
        await settle()
        assert world.published == [{"terminal_id": TID, "state": "refused",
                                    "code": "work_agent_terminal_agent_unknown"}]

    run(go())
    world = World(tmp_path / "b")
    world.tmux.name = "someone-else"   # $N reused after a reboot

    async def go2():
        world.send(push("open", 1, worker_name="agent-a"))
        await settle()
        assert world.published[0]["code"] == "work_agent_terminal_agent_not_running"
        assert world.host.terminals == {}

    run(go2())


def test_an_agent_the_board_stopped_is_refused_as_not_running(tmp_path):
    world = World(tmp_path, row={"stopped_at": "2026-12-09T15:30:00Z"})

    async def go():
        world.send(push("open", 1, worker_name="agent-a"))
        await settle()
        assert world.published == [{"terminal_id": TID, "state": "refused",
                                    "code": "work_agent_terminal_agent_not_running"}]
        assert world.host.terminals == {}

    run(go())


def test_the_session_ending_ends_the_terminal(tmp_path):
    world = World(tmp_path)

    async def go():
        world.send(push("open", 1, worker_name="agent-a"))
        await settle()
        world.tmux.alive = False
        await settle()
        assert world.published[-1] == {"terminal_id": TID, "state": "ended",
                                       "code": "work_agent_terminal_agent_not_running"}
        assert world.host.terminals == {}

    run(go())


def test_a_screen_refused_as_not_found_ends_the_terminal(tmp_path):
    world = World(tmp_path, refuse_screen="work_agent_terminal_not_found")

    async def go():
        world.send(push("open", 1, worker_name="agent-a"))
        await settle()
        assert world.host.terminals == {}

    run(go())


# --- keys in order ----------------------------------------------------------------------------------------------

def test_keys_go_in_seq_order_a_repeat_is_dropped(tmp_path):
    world = World(tmp_path)

    async def go():
        world.send(push("open", 1, worker_name="agent-a"))
        await settle(0.03)
        world.send(push("keys", 3, text="b"))
        world.send(push("keys", 2, text="a"))
        world.send(push("keys", 2, text="a"))
        world.send(push("keys", 4, key="Enter"))
        await settle()
        assert world.tmux.sent == [("text", "a"), ("text", "b"), ("key", "Enter")]
        await world.host.aclose()

    run(go())


def test_a_gap_waits_then_later_keys_go_on(tmp_path, monkeypatch):
    monkeypatch.setattr(mt, "GAP_SECONDS", 0.05)
    world = World(tmp_path)

    async def go():
        world.send(push("open", 1, worker_name="agent-a"))
        await settle(0.03)
        world.send(push("keys", 3, text="late"))
        await settle(0.02)
        assert world.tmux.sent == []
        await settle(0.1)
        assert world.tmux.sent == [("text", "late")]
        await world.host.aclose()

    run(go())


def test_another_agents_channel_cannot_type_into_this_terminal(tmp_path):
    world = World(tmp_path)

    async def go():
        world.send(push("open", 1, worker_name="agent-a"))
        await settle(0.03)
        assert world.host.on_input("someone-else", "work:project:p1", push("keys", 2, text="x")) is True
        await settle()
        assert world.tmux.sent == []
        await world.host.aclose()

    run(go())


# --- paste ------------------------------------------------------------------------------------------------------

def test_a_paste_in_parts_is_pasted_once_bracketed_without_escape(tmp_path):
    world = World(tmp_path)

    async def go():
        world.send(push("open", 1, worker_name="agent-a"))
        await settle(0.03)
        world.send(push("paste", 3, paste_id="p1", part=2, parts=2, text="two\x1b[201~\n"))
        world.send(push("paste", 2, paste_id="p1", part=1, parts=2, text="one\n"))
        await settle()
        [(buffer, text)] = world.tmux.pastes
        assert text == "one\ntwo[201~\n" and buffer.startswith("pb-paste-")
        await world.host.aclose()

    run(go())


def test_a_paste_over_the_cap_is_refused(tmp_path, monkeypatch):
    monkeypatch.setattr(mt, "PASTE_MAX", 8)
    world = World(tmp_path)

    async def go():
        world.send(push("open", 1, worker_name="agent-a"))
        await settle(0.03)
        world.send(push("paste", 2, paste_id="p1", part=1, parts=2, text="123456789"))
        world.send(push("paste", 3, paste_id="p1", part=2, parts=2, text="x"))
        await settle()
        assert world.tmux.pastes == []
        await world.host.aclose()

    run(go())


# --- files ------------------------------------------------------------------------------------------------------

def file_pushes(content: bytes, name: str, start_seq: int, *, part_size: int = 4, sha: str | None = None):
    chunks = [content[i:i + part_size] for i in range(0, len(content), part_size)]
    digest = sha or hashlib.sha256(content).hexdigest()
    return [push("file", start_seq + n, file_id="f1", name=name, part=n + 1, parts=len(chunks), size=len(content),
                 sha256=digest, data=base64.b64encode(chunk).decode()) for n, chunk in enumerate(chunks)]


def test_a_file_is_saved_0600_in_the_paste_folder_its_path_typed_and_removed_on_close(tmp_path):
    world = World(tmp_path)
    content = b"#!/bin/sh\necho hi\n"

    async def go():
        world.send(push("open", 1, worker_name="agent-a"))
        await settle(0.03)
        for event in file_pushes(content, "../run.sh", 2):
            world.send(event)
        await settle()
        [(kind, typed)] = world.tmux.sent
        assert kind == "text" and "\n" not in typed
        saved = Path(typed)
        assert saved.parent == world.folder / ".pb-paste" and saved.name.endswith("-run.sh")
        assert saved.read_bytes() == content
        assert stat.S_IMODE(saved.stat().st_mode) == 0o600
        assert stat.S_IMODE(saved.parent.stat().st_mode) == 0o700
        world.send(push("close", 2 + len(file_pushes(content, "x", 0)), reason="closed"))
        await settle()
        assert not saved.exists() and world.host.terminals == {}

    run(go())


def test_a_file_whose_hash_does_not_match_writes_nothing(tmp_path):
    world = World(tmp_path)

    async def go():
        world.send(push("open", 1, worker_name="agent-a"))
        await settle(0.03)
        for event in file_pushes(b"content", "a.txt", 2, sha="0" * 64):
            world.send(event)
        await settle()
        assert world.tmux.sent == []
        assert not (world.folder / ".pb-paste").exists() or not list((world.folder / ".pb-paste").iterdir())
        await world.host.aclose()

    run(go())


def test_a_paste_folder_that_is_a_link_is_refused(tmp_path):
    world = World(tmp_path)
    elsewhere = tmp_path / "elsewhere"
    elsewhere.mkdir()
    os.symlink(elsewhere, world.folder / ".pb-paste")

    async def go():
        world.send(push("open", 1, worker_name="agent-a"))
        await settle(0.03)
        for event in file_pushes(b"data", "a.txt", 2):
            world.send(event)
        await settle()
        assert world.tmux.sent == [] and list(elsewhere.iterdir()) == []
        await world.host.aclose()

    run(go())


def test_files_past_the_per_open_count_are_refused(tmp_path, monkeypatch):
    monkeypatch.setattr(mt, "FILES_PER_OPEN", 1)
    world = World(tmp_path)

    async def go():
        world.send(push("open", 1, worker_name="agent-a"))
        await settle(0.03)
        first = file_pushes(b"one", "a.txt", 2, part_size=8)
        for event in first:
            world.send(event)
        await settle()
        second = [{**e, "data": {**e["data"], "payload": {**e["data"]["payload"], "file_id": "f2"}}}
                  for e in file_pushes(b"two", "b.txt", 2 + len(first), part_size=8)]
        for event in second:
            world.send(event)
        await settle()
        assert len(world.tmux.sent) == 1
        await world.host.aclose()

    run(go())


def test_the_start_sweep_removes_only_pasted_files(tmp_path):
    world = World(tmp_path)
    paste = world.folder / ".pb-paste"
    paste.mkdir()
    (paste / "paste-0a1b2c3d-x.txt").write_text("left")
    (paste / "keep.txt").write_text("mine")
    assert world.host.sweep() == 1
    assert sorted(p.name for p in paste.iterdir()) == ["keep.txt"]


# --- logs -------------------------------------------------------------------------------------------------------

def test_no_screen_typed_text_or_file_name_reaches_a_log(tmp_path, caplog):
    caplog.set_level(logging.DEBUG)
    world = World(tmp_path)

    async def go():
        world.send(push("open", 1, worker_name="agent-a"))
        await settle(0.03)
        world.send(push("keys", 2, text=TYPED_SECRET))
        for event in file_pushes(b"payload-bytes", "private-name.txt", 3):
            world.send(event)
        await settle()
        await world.host.aclose()

    run(go())
    logged = caplog.text
    for secret in (SCREEN_SECRET, TYPED_SECRET, "private-name", "payload-bytes"):
        assert secret not in logged


# --- the relay's channel hook -----------------------------------------------------------------------------------

def test_each_project_channel_hooks_terminal_inputs_into_the_machines_terminal_host(tmp_path, monkeypatch):
    import dataclasses

    from project_board.client import relay
    from test_w875_push_claim import RecordingBoard
    from test_project_files import FILES, _host, _seeded_remote

    identity, field, config, _workspace = _host(tmp_path, monkeypatch)
    remote = _seeded_remote(tmp_path / "remotes", "applications", {"docs/release-notes.md": "# Notes\n"})
    board = RecordingBoard(identity.worker_name, remote, files=FILES)
    seen: list[tuple[str, str, dict]] = []
    config = dataclasses.replace(config, project_id="p1")
    relay.ProblemBoardHostRelayAdapter(config=config, field=field, client=board,
                                       terminal_input=lambda name, ref, event: seen.append((name, ref, event)) or True)
    hook = board.hooks[f"{mt.HOOK_PREFIX}work:project:p1"]
    event = push("keys", 2, text="x")
    assert hook(event) is True
    assert hook({"data": {"kind": "control.available"}}) is False
    assert seen == [(config.worker_name, "work:project:p1", event)]


def test_files_still_arriving_are_capped_per_terminal(tmp_path, monkeypatch):
    monkeypatch.setattr(mt, "FILES_IN_TRANSIT", 1)
    world = World(tmp_path)

    async def go():
        world.send(push("open", 1, worker_name="agent-a"))
        await settle(0.03)
        first = file_pushes(b"0123456789", "a.txt", 2, part_size=4)
        world.send(first[0])   # part 1 of 3: still arriving
        second = [{**e, "data": {**e["data"], "payload": {**e["data"]["payload"], "file_id": "f2"}}}
                  for e in file_pushes(b"xy", "b.txt", 3, part_size=8)]
        world.send(second[0])
        for n, event in enumerate(first[1:]):
            event["data"]["payload"]["seq"] = 4 + n
            world.send(event)
        await settle()
        terminal = next(iter(world.host.terminals.values()))
        assert len(terminal.saved) == 1 and terminal.saved[0].endswith("-a.txt")
        await world.host.aclose()

    run(go())


def test_an_unchanged_screen_is_sent_again_after_the_refresh_interval(tmp_path, monkeypatch):
    monkeypatch.setattr(mt, "REFRESH_SECONDS", 0.05)
    world = World(tmp_path)

    async def go():
        world.send(push("open", 1, worker_name="agent-a"))
        await settle(0.2)
        texts = [f["text"] for f in world.frames()]
        assert len(texts) >= 2 and set(texts) == {world.tmux.screen}
        await world.host.aclose()

    run(go())


def test_the_terminal_keys_include_the_editing_ones_and_never_suspend_freeze_or_quit():
    # the operator, 7 Dec 2026 (relayed on W1183): the terminal "should be like in terminal"
    for key in ("C-d", "C-r", "C-a", "C-e", "C-k", "C-l", "C-u", "C-w", "PPage", "NPage", "Home", "End", "DC",
                "M-Enter"):
        assert key in mt.KEYS, key
    for key in ("C-z", "C-s", "C-q", "C-\\", "C-x", "M-x", "F1"):
        assert key not in mt.KEYS, key
        with pytest.raises(DomainError) as refused:
            mt.input_from(push("keys", 2, key=key))
        assert refused.value.code == "work_agent_terminal_key_unknown"


@pytest.mark.parametrize("cols,rows", [(19, 24), (401, 24), (80, 4), (80, 201), ("80", None), (True, 24)])
def test_a_resize_outside_the_bounds_is_refused(cols, rows):
    with pytest.raises(DomainError) as refused:
        mt.input_from(push("resize", 2, cols=cols, rows=rows))
    assert refused.value.code == "work_agent_terminal_input_invalid"


def test_a_resize_fits_the_agents_window_in_order_and_sends_the_screen_at_once(tmp_path):
    world = World(tmp_path)

    async def go():
        world.send(push("open", 1, worker_name="agent-a"))
        await settle(0.03)
        sent = len(world.frames())
        world.send(push("resize", 2, cols=120, rows=40))
        world.send(push("keys", 3, key="C-r"))
        await settle()
        assert world.tmux.sizes == [(120, 40)]
        assert world.tmux.sent == [("key", "C-r")]
        assert len(world.frames()) > sent      # the unchanged screen goes again, at the new size
        await world.host.aclose()

    run(go())


def test_resizes_that_follow_within_the_settle_window_apply_only_the_last_and_the_same_size_does_nothing(tmp_path):
    world = World(tmp_path)

    async def go():
        world.send(push("open", 1, worker_name="agent-a"))
        await settle(0.03)
        world.send(push("resize", 2, cols=120, rows=40))       # at once
        world.send(push("resize", 3, cols=100, rows=30))       # views fighting over the size: these wait
        world.send(push("resize", 4, cols=90, rows=25))
        world.send(push("resize", 5, cols=110, rows=35))
        await settle(0.03)
        assert world.tmux.sizes == [(120, 40)]
        await settle(mt.RESIZE_SETTLE_SECONDS + 0.05)
        assert world.tmux.sizes == [(120, 40), (110, 35)]       # only the last one, when the window ended
        await settle(mt.RESIZE_SETTLE_SECONDS)
        world.send(push("resize", 6, cols=110, rows=35))       # the size already there
        await settle()
        assert world.tmux.sizes == [(120, 40), (110, 35)]
        await world.host.aclose()

    run(go())


def test_a_failing_whole_screen_is_retried_at_the_front_pace_not_in_a_tight_loop(tmp_path):
    from types import SimpleNamespace as NS
    from project_board.client import terminal_stream as ts

    world = World(tmp_path)

    async def no_screen():
        return None

    async def send(payload):
        return True

    chunks = ts.ChunkQueue(send=send, full_screen=no_screen, clock=world.host.clock, wall=lambda: 1.5)

    async def go():
        chunks.resync()
        await chunks.flush()                     # the capture fails: the screen stays due
        assert chunks.need_screen and not chunks.capped and chunks.screen_in() is None
        terminal = NS(chunks=chunks, waiting=False, room_joined=False, stream_retry_at=0.0)
        assert world.host._stream_wait(terminal) >= mt.STREAM_FRONT_SECONDS

    run(go())


def test_a_resize_while_paused_does_nothing(tmp_path):
    world = World(tmp_path)

    async def go():
        world.send(push("open", 1, worker_name="agent-a"))
        await settle(0.03)
        world.tmux.command = "sudo"
        world.send(push("resize", 2, cols=100, rows=30))
        await settle()
        assert world.tmux.sizes == []
        await world.host.aclose()

    run(go())


def test_the_frame_carries_the_cursor_and_a_cursor_move_alone_sends_a_frame(tmp_path):
    world = World(tmp_path)
    world.tmux.cursor = (3, 1)

    async def go():
        world.send(push("open", 1, worker_name="agent-a"))
        await settle(0.03)
        assert (world.frames()[-1]["cursor_x"], world.frames()[-1]["cursor_y"]) == (3, 1)
        before = len(world.frames())
        world.tmux.cursor = (4, 1)
        await settle(0.03)
        assert len(world.frames()) > before and world.frames()[-1]["cursor_x"] == 4
        world.tmux.cursor = (5, 99)            # off the pane: no cursor sent
        await settle(0.03)
        assert "cursor_y" not in world.frames()[-1]
        await world.host.aclose()

    run(go())


def test_the_pane_query_reads_the_cursor_and_the_resize_argv_is_fixed():
    calls = []

    def fake(argv, stdin=None):
        calls.append(list(argv))
        out = "claude\t80\t24\t7\t2\n" if argv[1] == "display-message" else ""
        return SimpleNamespace(returncode=0, stdout=out, stderr="")

    tmux = mt.TerminalTmux(fake)
    assert tmux.pane("$3") == ("claude", 80, 24, 7, 2)
    assert tmux.resize("$3", 120, 40) is True
    assert calls[-1] == ["tmux", "resize-window", "-t", "$3", "-x", "120", "-y", "40"]
    assert tmux.unsize("$3") is True
    assert calls[-1] == ["tmux", "set-option", "-w", "-u", "-t", "$3", "window-size"]


@pytest.mark.parametrize("ending", ["close", "relay_stop", "session_gone"])
def test_the_window_gets_its_own_size_back_when_a_resized_terminal_ends(tmp_path, ending):
    # claude-e-main's review: resize-window leaves window-size manual, so a later `tmux attach` would keep the page's size
    world = World(tmp_path)

    async def go():
        world.send(push("open", 1, worker_name="agent-a"))
        await settle(0.03)
        world.send(push("resize", 2, cols=120, rows=40))
        await settle()
        assert world.tmux.unsized == []
        if ending == "close":
            world.send(push("close", 3, reason="closed"))
            await settle()
        elif ending == "session_gone":
            world.tmux.alive = False
            await settle(0.05)
        await world.host.aclose()
        assert world.tmux.unsized == ["$3"]

    run(go())


def test_a_terminal_never_resized_leaves_the_window_option_alone(tmp_path):
    world = World(tmp_path)

    async def go():
        world.send(push("open", 1, worker_name="agent-a"))
        await settle(0.03)
        world.send(push("close", 2, reason="closed"))
        await settle()
        await world.host.aclose()
        assert world.tmux.unsized == []

    run(go())


# --- W1177 sign-in: the person's own sign-in Run, through the machine's Card ------------------------------------------

RID = "ar_signin12345"


class SignInRunner(FakeRunner):
    def __init__(self, root: Path, folder: Path):
        super().__init__(root, folder)
        self.held = {RID: {"key": "run:ana-claude", "session_id": "$7", "name": "ana-claude", "program": "claude",
                           "project_ref": "work:project:p1"}}

    def held_sign_ins(self):
        return dict(self.held)


class SignInWorld:
    def __init__(self, tmp_path: Path):
        root = tmp_path / "agents"
        folder = root / "claude-1"
        folder.mkdir(parents=True)
        self.tmux = FakeTmux()
        self.tmux.name = "ana-claude"
        self.runner = SignInRunner(root, folder)
        self.published: list[tuple[str, dict]] = []
        self.clock = [100.0]

        def route(name):
            async def publish(project_ref, action, payload):
                assert (project_ref, action) == ("work:project:p1", mt.SCREEN_ACTION)
                self.published.append((name, dict(payload)))
            return publish if name in (mt.SIGN_IN_KEY, "agent-a") else None

        self.host = mt.TerminalHost(SimpleNamespace(), route, tmux=self.tmux, runner=lambda host: self.runner,
                                    capture_seconds=0.01, clock=lambda: self.clock[0])

    def machine(self, event):
        assert self.host.on_sign_in_input(event) is True

    def frames(self):
        return [(name, p) for name, p in self.published if p.get("state") == "frame"]


def test_sign_in_terminal_opens_only_for_a_held_sign_in_and_its_screen_leaves_with_the_machines_card(tmp_path):
    world = SignInWorld(tmp_path)

    async def go():
        world.machine(push("open", 1, worker_name="ana-claude", request_id=RID))
        await settle()
        assert world.frames() and {name for name, _ in world.frames()} == {mt.SIGN_IN_KEY}
        world.machine(push("keys", 2, text="y"))
        await settle()
        assert ("text", "y") in world.tmux.sent
        await world.host.aclose()

    run(go())


def test_sign_in_terminal_for_a_request_not_held_or_another_run_or_project_opens_nothing(tmp_path):
    world = SignInWorld(tmp_path)

    async def go():
        world.machine(push("open", 1, worker_name="ana-claude", request_id="ar_notheld1234"))
        world.machine(push("open", 1, worker_name="bo-claude", request_id=RID) | {})
        await settle()
        assert not world.frames() and not world.host.terminals
        refused = [p.get("code") for _, p in world.published if p.get("state") == "refused"]
        assert refused and set(refused) == {"work_agent_terminal_sign_in_not_held"}
        await world.host.aclose()

    run(go())


def test_an_agents_channel_never_opens_a_sign_in_and_the_machines_card_opens_nothing_else(tmp_path, caplog):
    world = SignInWorld(tmp_path)
    caplog.set_level(logging.INFO, logger=mt.logger.name)

    async def go():
        assert world.host.on_input("agent-a", "work:project:p1",
                                   push("open", 1, worker_name="agent-a", request_id=RID)) is True
        world.machine(push("open", 1, worker_name="agent-a"))
        await settle()
        assert not world.host.terminals and not world.published
        await world.host.aclose()

    run(go())
    assert caplog.text.count("work_agent_terminal_wrong_agent") == 2


def test_another_channels_input_never_reaches_the_sign_in_terminal(tmp_path):
    world = SignInWorld(tmp_path)

    async def go():
        world.machine(push("open", 1, worker_name="ana-claude", request_id=RID))
        await settle()
        assert world.host.on_input("agent-a", "work:project:p1", push("keys", 2, text="z")) is True
        await settle()
        assert ("text", "z") not in world.tmux.sent
        await world.host.aclose()

    run(go())


def test_once_the_login_is_done_or_its_time_is_up_nothing_more_is_applied_or_shown(tmp_path):
    world = SignInWorld(tmp_path)

    async def go():
        world.machine(push("open", 1, worker_name="ana-claude", request_id=RID))
        await settle()
        world.runner.held = {}                       # the account check passed, or the 15 minutes are over
        world.clock[0] += mt.HELD_CHECK_SECONDS + 1
        world.published.clear()
        world.machine(push("keys", 2, text="late"))
        await settle()
        assert ("text", "late") not in world.tmux.sent
        assert not world.host.terminals
        assert not world.frames()
        await world.host.aclose()

    run(go())


def test_a_sign_in_terminal_takes_no_files_and_ends_when_the_machines_connection_closes(tmp_path):
    world = SignInWorld(tmp_path)
    data = base64.b64encode(b"abc").decode()

    async def go():
        world.machine(push("open", 1, worker_name="ana-claude", request_id=RID))
        await settle()
        world.machine(push("file", 2, file_id="f1", part=1, parts=1, size=3,
                           sha256=hashlib.sha256(b"abc").hexdigest(), data=data, name="a.txt"))
        await settle()
        assert not list(tmp_path.rglob("paste-*"))
        assert world.host.terminals
        await world.host.end_sign_ins()
        assert not world.host.terminals
        await world.host.aclose()

    run(go())


def test_an_open_with_a_malformed_request_id_is_refused():
    with pytest.raises(DomainError) as refused:
        mt.input_from(push("open", 1, worker_name="ana-claude", request_id="../x"))
    assert refused.value.code == "work_agent_terminal_input_invalid"


# --- scrolling back -------------------------------------------------------------------------------------------------

def test_history_reads_the_asked_lines_above_the_screen_and_nothing_past_the_oldest():
    import subprocess

    calls = []

    def run_tmux(argv, stdin=None):
        calls.append(list(argv))
        out = "1200\n" if "display-message" in argv else "older lines\n"
        return subprocess.CompletedProcess(argv, 0, stdout=out, stderr="")

    tmux = mt.TerminalTmux(run=run_tmux)
    assert tmux.history("$3", 0, 500, colours=True) == ("older lines\n", 1200, 500)
    assert calls[-1] == ["tmux", "capture-pane", "-p", "-e", "-S", "-500", "-E", "-1", "-t", "$3"]
    # near the oldest line: what there is
    assert tmux.history("$3", 1000, 500, colours=False) == ("older lines\n", 1200, 200)
    assert calls[-1] == ["tmux", "capture-pane", "-p", "-S", "-1200", "-E", "-1001", "-t", "$3"]
    # past it: nothing, and no capture
    calls.clear()
    assert tmux.history("$3", 1200, 500, colours=True) == ("", 1200, 0)
    assert [c[1] for c in calls] == ["display-message"]


@pytest.mark.parametrize("fields", [{"before": 0, "count": 0}, {"before": 0, "count": mt.HISTORY_CHUNK + 1},
                                    {"before": -1, "count": 10}, {"before": mt.HISTORY_LINES + 1, "count": 10},
                                    {"count": 10}])
def test_a_malformed_history_ask_is_refused(fields):
    with pytest.raises(DomainError) as refused:
        mt.input_from(push("history", 2, **fields))
    assert refused.value.code == "work_agent_terminal_input_invalid"


class HistoryTmux(FakeTmux):
    def __init__(self):
        super().__init__()
        self.size = 300
        self.asked: list[tuple[int, int, bool]] = []

    def history(self, session_id, before, count, *, colours):
        self.asked.append((before, count, colours))
        if not self.alive:
            return None
        given = max(0, min(before + count, self.size) - before)
        line = "\x1b[31mred\x1b[0m line\n" if colours else "red line\n"
        return line * given, self.size, given


def _history_world(tmp_path):
    world = World(tmp_path)
    world.tmux = HistoryTmux()
    world.host.tmux = world.tmux
    return world


def test_scrolling_back_sends_the_lines_to_the_page_and_nothing_to_the_agent(tmp_path):
    world = _history_world(tmp_path)

    async def go():
        world.send(push("open", 1, worker_name="agent-a"))
        await settle()
        world.send(push("history", 2, before=0, count=100))
        await settle()
        answers = [p for p in world.published if p["state"] == "history"]
        assert len(answers) == 1
        assert {k: answers[0][k] for k in ("terminal_id", "before", "count", "history_size")} == {
            "terminal_id": TID, "before": 0, "count": 100, "history_size": 300}
        assert answers[0]["text"].count("\n") == 100 and "\x1b[31m" in answers[0]["text"]
        assert world.tmux.sent == [] and world.tmux.pastes == []
        await world.host.aclose()

    run(go())


def test_history_over_the_cap_goes_plain_then_fewer_lines(tmp_path, monkeypatch):
    world = _history_world(tmp_path)
    monkeypatch.setattr(mt, "FRAME_MAX", 9 * 40)   # 40 plain lines fit, 100 coloured don't

    async def go():
        world.send(push("open", 1, worker_name="agent-a"))
        await settle()
        world.published.clear()
        world.send(push("history", 2, before=0, count=100))
        await settle()
        answer = [p for p in world.published if p["state"] == "history"][-1]
        assert world.tmux.asked == [(0, 100, True), (0, 100, False), (0, 50, False), (0, 25, False)]
        assert answer["count"] == 25 and "\x1b" not in answer["text"]
        await world.host.aclose()

    run(go())


def test_no_history_while_paused(tmp_path):
    world = _history_world(tmp_path)

    async def go():
        world.send(push("open", 1, worker_name="agent-a"))
        await settle()
        world.tmux.command = "sudo"
        await settle()
        world.send(push("history", 2, before=0, count=100))
        await settle()
        assert [p for p in world.published if p["state"] == "history"] == [] and world.tmux.asked == []
        await world.host.aclose()

    run(go())


# --- W1258: an open terminal survives a relay restart -------------------------------------------------------------

def test_after_a_restart_the_boards_renewed_open_reattaches_and_keys_go_on_from_its_seq(tmp_path, monkeypatch):
    """The board pushes the open again with every renewal, numbered with the last seq it used. A relay that restarted
    (a new TerminalHost, nothing of the terminal kept) opens it afresh on the same tmux session and sends a screen;
    the next keys go at once, never waiting out a gap."""

    monkeypatch.setattr(mt, "GAP_SECONDS", 5.0)   # a gap wait would show as keys not sent within the test
    world = World(tmp_path)

    async def go():
        world.send(push("open", 1, worker_name="agent-a"))
        world.send(push("keys", 2, text="before"))
        await settle()
        assert world.tmux.sent == [("text", "before")]
        await world.host.aclose()                  # the relay stops; the tmux session goes on
        published = len(world.published)
        restarted = World.__new__(World)
        restarted.__dict__.update(world.__dict__)
        runner = world.host.runner

        async def publish(project_ref, action, payload):
            world.published.append(dict(payload))

        restarted.host = mt.TerminalHost(SimpleNamespace(), lambda name: publish if name == "agent-a" else None,
                                         tmux=world.tmux, runner=lambda host: runner, capture_seconds=0.01)
        restarted.send(push("open", 7, worker_name="agent-a"))   # the renewal's open, seq 7 last used
        restarted.send(push("open", 7, worker_name="agent-a"))   # the next renewal: a repeat, nothing new
        await settle(0.03)
        restarted.send(push("keys", 8, text="after"))
        await settle()
        assert world.tmux.sent == [("text", "before"), ("text", "after")]
        assert any(p["state"] == "frame" for p in world.published[published:])
        assert list(restarted.host.terminals) == [TID]
        await restarted.host.aclose()

    run(go())


def test_a_stopping_relay_tells_each_open_terminal_its_machine_is_reconnecting_within_a_bound(tmp_path):
    world = World(tmp_path)

    async def go():
        world.send(push("open", 1, worker_name="agent-a"))
        await settle()
        assert await world.host.farewell() == 1
        notice = world.published[-1]
        assert notice == {"terminal_id": TID, "state": "unavailable", "code": "work_agent_terminal_machine_reconnecting"}
        await world.host.aclose()
        assert await world.host.farewell() == 0    # nothing open: nothing said

    run(go())


def test_a_farewell_that_cannot_reach_the_board_never_holds_the_stop(tmp_path):
    world = World(tmp_path)

    async def go():
        world.send(push("open", 1, worker_name="agent-a"))
        await settle()

        async def hangs(project_ref, action, payload):
            await asyncio.sleep(30)

        world.host.publish_for = lambda name: hangs
        started = asyncio.get_running_loop().time()
        assert await world.host.farewell(timeout=0.1) == 0
        assert asyncio.get_running_loop().time() - started < 1.0
        await world.host.aclose()

    run(go())


# --- the program's terminal modes travel with each whole screen ----------------------------------------------------
def test_the_modes_query_reads_the_mouse_cursor_and_alternate_screen_and_refuses_anything_else():
    answers = {"out": "1\t0\t0\t1\t0\t1\t1\n", "code": 0}

    def fake(argv, stdin=None):
        assert argv == ["tmux", "display-message", "-p", "-t", "$3", mt.MODES_FORMAT]
        return SimpleNamespace(returncode=answers["code"], stdout=answers["out"], stderr="")

    tmux = mt.TerminalTmux(fake)
    assert tmux.modes("$3") == {"mouse": "any", "mouse_sgr": True, "mouse_utf8": False, "cursor": True, "alternate": True}
    answers["out"] = "0\t1\t1\t0\t0\t0\t0\n"     # button-event wins over standard, as the program asked the most
    assert tmux.modes("$3")["mouse"] == "button"
    answers["out"] = "0\t0\t1\t0\t1\t1\t0\n"
    assert tmux.modes("$3") == {"mouse": "standard", "mouse_sgr": False, "mouse_utf8": True, "cursor": True,
                                "alternate": False}
    answers["out"] = "0\t0\t0\t0\t0\t1\t0\n"
    assert tmux.modes("$3")["mouse"] == "none"
    for bad in ("", "1\t0\n", "1\t0\t0\t1\t0\t1\tx\n", "#{mouse_any_flag}\t0\t0\t0\t0\t1\t0\n"):
        answers["out"] = bad
        assert tmux.modes("$3") is None, bad
    answers["out"], answers["code"] = "1\t0\t0\t1\t0\t1\t1\n", 1
    assert tmux.modes("$3") is None


def test_a_frame_carries_the_panes_modes_and_a_change_of_modes_alone_sends_a_frame(tmp_path):
    world = World(tmp_path)
    world.tmux.pane_modes = {"mouse": "none", "mouse_sgr": False, "mouse_utf8": False, "cursor": True, "alternate": False}

    async def go():
        world.send(push("open", 1, worker_name="agent-a"))
        await settle(0.03)
        assert world.frames()[-1]["modes"]["mouse"] == "none"
        before = len(world.frames())
        world.tmux.pane_modes = {**world.tmux.pane_modes, "mouse": "any", "mouse_sgr": True, "alternate": True}
        await settle(0.03)
        assert len(world.frames()) > before and world.frames()[-1]["modes"] == {
            "mouse": "any", "mouse_sgr": True, "mouse_utf8": False, "cursor": True, "alternate": True}
        world.tmux.pane_modes = None           # tmux can't say: the frame goes without modes
        await settle(0.03)
        assert "modes" not in world.frames()[-1]
        await world.host.aclose()

    run(go())


def test_the_streams_whole_screen_carries_the_panes_modes(tmp_path):
    world = World(tmp_path)
    world.tmux.pane_modes = {"mouse": "any", "mouse_sgr": True, "mouse_utf8": False, "cursor": False, "alternate": True}
    terminal = SimpleNamespace(session_id="$3")
    screen = world.host._full_screen(terminal)
    assert screen["modes"] == world.tmux.pane_modes and screen["raw"].startswith(b"\x1b[H\x1b[2J")
    world.tmux.pane_modes = None
    assert "modes" not in world.host._full_screen(terminal)
    # a tmux without the modes read (an older fake, a stand-in) still gives the screen
    world.host.tmux = SimpleNamespace(pane=world.tmux.pane, capture=world.tmux.capture)
    assert "modes" not in world.host._full_screen(terminal)


def test_the_pane_query_brings_the_modes_so_a_screen_takes_one_tmux_call():
    calls = []
    now = [100.0]

    def fake(argv, stdin=None):
        calls.append(list(argv))
        out = "claude\t80\t24\t7\t2\t1\t0\t0\t1\t0\t1\t1\n" if argv[-1] != mt.MODES_FORMAT else "0\t0\t0\t0\t0\t1\t0\n"
        return SimpleNamespace(returncode=0, stdout=out, stderr="")

    tmux = mt.TerminalTmux(fake)
    tmux.clock = lambda: now[0]
    assert tmux.pane("$3") == ("claude", 80, 24, 7, 2)
    assert calls[-1][-1].endswith(mt.MODES_FORMAT)
    assert tmux.modes("$3") == {"mouse": "any", "mouse_sgr": True, "mouse_utf8": False, "cursor": True, "alternate": True}
    assert len(calls) == 1, "the modes came with the pane"
    # taken once: the next modes() asks tmux itself
    assert tmux.modes("$3")["mouse"] == "none" and len(calls) == 2
    # another session's pane, or modes read later than a second after the pane, ask tmux too
    tmux.pane("$3")
    assert tmux.modes("$4")["mouse"] == "none" and len(calls) == 4
    now[0] += 1.5
    assert tmux.modes("$3")["mouse"] == "none" and len(calls) == 5
    # a pane read that fails, or brings no readable modes, leaves nothing to take
    tmux.pane("$3")
    calls_before = len(calls)

    def fails(argv, stdin=None):
        calls.append(list(argv))
        return SimpleNamespace(returncode=1, stdout="", stderr="")

    tmux._run_input = fails
    assert tmux.pane("$3") is None
    tmux._run_input = fake
    assert tmux.modes("$3")["mouse"] == "none" and len(calls) == calls_before + 2


def test_typed_text_goes_after_double_dash_so_a_leading_dash_is_never_a_flag():
    # The 12 Dec 2026 report: "- a bullet" pasted as one line went as typed text, and tmux read it as a flag.
    calls = []

    def run(argv, stdin=None):
        calls.append(list(argv))
        return subprocess.CompletedProcess(argv, 0, "", "")

    tmux = mt.TerminalTmux(run=run)
    assert tmux.send_text("$1", "- a bullet") is True
    assert calls == [["tmux", "send-keys", "-t", "$1", "-l", "--", "- a bullet"]]
    assert tmux.last_failure == ""


def test_a_refused_tmux_input_keeps_its_exit_code_and_first_error_line():
    def run(argv, stdin=None):
        return subprocess.CompletedProcess(argv, 1, "", "command too long\nmore\n")

    tmux = mt.TerminalTmux(run=run)
    assert tmux.send_text("$1", "x") is False
    assert tmux.last_failure == "rc=1 command too long"
    assert tmux.paste("$1", "pb-paste-1", "x") is False
    assert tmux.last_failure == "rc=1 command too long"
    assert tmux.send_key("$1", "NotAKey") is False
    assert tmux.last_failure == "key not allowed"
