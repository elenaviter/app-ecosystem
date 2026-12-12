"""W1183: the agent's terminal as a stream of the program's output, not screen copies (7 Dec 2026).

The operator, about 10:50Z: "we need data, not picture". The design is on W1183 (claude-test, 11:13Z, with claude-e-main's
GO and four conditions). The carrier, the operator at about 10:53Z: "for now yiu must use still databus".

:class:`OutputStream` reads what the program writes to its tmux pane, as it happens: ``tmux pipe-pane -O`` copies the
pane's output into a FIFO only this relay can open (mode 600, in a folder of mode 700). The relay holds that FIFO's own
write end open too, so its reader never sees end-of-file between writes. Bytes are kept in memory only until the next
send; nothing is written to disk or logged but sizes and timings.

:class:`ChunkQueue` turns the bytes into ordered messages for the board:

- ``screen``: a full screen (``capture-pane -e -p``) on open, resize, resync, and after a pause or a dropped burst;
- ``output``: the bytes as they came, base64 (a UTF-8 character split across reads stays intact), at most
  :data:`CHUNK_MAX` raw bytes each;

each with a ``seq`` that counts every message of the terminal from 1;

- ``tail``: the last ``seq`` sent, once the stream has been quiet :data:`TAIL_QUIET_SECONDS`, and again every
  :data:`TAIL_REPEAT_SECONDS` while it stays quiet. A view finds a missing piece only when a later one arrives, so a view
  that missed the last pieces before the agent went quiet showed the old screen until the agent printed again (W1183
  S5, the operator 11 Dec 2026 about 10:40Z: "the rigj onw seems "frozen"", "this must be fixed"). The tail says how
  far the stream went: a view behind it asks for a whole screen. It takes no seq of its own and carries no bytes.

Each message counts once in :attr:`ChunkQueue.seq` except ``tail`` and a targeted screen. One sender sends them one after another, at once
when output arrives (``on_ready``, never a polling tick), and merges whatever arrived meanwhile into the next message,
up to :data:`CHUNK_MAX`: the order never depends on the carrier's (the Data Bus
subject is serial per agent, not first-in-first-out; claude-e-main's condition 1), and a fast burst costs few messages.
Output is paced by a token bucket per terminal: :data:`RATE_MAX` bytes a second with a burst of :data:`BURST_MAX` on the
board's durable lane (condition 2: the Data Bus keeps each message about 6 h, and Redis does not evict), and
:data:`ROOM_RATE_MAX` with :data:`ROOM_BURST_MAX` on a terminal room, which stores nothing. Output over the bucket is
dropped and a whole screen follows, at most one every :data:`CAPPED_SCREEN_SECONDS` while it stays over: a fixed
one-second window used to cap every read after the screen too, so a busy agent cost a pane capture and a whole screen
per read.
"""

from __future__ import annotations

import asyncio
import base64
import logging
import os
import shlex
import stat
import time
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Awaitable, Callable

LOGGER = logging.getLogger("project_board.relay.terminal_stream")

CHUNK_MAX = 4096           # raw bytes per output message (claude-e-main's bound)
TICK_SECONDS = 0.025       # kept for readers; the stream no longer waits for it (it sends when there is output)
RATE_MAX = 64 * 1024       # durable lane: bytes a second per terminal the bucket refills with
BURST_MAX = 512 * 1024     # durable lane: what the bucket holds, so a screenful of output passes whole
ROOM_RATE_MAX = 256 * 1024     # a terminal room (stores nothing): the refill
ROOM_BURST_MAX = 1024 * 1024   # a terminal room: what the bucket holds
CAPPED_SCREEN_SECONDS = 0.25   # over the bucket: one whole screen at most this often, instead of the dropped output
TARGETED_TRIES = 3         # captures for one viewer's screen while output keeps coming, then a screen for everyone
READ_MAX = 65536
TAIL_QUIET_SECONDS = 1.0     # W1183 S5: quiet this long after the last piece, the stream says its last seq
TAIL_REPEAT_SECONDS = 15.0   # and says it again this often while it stays quiet (a tail lost on the way is not final)


def _log(outcome: str, code: str = "", **fields: Any) -> None:
    extra = " ".join(f"{key}={value}" for key, value in fields.items())
    LOGGER.info("Problem Board terminal stream outcome=%s code=%s %s", outcome, code or "-", extra)


def stream_folder(root: str | Path) -> Path:
    """The relay's own folder for terminal FIFOs, mode 700."""

    folder = Path(root).expanduser() / "terminal-streams"
    folder.mkdir(parents=True, exist_ok=True)
    folder.chmod(0o700)
    return folder


def sweep(root: str | Path, tmux: Any = None) -> int:
    """At relay start: remove the FIFOs a previous relay left (a crash, a kill), and with ``tmux`` close the pipes it
    left open on the panes its records name, then remove those records. Returns how many FIFOs went.

    The folder belongs to one relay: two relays sharing a field root and a tmux server would close each other's live
    pipes here."""

    folder = Path(root).expanduser() / "terminal-streams"
    gone = 0
    if tmux is not None and folder.is_dir():
        for record in sorted(folder.glob("*.pane")):
            try:
                session_id = record.read_text(encoding="utf-8").strip()
                if session_id and tmux.pane_piped(session_id):
                    tmux.pipe(session_id, "")       # the dead relay's pipe: closed now, before anyone else pipes
                    _log("cleared", "work_agent_terminal_stream_stale_pipe", step="sweep")
                record.unlink()
            except OSError:
                continue
    if folder.is_dir():
        for path in folder.iterdir():
            try:
                if stat.S_ISFIFO(path.lstat().st_mode):
                    path.unlink()
                    gone += 1
            except OSError:
                continue
    return gone


class OutputStream:
    """The pane's output through a private FIFO, for one terminal. ``on_bytes`` gets each read."""

    def __init__(self, tmux: Any, session_id: str, folder: Path, terminal_id: str,
                 on_bytes: Callable[[bytes], None]) -> None:
        self.tmux, self.session_id, self.on_bytes = tmux, session_id, on_bytes
        self.path = folder / f"{terminal_id}.fifo"
        self._read_fd = self._write_fd = -1
        self._loop: asyncio.AbstractEventLoop | None = None
        self._ours = False

    @property
    def record(self) -> Path:
        """Which pane this stream piped, kept beside its FIFO while the pipe is ours: a relay killed with the pipe
        open leaves it, and the next relay knows that pipe for its own (``_clear_own_stale_pipe``)."""

        return self.path.with_suffix(".pane")

    def _clear_own_stale_pipe(self) -> bool:
        """Close the pane's pipe when a relay of this host piped it and is gone, and say whether the pane is free.

        Only a pane a record in this folder names: this relay holds one stream per pane, so a record naming a pane
        it is about to stream is a dead relay's (a kill or a crash skips ``stop``). A person's own pipe has no record
        and stays."""

        folder = self.path.parent
        stale = []
        for record in folder.glob("*.pane"):
            try:
                if record.read_text(encoding="utf-8").strip() == self.session_id:
                    stale.append(record)
            except OSError:
                continue
        if not stale:
            return False
        if self.tmux.pane_piped(self.session_id):
            self.tmux.pipe(self.session_id, "")
        for record in stale:
            for leftover in (record, record.with_suffix(".fifo")):
                try:
                    leftover.unlink()
                except OSError:
                    pass
        free = self.tmux.pane_piped(self.session_id) is False
        _log("cleared" if free else "failed", "work_agent_terminal_stream_stale_pipe", records=len(stale))
        return free

    def start(self) -> bool:
        # Review of #1283: pipe-pane replaces any pipe already on the pane (a person's own logging, or a second tab's
        # stream). A pane that has one, or whose state can't be read, keeps its pipe; the terminal gets screen copies.
        # The one exception is a pipe this host's own relay left when it was killed: that one is closed first.
        piped = self.tmux.pane_piped(self.session_id)
        if piped is True and self._clear_own_stale_pipe():
            piped = False
        if piped is not False:
            _log("refused", "work_agent_terminal_stream_pipe_busy")
            return False
        try:
            if self.path.exists() or self.path.is_symlink():
                self.path.unlink()
            os.mkfifo(self.path, 0o600)
            self._read_fd = os.open(self.path, os.O_RDONLY | os.O_NONBLOCK)
            # our own write end keeps the FIFO from reading end-of-file between the pane's writes
            self._write_fd = os.open(self.path, os.O_WRONLY | os.O_NONBLOCK)
        except OSError as exc:
            _log("failed", type(exc).__name__, step="fifo")
            self.stop()
            return False
        self._loop = asyncio.get_running_loop()
        self._loop.add_reader(self._read_fd, self._readable)
        command = f"exec cat >> {shlex.quote(str(self.path))}"
        try:
            self.record.write_text(self.session_id + "\n", encoding="utf-8")
        except OSError as exc:
            _log("failed", type(exc).__name__, step="record")
            self.stop()
            return False
        if not self.tmux.pipe(self.session_id, command):
            _log("failed", "work_agent_terminal_stream_pipe_failed")
            self.stop()
            return False
        self._ours = True
        return True

    def _readable(self) -> None:
        try:
            data = os.read(self._read_fd, READ_MAX)
        except BlockingIOError:
            return
        except OSError:
            self._unwatch()
            return
        if data:
            self.on_bytes(data)

    def _unwatch(self) -> None:
        if self._loop is not None and self._read_fd >= 0:
            try:
                self._loop.remove_reader(self._read_fd)
            except (ValueError, OSError):
                pass

    def stop(self) -> None:
        # Only the pipe this stream started, and only while the pane still has one: never someone else's.
        if self._ours:
            self._ours = False
            try:
                if self.tmux.pane_piped(self.session_id):
                    self.tmux.pipe(self.session_id, "")      # pipe-pane with no command closes the pane's pipe
            except Exception:  # noqa: BLE001 - the session may be gone already
                pass
        self._unwatch()
        for fd in (self._read_fd, self._write_fd):
            if fd >= 0:
                try:
                    os.close(fd)
                except OSError:
                    pass
        self._read_fd = self._write_fd = -1
        for path in (self.path, self.record):
            try:
                path.unlink()
            except OSError:
                pass


@dataclass
class ChunkQueue:
    """Ordered screen and output messages for one terminal; see the module's docstring."""

    send: Callable[[dict[str, Any]], Awaitable[bool]]
    full_screen: Callable[[], Awaitable[dict[str, Any] | None]]
    clock: Callable[[], float] = time.monotonic
    wall: Callable[[], float] = time.time
    seq: int = 0
    pending: bytearray = field(default_factory=bytearray)
    need_screen: bool = True
    # A whole screen only some viewers asked for (a browser that joined the room): it goes after what waits, at the
    # shared stream's current seq, and takes no seq of its own, so the viewers already drawing see no gap.
    need_targeted: bool = False
    targeted_tries: int = 0
    paused: bool = False
    rate: int = RATE_MAX
    burst: int = BURST_MAX
    tokens: float = -1.0              # filled to ``burst`` at the first read
    filled_at: float = 0.0
    capped: bool = False              # over the bucket since the last output that fitted
    screen_not_before: float = 0.0    # while capped: when the next whole screen may be taken
    dropped: int = 0
    sent_messages: int = 0
    first_read_ms: float = 0.0
    # W1183 S5: when the last piece went out (clock), and the seq and time of the last tail said
    sent_at: float = 0.0
    tail_seq: int = 0
    tail_at: float = 0.0
    # The operator, 7 Dec 2026 about 17:00Z: typing lag stops her filming (echo p90 465 ms, max 2654 ms, with two views).
    # Called when there is something to send (output, or a full screen due), so the terminal sends at once instead of
    # waiting for a polling tick.
    on_ready: Callable[[], None] | None = None

    def _ready(self) -> None:
        if self.on_ready is not None:
            self.on_ready()

    def add(self, data: bytes) -> None:
        """Bytes read from the pane: kept for the next send, or dropped while paused or over the rate."""

        if self.paused or self.need_screen:
            return                       # the next full screen shows the result
        now = self.clock()
        if self.tokens < 0:
            self.tokens, self.filled_at = float(self.burst), now
        self.tokens = min(float(self.burst), self.tokens + (now - self.filled_at) * self.rate)
        self.filled_at = now
        if len(data) > self.tokens:
            if not self.capped:
                _log("capped", "work_agent_terminal_stream_rate_capped", rate=self.rate, burst=self.burst,
                     bytes=len(data) + len(self.pending))
            self.capped = True
            self.tokens = 0.0                 # the dropped output was produced too: the bucket refills from empty
            self.dropped += len(data)
            self.pending.clear()
            self.need_screen = True       # condition 2: a fresh screen instead of the burst, paced while capped
            self._ready()
            return
        self.tokens -= len(data)
        self.capped = False
        if not self.pending:
            self.first_read_ms = self.wall() * 1000
        self.pending += data
        self._ready()

    def use_room_rate(self, room: bool) -> None:
        """A terminal room carries the stream (it stores nothing): its larger bucket; the durable lane's otherwise."""

        self.rate, self.burst = (ROOM_RATE_MAX, ROOM_BURST_MAX) if room else (RATE_MAX, BURST_MAX)
        self.tokens = min(self.tokens, float(self.burst))

    def screen_in(self) -> float | None:
        """Seconds until a whole screen held back by the cap may be taken, or None when no capped turn is ahead.

        A screen due without a capped turn ahead (a capture that failed) is paced by the caller's own retry bound,
        never woken sooner: a 0 here would make a failing capture a 10 ms loop."""

        if self.paused or not self.need_screen:
            return None
        ahead = self.screen_not_before - self.clock()
        return ahead if ahead > 0 else None

    def resync(self, *, wake: bool = True) -> None:
        """A full screen is due. ``wake=False`` after a failed send: the retry is paced by the caller's backoff,
        never woken at once (claude-app-eg's review of #1300: an immediate wake made a failing send a tight loop)."""

        self.need_screen = True
        self.pending.clear()
        if wake:
            self._ready()

    def resync_targeted(self) -> None:
        """A whole screen for viewers that asked for one; the others go on with the shared stream, nothing dropped."""

        self.need_targeted = True
        self._ready()

    def pause(self) -> None:
        self.paused = True
        self.pending.clear()

    def resume(self) -> None:
        if self.paused:
            self.paused = False
            self.need_screen = True

    async def flush(self) -> bool:
        """Send what waits, in order: a full screen first when one is due, then the output. False when the board
        refused the terminal (it is then ended)."""

        if self.paused:
            return True
        if self.need_screen:
            if self.clock() < self.screen_not_before:
                return True               # over the bucket: the next screen waits its turn (screen_in)
            screen = await self.full_screen()
            if screen is None:
                return True               # tried again at the next tick
            self.need_screen = False
            if self.capped:
                self.screen_not_before = self.clock() + CAPPED_SCREEN_SECONDS
            self.need_targeted, self.targeted_tries = False, 0   # it serves the viewers that asked too
            self.pending.clear()
            self.seq += 1
            raw = screen.pop("raw", b"")
            if not await self._send({**screen, "state": "screen", "seq": self.seq,
                                     "data": base64.b64encode(raw).decode("ascii"), "bytes": len(raw),
                                     "at_ms": int(self.wall() * 1000)}):
                return False
        while self.pending:
            raw = bytes(self.pending[:CHUNK_MAX])
            del self.pending[:CHUNK_MAX]
            self.seq += 1
            if not await self._send({"state": "output", "seq": self.seq,
                                     "data": base64.b64encode(raw).decode("ascii"), "bytes": len(raw),
                                     "at_ms": int(self.first_read_ms or self.wall() * 1000)}):
                return False
            self.first_read_ms = 0.0
        if self.need_targeted and not self.need_screen:
            sent = await self._targeted()
            if sent is not None:
                return sent
        return await self._tail()

    def tail_in(self) -> float | None:
        """Seconds until the next tail is due (0 when due now), or None when none is: something still waits to be
        sent, nothing was sent yet, or the stream is paused (the paused state is what the view shows then)."""

        if self.paused or self.pending or self.need_screen or self.need_targeted or self.seq < 1:
            return None
        now = self.clock()
        if self.tail_seq != self.seq:
            return max(0.0, self.sent_at + TAIL_QUIET_SECONDS - now)
        return max(0.0, self.tail_at + TAIL_REPEAT_SECONDS - now)

    async def _tail(self) -> bool:
        if self.tail_in() != 0.0:
            return True
        self.tail_seq, self.tail_at = self.seq, self.clock()
        return await self.send({"state": "tail", "seq": self.seq, "at_ms": int(self.wall() * 1000)})

    async def _targeted(self) -> bool | None:
        """The whole screen viewers asked for, at the shared seq: its send's answer, or None when it waits."""

        # After what waited went to everyone: the screen now is the state at the shared seq, so the asking viewer
        # takes it as its base and the next shared piece (seq + 1) follows on for every viewer.
        waiting = len(self.pending)
        screen = await self.full_screen()
        if screen is None:
            return None               # tried again at the next tick
        if len(self.pending) > waiting:
            # Output came while the pane was captured: it is in the screen and also waits for everyone, so the
            # asking viewer would draw it twice. That output goes first at the next flush, and the screen is taken
            # again; under output that never pauses, one whole screen for everyone instead (its own seq).
            self.targeted_tries += 1
            if self.targeted_tries >= TARGETED_TRIES:
                self.need_targeted, self.targeted_tries = False, 0
                self.resync(wake=False)
            return None
        self.need_targeted, self.targeted_tries = False, 0
        raw = screen.pop("raw", b"")
        if not await self._send({**screen, "state": "screen", "seq": self.seq, "targeted": True,
                                 "data": base64.b64encode(raw).decode("ascii"), "bytes": len(raw),
                                 "at_ms": int(self.wall() * 1000)}):
            return False
        return True

    async def _send(self, payload: dict[str, Any]) -> bool:
        self.sent_messages += 1
        self.sent_at = self.clock()
        return await self.send(payload)


__all__ = ["BURST_MAX", "CAPPED_SCREEN_SECONDS", "CHUNK_MAX", "ChunkQueue", "OutputStream", "RATE_MAX", "ROOM_BURST_MAX",
           "ROOM_RATE_MAX", "TAIL_QUIET_SECONDS", "TAIL_REPEAT_SECONDS", "TICK_SECONDS",
           "stream_folder", "sweep"]
