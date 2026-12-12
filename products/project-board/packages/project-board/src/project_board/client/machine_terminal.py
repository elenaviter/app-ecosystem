"""The agent's terminal in the board: its screen to the person, their keys, pastes and files to it (W1183).

The machine's owner, who also granted the agent, opens a board-started agent's terminal from the board
(``machine.agent.terminal.open``). The board pushes each input to that agent's own live channel on this relay
(kind ``project.agent.terminal.input.v1``, never stored), and this module applies it to the tmux session W1177's
run record names. While the terminal is open, the screen is captured about three times a second and sent, only when
it changed, with ``machine.agent.terminal.screen`` and the agent's own Card. Closing the page leaves the agent
running. Manual ``tmux attach`` is unchanged.

claude-e-main's security points (6 Dec 21:08Z, 21:12Z, 21:16Z), the operator's file ruling (21:15Z) and the contract
agreed with claude-test (21:16Z) hold here:

1. Paused means nothing passes: while the pane's foreground program is not the recorded one (``sudo``, ``ssh``, a
   password prompt), no screen is sent and keys, pastes and files are refused (``work_agent_terminal_paused``).
2. The screen, keys, pastes and files are never logged or stored: logs carry the code, the terminal id's first 8
   characters, sizes, counts and a file's extension and hash prefix.
3. The board sends only ``worker_name``; the session id, name and program come from this relay's own record and are
   checked to still hold (tmux reuses ``$N`` ids after a reboot).
4. Keys: at most 4 KB per batch; text goes in literally (``send-keys -l -- <text>``: ``--`` so a text that starts
   with ``-`` is never read as a flag) without control characters; named keys come only from ``KEYS``. Nothing from
   the page is ever a tmux command or option.
5. A paste: at most 64 KB of UTF-8, every control character except newline and tab removed (ESC could end the
   bracketed paste early), loaded through stdin into a relay-named buffer and pasted bracketed, the buffer deleted.
6. A file: any type (the operator: "its only avialble for the logged in user who connects to terminal from ui. this
   works only via secured channel"), at most ``FILE_MAX`` bytes and ``FILES_PER_OPEN`` / ``OPEN_TOTAL`` per open,
   written only when complete and its sha256 matches, as ``.pb-paste/paste-<8 hex>-<stem>.<ext>`` inside the
   agent's recorded folder (the stem and extension reduced from the page's name, never used as a path), created
   ``O_EXCL`` and ``0600`` without following a link, never opened or run here. Its path is typed in with no Enter.
   Files are removed on close, on lapse and when the relay starts.
7. Every push carries ``seq``, counted per terminal from 1: a repeat is dropped, and a gap waits ``GAP_SECONDS``,
   after which the missing inputs count as lost and later ones go on.

W1258, an open terminal survives a relay restart (the operator, 8 Dec 2026: "then turned black, then shown again then
eventualy turned black and now says agent cannot answer"): when the relay stops, each open terminal's page is told the
machine is reconnecting (``RECONNECTING_CODE``). The board pushes the open again with every renewal, numbered with the
last seq it used: a relay that has the terminal takes it as a repeat, and one that restarted opens it afresh on the same
tmux session (its history is tmux's, kept), numbering on from that seq, and sends a whole screen from seq 1.

A terminal's Data Bus room: when the board offers one (its open push names ``room: {room_id, generation}``, never the
page's token), this relay joins it as the room's card member with the same live client its stream uses, and the
screen's pieces go over it (``{t: "piece", ...}``, exactly the item the board would forward) instead of through the
board, and the page's keys come over it (``{t: "input", n, kind: "keys"}``), typed in the room's own order ``n``: a
missing one is asked for once (``{t: "nack", n}``) after ``GAP_SECONDS`` and skipped after twice that. A paste's parts
come the same way (``paste: true`` with ``paste_id``, ``part``, ``parts``) and are pasted as the durable lane pastes them,
one bracketed paste once all parts are in. An input the relay refuses is answered to its sender (``{t: "refused", n,
code}``), so the page can say so. The room keeps
nothing; the platform forwards each message to the one other member. A refused join, or a piece the room refuses, goes
the board's way as before; a room that ended is left, and the board's next renewal offers a new one or none. The relay
advertises ``terminal-room`` so the board offers rooms only to relays that take them. Once the screen has been quiet a
second, the relay says the last seq it sent (``{t: "piece", state: "tail", seq}``, no bytes, no seq of its own; again
every 15 s while quiet), over the room only: a page behind it missed the last pieces and asks for a whole screen
(terminal_stream.py, ``tail``).
"""

from __future__ import annotations

import asyncio
import base64
import hashlib
import json
import logging
import os
import re
import secrets
import shlex
import stat
import subprocess
import time
import unicodedata
from dataclasses import dataclass, field, replace
from pathlib import Path
from typing import Any, Awaitable, Callable, Mapping, Sequence

from ..contract import agent_terminal as limits
from ..contract.errors import DomainError
from .machine_agents import PROGRAMS, AgentRunner, Tmux, _SESSION_ID, is_program
from .person_path import subprocess_env

logger = logging.getLogger(__name__)

# The limits the board and this relay share live in the contract (agent_terminal).
INPUT_KIND = limits.TERMINAL_PUSH_KIND
HOOK_PREFIX = "problem-board.agent-terminal:"
SCREEN_ACTION = "machine.agent.terminal.screen"
ACTIONS = limits.TERMINAL_PUSH_ACTIONS
CLOSE_REASONS = limits.TERMINAL_CLOSE_REASONS
KEYS = limits.TERMINAL_KEYS
KEYS_MAX = limits.TERMINAL_KEYS_MAX_BYTES
PASTE_MAX = limits.TERMINAL_PASTE_MAX_BYTES
FILE_MAX = limits.TERMINAL_FILE_MAX_BYTES
FILES_PER_OPEN = limits.TERMINAL_FILES_PER_OPEN
OPEN_TOTAL = limits.TERMINAL_FILES_MAX_BYTES_PER_OPEN
FRAME_MAX = limits.TERMINAL_SCREEN_MAX_BYTES
HISTORY_LINES = limits.TERMINAL_HISTORY_LINES
HISTORY_CHUNK = limits.TERMINAL_HISTORY_CHUNK_LINES
PARTS_MAX = 2048
# Files whose parts are still arriving, per terminal (claude-e-main's review of #1241: parts are held in memory).
FILES_IN_TRANSIT = 3
# An unchanged screen is sent again this often, so a page that missed a frame (its stream opened after the first one,
# or reconnected) catches up without waiting for the screen to change.
REFRESH_SECONDS = 5.0
CAPTURE_SECONDS = 0.3
STREAM_TICK = 0.025          # W1183: kept for readers; the stream sends when output arrives, never on a tick
STREAM_FRONT_SECONDS = 0.25  # W1183: the newest a foreground answer may be before output is sent (keys check per key)
STREAM_PAUSED_SECONDS = 0.5  # while paused (a password prompt in front): how often it looks whether the agent is back
STREAM_IDLE_SECONDS = 2.0    # nothing to draw: how often it looks whether the pane is still there
_OUTPUT_READY = object()     # put on a terminal's queue when its stream has something to send
# The longest one message to the board (an output chunk, a screen, a history answer) may hold the terminal. One
# terminal's inputs and sends share one lane, so a message the board never answers (one in flight while the board
# reloads) held its history asks and keys for the Data Bus's whole 60 s (9 Dec, two reloads). Past this, the message
# counts as lost: the stream backs off and sends a full screen, and the page asks for history again.
SEND_SECONDS = 10.0
PART_SECONDS = 60.0
GAP_SECONDS = 1.0
# A resize goes to tmux at once; the ones that follow within this window wait, and only the last of them is applied when
# it ends: views fighting over the size (two browsers, a panel being dragged) cost one resize and one whole screen per
# window, never one per message. A resize to the size already applied does nothing.
RESIZE_SETTLE_SECONDS = 0.12
EARLY_MAX = 64
PASTE_FOLDER = ".pb-paste"
_TERMINAL_ID = re.compile(r"[A-Za-z0-9_-]{8,128}\Z")
_REQUEST_ID = re.compile(r"ar_[A-Za-z0-9_-]{8,64}\Z")
# W1177 sign-in: the route of the machine's own Card, for the terminals of its owner's sign-in Runs (before any agent).
SIGN_IN_KEY = "machine:sign-in"
HELD_CHECK_SECONDS = 2.0
# W1258: said to each open terminal's page when the relay stops; the page keeps the screen and waits for it to return.
RECONNECTING_CODE = "work_agent_terminal_machine_reconnecting"
FAREWELL_SECONDS = 2.0
_PART_ID = re.compile(r"[A-Za-z0-9_-]{1,64}\Z")
# A terminal's Data Bus room (the board names it in the open push; the platform makes its id): keys from the page and
# the screen's pieces to it go between the page's socket and this agent's Card socket, through ingress, stored nowhere.
_ROOM_ID = re.compile(r"[A-Za-z0-9_-]{8,128}\Z")
TERMINAL_ROOM_CAPABILITY = "terminal-room"
ROOM_HOOK_KEY = "agent-terminal-room"
# Refusals after which the room is gone for this terminal (the board offers a new one at its next renewal, within 20 s);
# any other refusal keeps the room and drops that one piece.
ROOM_GONE = frozenset({"room_closed", "room_not_joined", "room_disabled", "room_member_mismatch", "room_unsupported",
                       "room_not_connected"})
_SHA256 = re.compile(r"[0-9a-f]{64}\Z")
_SAVED = re.compile(r"paste-[0-9a-f]{8}-")

Publish = Callable[[str, str, Mapping[str, Any]], Awaitable[Any]]


def _log(outcome: str, code: str, **fields: Any) -> None:
    extra = "".join(f" {key}={value}" for key, value in fields.items())
    (logger.info if not code else logger.warning)("Problem Board agent terminal outcome=%s code=%s%s", outcome,
                                                  code or "-", extra)


def _failure(tmux: Any) -> str:
    """Why the tmux input call failed, quoted for the log (a stand-in tmux in a test may not say)."""

    return json.dumps(str(getattr(tmux, "last_failure", "") or "-"))


def _refuse(code: str, message: str) -> DomainError:
    return DomainError(code, message, status=409)


def _short(terminal_id: str) -> str:
    return terminal_id[:8]


KEY_TO_SCREEN_MAX_MS = 600_000


def _agent_kind(worker_name: str) -> str:
    """The agent's program family as its stable name says it, for timings compared per kind; never the name itself."""

    for prefix, kind in (("codex-", "codex"), ("claude-code-", "claude")):
        if worker_name.startswith(prefix):
            return kind
    return "other"


def _key_to_screen(terminal: "Terminal", body: Mapping[str, Any]) -> None:
    """The page's own time from its previous key to that key's first change on screen, which it sends with the next
    key (``last_key_ms``): logged here as milliseconds only, so real typing gives the number a person feels."""

    value = body.get("last_key_ms")
    if isinstance(value, bool) or not isinstance(value, int) or not 0 <= value <= KEY_TO_SCREEN_MAX_MS:
        return
    _log("timed", "", step="key_to_screen", ms=value, agent=_agent_kind(terminal.worker_name),
         terminal=_short(terminal.terminal_id), lane="room")


# --- what may pass --------------------------------------------------------------------------------------------------

def typed_text(value: str) -> str:
    """Text for ``send-keys -l``: every control character removed (named keys cover Enter, Tab and the rest)."""

    return "".join(ch for ch in value if unicodedata.category(ch) != "Cc")


def pasted_text(value: str) -> str:
    """A paste's text: every control character except newline and tab removed (ESC and DEL included)."""

    return "".join(ch for ch in value if ch in "\n\t" or unicodedata.category(ch) != "Cc")


def saved_name(page_name: str, token: str) -> str:
    """``paste-<token>-<stem>.<ext>``: the page's name reduced to ``[a-z0-9_-]`` (stem at most 40, extension at most
    10 characters), display only. Nothing of it survives as a path: no ``/``, no ``..``, no leading dot."""

    base = os.path.basename(str(page_name or "").replace("\\", "/")).lower()
    stem, dot, ext = base.rpartition(".")
    if not dot:
        stem, ext = base, ""
    stem = re.sub(r"[^a-z0-9_-]+", "-", stem).strip("-_")[:40].strip("-_")
    ext = re.sub(r"[^a-z0-9]+", "", ext)[:10]
    name = f"paste-{token}" + (f"-{stem}" if stem else "")
    return f"{name}.{ext}" if ext else name


# --- tmux -----------------------------------------------------------------------------------------------------------

# The longest in_front keeps a "yes" without reading the process table again (claude-e-main's review of #1270).
FRONT_RECHECK_SECONDS = 5.0
PROC_ROOT = Path("/proc")


# The pane's modes, in the order TerminalTmux.modes reads them (tmux 3.x format variables, each 0 or 1).
MODES_FORMAT = ("#{mouse_any_flag}\t#{mouse_button_flag}\t#{mouse_standard_flag}\t#{mouse_sgr_flag}\t#{mouse_utf8_flag}"
                "\t#{cursor_flag}\t#{alternate_on}")


# How long the modes pane() read stand in for a modes() call (the same screen's two reads, never a later screen's).
MODES_FRESH_SECONDS = 1.0


def _modes_from(parts: list[str] | tuple[str, ...]) -> dict[str, Any] | None:
    """The modes from MODES_FORMAT's seven fields, or None when they are not seven 0/1 flags."""

    if len(parts) != 7 or any(part not in ("0", "1") for part in parts):
        return None
    any_, button, standard, sgr, utf8, cursor, alternate = (part == "1" for part in parts)
    mouse = "any" if any_ else "button" if button else "standard" if standard else "none"
    return {"mouse": mouse, "mouse_sgr": sgr, "mouse_utf8": utf8, "cursor": cursor, "alternate": alternate}


class TerminalTmux(Tmux):
    """The tmux calls the terminal makes, on top of W1177's; each argv is fixed here, never taken from the board."""

    def __init__(self, run: Callable[..., "subprocess.CompletedProcess[str]"] | None = None) -> None:
        # W1177: tmux runs with the person's PATH (person_path), as the runner's does.
        self._run_input = run or (lambda argv, stdin=None: subprocess.run(
            list(argv), input=stdin, capture_output=True, text=True, timeout=15, check=False, env=subprocess_env()))
        super().__init__(lambda argv: self._run_input(argv))
        # in_front's last "yes" per (session, program): (pane pid, foreground group, agent pid, recheck at)
        self._front: dict[tuple[str, str], tuple[int, int, int, float]] = {}
        self.clock: Callable[[], float] = time.monotonic
        # the modes pane() read with the pane, per session, for modes() asked right after: (read at, modes)
        self._seen_modes: dict[str, tuple[float, dict[str, Any]]] = {}
        # Why the last input call failed (tmux's exit code and first error line, never the text), for the log.
        self.last_failure = ""

    def pane(self, session_id: str) -> tuple[str, int, int, int, int] | None:
        """(foreground program, columns, rows, cursor column, cursor row) of the session's active pane, or None when it
        is gone. The cursor is counted from 0, as tmux gives it."""

        # The pane's terminal modes come in the same call (one tmux process per screen, not two): modes() takes them
        # when it is asked right after, for the same session.
        result = self._run(["tmux", "display-message", "-p", "-t", session_id,
                            "#{pane_current_command}\t#{pane_width}\t#{pane_height}\t#{cursor_x}\t#{cursor_y}\t"
                            + MODES_FORMAT])
        self._seen_modes.pop(session_id, None)
        if result.returncode != 0:
            return None
        parts = (result.stdout or "").rstrip("\n").split("\t")
        if len(parts) not in (5, 12):
            return None
        try:
            pane = parts[0], int(parts[1]), int(parts[2]), int(parts[3]), int(parts[4])
        except ValueError:
            return None
        modes = _modes_from(parts[5:]) if len(parts) == 12 else None
        if modes is not None:
            self._seen_modes[session_id] = (self.clock(), modes)
        return pane

    def modes(self, session_id: str) -> dict[str, Any] | None:
        """The terminal modes the program in the session's active pane has asked for, as tmux keeps them, or None when they
        can't be read: which mouse reports it wants (``any``, ``button``, ``standard`` or ``none``), in SGR or UTF-8
        encoding, whether the cursor shows, and whether the alternate screen is on. A whole screen carries them, so a
        view that starts from one matches the pane as a terminal attached to it would (the operator, 11 Dec 2026: "i
        really do not like that we have here some other experience than in terminal")."""

        seen = self._seen_modes.pop(session_id, None)
        if seen is not None and self.clock() - seen[0] <= MODES_FRESH_SECONDS:
            return dict(seen[1])
        result = self._run(["tmux", "display-message", "-p", "-t", session_id, MODES_FORMAT])
        if result.returncode != 0:
            return None
        return _modes_from((result.stdout or "").rstrip("\n").split("\t"))

    def _front_group(self, pid: int) -> int:
        """The process group in the foreground of the terminal of process ``pid`` (its tpgid), or -1 when it can't be
        read.

        Linux gives it in /proc/<pid>/stat, in microseconds; elsewhere (macOS) one ``ps -o tpgid= -p <pid>`` gives it,
        about 2 ms on dev-main, where the whole table took about 55 ms (claude-e-main's reviews of #1270 and #1272).
        tcgetpgrp can't serve: it answers only for the caller's own controlling terminal."""

        if PROC_ROOT.is_dir():
            try:
                stat_line = (PROC_ROOT / str(int(pid)) / "stat").read_text(encoding="utf-8", errors="replace")
            except (OSError, ValueError):
                return -1
            fields = stat_line.rpartition(")")[2].split()   # after "pid (comm)": state ppid pgrp session tty_nr tpgid
            value = fields[5] if len(fields) > 5 else ""
        else:
            result = self._run(["ps", "-o", "tpgid=", "-p", str(int(pid))])
            value = (result.stdout or "").strip() if result.returncode == 0 else ""
        try:
            return int(value)
        except ValueError:
            return -1

    @staticmethod
    def _group_of(pid: int) -> int:
        try:
            return os.getpgid(pid)
        except OSError:
            return -1

    def in_front(self, session_id: str, program: str) -> bool:
        """Whether ``program`` is in the foreground of the session's active pane: in the process group that owns the
        pane's terminal (its ``tpgid``), within that pane's process tree.

        The coordinator's decision after #1264 (7 Dec 2026): "The screen and keys pause when the pane's FOREGROUND
        process group (tcgetpgrp of #{pane_tty}, or ps -o tpgid) does not contain the agent's process; keep Tmux.runs
        (whole tree) for Stop." Under Run's start lines the wrapper shell and the agent share one group, and after
        Resume the agent leads it, so the agent is live; a program it starts in a foreground group of its own (a sudo
        or ssh password prompt) owns the terminal, and the screen and keys pause. Only the active pane counts: that is
        where capture-pane and send-keys go (claude-e-main's review of #1264).

        Cost (claude-e-main's review of #1270): the process table is read only when the answer may have changed. A
        "yes" is kept while the pane's terminal has the same foreground group (_front_group) and the agent's process is
        still in it, for at most FRONT_RECHECK_SECONDS. A password prompt always takes a foreground group of its own,
        and an agent that exits leaves its group, so either is seen at the next tick; a "no" is never kept."""

        pane = self._run(["tmux", "display-message", "-p", "-t", session_id, "#{pane_pid}"])
        root = (pane.stdout or "").strip() if pane.returncode == 0 else ""
        if not root.isdigit():
            return False
        key = (session_id, program)
        front = self._front_group(int(root))
        held = self._front.pop(key, None)
        if held is not None and front > 0 and held[:2] == (int(root), front) and self.clock() < held[3] \
                and self._group_of(held[2]) == front:
            self._front[key] = held
            return True
        agent, group = self._agent_in_front(int(root), program, front)
        if agent and front > 0 and group == front:
            self._front[key] = (int(root), front, agent, self.clock() + FRONT_RECHECK_SECONDS)
        return bool(agent)

    def _agent_in_front(self, root: int, program: str, front: int) -> tuple[int, int]:
        """(the agent's pid, the foreground group) from the process table, or (0, group) when the agent isn't in
        front. ``front`` is _front_group's answer, or -1 to take the pane process's tpgid from ps."""

        table = self._run(["ps", "-A", "-ww", "-o", "pid=,ppid=,pgid=,tpgid=,args="])
        if table.returncode != 0:
            return 0, front
        children: dict[int, list[int]] = {}
        rows: dict[int, tuple[int, int, str]] = {}
        for line in (table.stdout or "").splitlines():
            parts = line.split(None, 4)
            if len(parts) < 4 or not all(part.lstrip("-").isdigit() for part in parts[:4]):
                continue
            pid, ppid, pgid, tpgid = (int(part) for part in parts[:4])
            children.setdefault(ppid, []).append(pid)
            rows[pid] = (pgid, tpgid, parts[4] if len(parts) > 4 else "")
        if root not in rows:
            return 0, front
        if front <= 0:
            front = rows[root][1]                  # the foreground group of the pane's terminal, as ps reads it
        if front <= 0:
            return 0, front
        seen: set[int] = set()
        todo = [root]
        while todo:
            pid = todo.pop()
            if pid in seen or pid not in rows:
                continue
            seen.add(pid)
            pgid, _tpgid, args = rows[pid]
            if pgid == front and is_program(args, program):
                return pid, front
            todo.extend(children.get(pid, []))
        return 0, front

    def pane_piped(self, session_id: str) -> bool | None:
        """Whether the active pane already has a pipe (``#{pane_pipe}``): True, False, or None when unreadable."""

        result = self._run(["tmux", "display-message", "-p", "-t", session_id, "#{pane_pipe}"])
        value = (result.stdout or "").strip() if result.returncode == 0 else ""
        return {"1": True, "0": False}.get(value)

    def pipe(self, session_id: str, command: str) -> bool:
        """W1183 stream: copy the active pane's output to ``command`` (``pipe-pane -O``); "" closes the pane's pipe."""

        argv = ["tmux", "pipe-pane", "-t", session_id] if not command else \
            ["tmux", "pipe-pane", "-O", "-t", session_id, command]
        return self._run(argv).returncode == 0

    def resize(self, session_id: str, cols: int, rows: int) -> bool:
        """Fit the agent's window to the page's (the bounds are checked before); tmux keeps that size while no client
        is attached that would size it."""

        return self._run(["tmux", "resize-window", "-t", session_id, "-x", str(int(cols)),
                          "-y", str(int(rows))]).returncode == 0

    def unsize(self, session_id: str) -> bool:
        """Give the window its own size back: resize-window set its window-size option to manual, so a person who
        attaches by hand later would keep the page's size. Unsetting it returns to the session's or tmux's default."""

        return self._run(["tmux", "set-option", "-w", "-u", "-t", session_id, "window-size"]).returncode == 0

    def capture(self, session_id: str, *, colours: bool) -> str | None:
        argv = ["tmux", "capture-pane", "-p", *(["-e"] if colours else []), "-t", session_id]
        result = self._run(argv)
        return result.stdout if result.returncode == 0 else None

    def history(self, session_id: str, before: int, count: int, *, colours: bool) -> tuple[str, int, int] | None:
        """Up to ``count`` lines of the pane's history that end ``before`` lines above the top of its visible screen,
        oldest first: (text, the pane's history size, lines given), or None when the pane is gone. Above the oldest
        line it gives what there is, and nothing at all past it."""

        result = self._run(["tmux", "display-message", "-p", "-t", session_id, "#{history_size}"])
        if result.returncode != 0:
            return None
        try:
            size = int((result.stdout or "").strip())
        except ValueError:
            return None
        if before >= size:
            return "", size, 0
        start = min(int(before) + int(count), size)
        argv = ["tmux", "capture-pane", "-p", *(["-e"] if colours else []),
                "-S", f"-{start}", "-E", f"-{int(before) + 1}", "-t", session_id]
        captured = self._run(argv)
        if captured.returncode != 0:
            return None
        return captured.stdout, size, start - int(before)

    def _input_ok(self, result: "subprocess.CompletedProcess[str]") -> bool:
        """True when tmux took the input; otherwise ``last_failure`` says why (its exit code and first error line)."""

        if result.returncode == 0:
            self.last_failure = ""
            return True
        error = (result.stderr or "").strip().splitlines()
        self.last_failure = f"rc={result.returncode} {error[0][:120] if error else ''}".strip()
        return False

    def send_text(self, session_id: str, text: str) -> bool:
        # "--": the 12 Dec 2026 report: a one-line paste starting with "- " went as typed text, and tmux took
        # it for a flag ("unknown flag") and refused it, nine times, with nothing shown to the person.
        return self._input_ok(self._run(["tmux", "send-keys", "-t", session_id, "-l", "--", text]))

    def send_key(self, session_id: str, key: str) -> bool:
        if key not in KEYS:
            self.last_failure = "key not allowed"
            return False
        return self._input_ok(self._run(["tmux", "send-keys", "-t", session_id, key]))

    def paste(self, session_id: str, buffer: str, text: str) -> bool:
        """Load ``text`` through stdin into a relay-named buffer, then paste it bracketed and delete the buffer."""

        if not self._input_ok(self._run_input(["tmux", "load-buffer", "-b", buffer, "-"], stdin=text)):
            return False
        return self._input_ok(self._run(["tmux", "paste-buffer", "-p", "-d", "-b", buffer, "-t", session_id]))


# --- one push -------------------------------------------------------------------------------------------------------

@dataclass(frozen=True)
class TerminalInput:
    op: str
    terminal_id: str
    seq: int
    project_ref: str = ""
    worker_name: str = ""
    text: str = ""
    key: str = ""
    reason: str = ""
    part_id: str = ""
    part: int = 0
    parts: int = 0
    size: int = 0
    sha256: str = ""
    data: str = ""
    name: str = ""
    cols: int = 0
    rows: int = 0
    request_id: str = ""     # W1177 sign-in: an open for the person's own sign-in Run, through the machine's Card
    mode: str = ""           # W1183: "stream" when the page renders the program's output stream
    before: int = 0          # scrolling back: the lines above the visible screen the asked lines end at
    count: int = 0           # scrolling back: how many lines are asked for
    room_id: str = ""        # the terminal's Data Bus room the board opened, when it offered one
    room_generation: int = 0
    lane: str = ""           # "room" for keys that came over the room (ordered by the room's own n, not seq)
    room_n: int = 0          # over the room: its n and its sending member, so a refusal answers that browser
    room_member: str = ""


def pushed_project(event: Mapping[str, Any]) -> str:
    """The project a terminal push names, or "" (read the same way input_from reads it)."""

    try:
        return str(input_from(event).project_ref or "")
    except DomainError:
        return ""


def is_input_event(event: Any) -> bool:
    try:
        data = event.get("data") if isinstance(event.get("data"), Mapping) else event
        return str(data.get("kind") or "") == INPUT_KIND
    except Exception:  # noqa: BLE001 - not a mapping: not ours
        return False


def _int(value: Any, low: int, high: int, code: str) -> int:
    try:
        number = int(value)
    except (TypeError, ValueError):
        raise _refuse(code, "The terminal input is malformed.") from None
    if isinstance(value, bool) or not low <= number <= high:
        raise _refuse(code, "The terminal input is malformed.")
    return number


def input_from(event: Mapping[str, Any]) -> TerminalInput:
    """One pushed terminal input, checked, or a refusal by code (nothing is applied)."""

    data = event.get("data") if isinstance(event.get("data"), Mapping) else event
    body = data.get("payload") if isinstance(data.get("payload"), Mapping) else data
    if isinstance(body.get("terminal"), Mapping):
        body = body["terminal"]
    bad = "work_agent_terminal_input_invalid"
    op = str(body.get("action") or "")
    terminal_id = str(body.get("terminal_id") or "")
    if op not in ACTIONS or not _TERMINAL_ID.match(terminal_id):
        raise _refuse(bad, "The terminal input is malformed.")
    seq = _int(body.get("seq"), 1, 2**31, bad)
    refs = data.get("refs") if isinstance(data.get("refs"), Mapping) else {}
    project_ref = str(refs.get("project_ref") or body.get("project_ref") or "")
    common = {"op": op, "terminal_id": terminal_id, "seq": seq, "project_ref": project_ref}
    if op == "open":
        worker_name = str(body.get("worker_name") or "")
        if not worker_name or len(worker_name) > 200:
            raise _refuse(bad, "The terminal input names no agent.")
        request_id = str(body.get("request_id") or "")
        if request_id and not _REQUEST_ID.match(request_id):
            raise _refuse(bad, "The terminal input is malformed.")
        mode = "stream" if str(body.get("mode") or "") == "stream" else ""
        room = body.get("room") if isinstance(body.get("room"), Mapping) else {}
        room_id = str(room.get("room_id") or "")
        generation = room.get("generation")
        if not _ROOM_ID.match(room_id) or isinstance(generation, bool) or not isinstance(generation, int) \
                or not 1 <= generation <= 2**31:
            room_id, generation = "", 0     # a malformed room offer is no room: today's path, never a refused open
        return TerminalInput(**common, worker_name=worker_name, request_id=request_id, mode=mode,
                             room_id=room_id, room_generation=generation)
    if op == "close":
        reason = str(body.get("reason") or "closed")
        return TerminalInput(**common, reason=reason if reason in CLOSE_REASONS else "closed")
    if op == "history":
        return TerminalInput(**common, before=_int(body.get("before"), 0, HISTORY_LINES, bad),
                             count=_int(body.get("count"), 1, HISTORY_CHUNK, bad))
    if op == "resize":
        cols = _int(body.get("cols"), limits.TERMINAL_COLS_MIN, limits.TERMINAL_COLS_MAX, bad)
        rows = _int(body.get("rows"), limits.TERMINAL_ROWS_MIN, limits.TERMINAL_ROWS_MAX, bad)
        return TerminalInput(**common, cols=cols, rows=rows)
    if op == "keys":
        text, key = body.get("text"), body.get("key")
        if key is not None and str(key) not in KEYS:
            raise _refuse("work_agent_terminal_key_unknown", "That key can't be sent to the agent.")
        text = typed_text(str(text or ""))
        if len(text.encode("utf-8")) > KEYS_MAX:
            raise _refuse("work_agent_terminal_keys_too_large", "That's too much typing at once.")
        return TerminalInput(**common, text=text, key=str(key or ""))
    part_id = str(body.get("paste_id" if op == "paste" else "file_id") or "")
    if not _PART_ID.match(part_id):
        raise _refuse(bad, "The terminal input names no part.")
    parts = _int(body.get("parts"), 1, PARTS_MAX, bad)
    part = _int(body.get("part"), 1, parts, bad)
    if op == "paste":
        return TerminalInput(**common, part_id=part_id, part=part, parts=parts, text=str(body.get("text") or ""))
    size = _int(body.get("size"), 1, 2**40, bad)
    if size > FILE_MAX:
        raise _refuse("work_agent_terminal_file_too_large", "That file is larger than the terminal takes.")
    sha256 = str(body.get("sha256") or "").lower()
    if not _SHA256.match(sha256):
        raise _refuse(bad, "The file has no valid hash.")
    return TerminalInput(**common, part_id=part_id, part=part, parts=parts, size=size, sha256=sha256,
                         data=str(body.get("data") or ""), name=str(body.get("name") or body.get("extension") or ""))


# --- one open terminal ----------------------------------------------------------------------------------------------

@dataclass
class _Parts:
    parts: int
    started: float
    chunks: dict[int, Any] = field(default_factory=dict)
    size: int = 0
    sha256: str = ""
    name: str = ""


@dataclass
class RoomSender:
    """One sender's keys over a terminal's room: the n expected next, those that came early, and the gaps asked for."""

    member: str = ""
    next: int = 1
    waiting: dict[int, tuple[float, Any]] = field(default_factory=dict)
    nacked: set[int] = field(default_factory=set)


@dataclass
class Terminal:
    terminal_id: str
    worker_name: str
    project_ref: str
    session_id: str
    session_name: str
    program: str
    folder: str
    next_seq: int = 2               # open is seq 1
    waiting: dict[int, tuple[float, TerminalInput]] = field(default_factory=dict)
    pastes: dict[str, _Parts] = field(default_factory=dict)
    files: dict[str, _Parts] = field(default_factory=dict)
    saved: list[str] = field(default_factory=list)
    saved_bytes: int = 0
    last_frame: str = ""
    last_sent: float = 0.0
    state: str = ""                 # what was last sent: frame, paused, refused
    resized: bool = False           # the page sized the window: its own size goes back when the terminal ends
    size: tuple[int, int] = (0, 0)  # the size last applied to the window
    size_want: tuple[int, int] | None = None   # a resize waiting for the settle window to end
    size_settle_until: float = 0.0  # resizes before this wait (RESIZE_SETTLE_SECONDS)
    request_id: str = ""            # W1177 sign-in: the Run whose login this terminal shows, until it is done
    chunks: Any = None              # W1183 stream: the ChunkQueue, when the page asked for the stream
    stream_retry_at: float = 0.0    # W1183 stream: while the Data Bus is down, when to try again
    stream_delay: float = 0.0       # W1183 stream: the current backoff
    stream_down: bool = False       # W1183 stream: the panel was told the live connection is unavailable
    held_at: float = 0.0            # when that login was last seen still open
    signalled: bool = False         # W1183 stream: output is waiting and the serve loop was woken for it
    queue: "asyncio.Queue[TerminalInput]" = field(default_factory=asyncio.Queue)
    task: Any = None
    # W1258 (the keeper's review of #2098): this opening's stream id, sent with every stream message. A restarted relay
    # opens the terminal afresh under a new one, which is how the page tells a new stream from a late copy of the old.
    stream_id: str = field(default_factory=lambda: secrets.token_urlsafe(9))
    # this terminal's room, when the board offered one and this relay joined it
    room_id: str = ""
    room_generation: int = 0
    room_joined: bool = False
    room_client: Any = None
    room_out: int = 0                    # the n of the last piece sent over the room
    # Keys from the room in order, one stream per sender: each of the owner's browsers (its member id and generation,
    # which the platform adds to its messages) numbers its own sends from 1; a room with one page is the stream "".
    room_senders: dict[str, "RoomSender"] = field(default_factory=dict)
    room_refusal: str = ""               # the last refusal logged, so a run of the same one logs once
    # The owner's browsers that asked for a whole screen of their own (member id to member generation), served by the
    # next whole screen, each copy addressed to its member at its own n (kdcube data_bus rooms, owner_client_control)
    room_snapshots: dict[str, str] = field(default_factory=dict)
    # The board offered this terminal a room: its screen goes only over a room from now on, never the board's way,
    # until the board's own offer names no room.
    room_lane: bool = False
    ask_board: bool = False         # _ask_board: the next whole screen goes the board's way once, past any room


class TerminalHost:
    """The open terminals of this relay, one per agent; started by the relay with this machine's host config.

    ``publish_for(worker_name)`` gives the agent Card's direct call ``(project_ref, action, payload)``."""

    def __init__(self, host: Any, publish_for: Callable[[str], Publish | None], *, tmux: TerminalTmux | None = None,
                 clock: Callable[[], float] | None = None, runner: Callable[[Any], AgentRunner] = AgentRunner,
                 capture_seconds: float = CAPTURE_SECONDS,
                 stream_for: Callable[[str], Publish | None] | None = None,
                 room_for: Callable[[str, str], Any] | None = None) -> None:
        self.host = host
        self.publish_for = publish_for
        # W1183 stream: the agent Card's Data Bus send for its output, else the screen's own route (publish_for)
        self.stream_for = stream_for or (lambda name: None)
        # the agent Card's live Data Bus client for (agent, project), the one its stream uses: the room's member
        self.room_for = room_for or (lambda name, project: None)
        self._rooms: dict[str, str] = {}     # room id -> terminal id
        self.tmux = tmux or TerminalTmux()
        self.clock = clock or time.monotonic
        self.runner = runner(host)
        self.capture_seconds = capture_seconds
        self.terminals: dict[str, Terminal] = {}
        # W1183 stream: one pipe per agent pane, shared by every open terminal of it (the coordinator's decision)
        self._streams: dict[str, dict[str, Any]] = {}
        self._early: dict[str, list[tuple[float, TerminalInput]]] = {}
        self._tasks: set[Any] = set()

    # --- the relay's hook -------------------------------------------------------------------------------------------

    def use(self, host: Any) -> None:
        """End-to-end rerun 2 (7 Dec 2026): the relay's current config, so an agent Run started after this host was
        made (and enrolled since) is known to the terminal (it refused work_agent_terminal_agent_unknown)."""

        self.host = host
        self.runner.host = host

    def on_input(self, worker_name: str, project_ref: str, event: Mapping[str, Any]) -> bool:
        """A push for this channel: True when it is a terminal input (consumed, applied or refused by code)."""

        if not is_input_event(event):
            return False
        try:
            item = input_from(event)
        except DomainError as exc:
            _log("refused", exc.code, agent=worker_name)
            return True
        if item.project_ref and item.project_ref != project_ref:
            _log("refused", "work_agent_terminal_wrong_project", terminal=_short(item.terminal_id))
            # Said to the board for the project the push names, so the page shows why instead of a timeout (the
            # operator's live test, 11:00Z); a board that refuses even that leaves only this log line.
            task = asyncio.get_running_loop().create_task(self._refuse_to_board(
                worker_name, item.project_ref, item.terminal_id, "work_agent_terminal_wrong_project"))
            self._tasks.add(task)
            task.add_done_callback(self._tasks.discard)
            return True
        task = asyncio.get_running_loop().create_task(self._take(worker_name, project_ref, item))
        self._tasks.add(task)
        task.add_done_callback(self._tasks.discard)
        return True

    async def _refuse_to_board(self, worker_name: str, project_ref: str, terminal_id: str, code: str) -> None:
        publish = self.publish_for(worker_name)
        if publish is None:
            return
        try:
            await publish(project_ref, SCREEN_ACTION, {"terminal_id": terminal_id, "state": "refused", "code": code})
        except Exception as exc:  # noqa: BLE001 - logged by code; nothing of the screen is in it
            _log("refused", str(getattr(exc, "code", "") or type(exc).__name__), terminal=_short(terminal_id),
                 step="tell_board")

    def on_sign_in_input(self, event: Mapping[str, Any]) -> bool:
        """W1177 sign-in: a push to the machine's own Card. Applied only for a terminal opened for a sign-in Run this
        relay holds (its login still open); anything else is refused by code."""

        if not is_input_event(event):
            return False
        try:
            item = input_from(event)
        except DomainError as exc:
            _log("refused", exc.code, agent=SIGN_IN_KEY)
            return True
        task = asyncio.get_running_loop().create_task(self._take(SIGN_IN_KEY, item.project_ref, item))
        self._tasks.add(task)
        task.add_done_callback(self._tasks.discard)
        return True

    async def end_sign_ins(self) -> None:
        """The machine's connection closed: every sign-in terminal ends, and nothing more reaches them."""

        for terminal in [t for t in self.terminals.values() if t.worker_name == SIGN_IN_KEY]:
            await self._end(terminal, "sign_in_over", publish=False)

    def _still_held(self, terminal: Terminal) -> bool:
        if not terminal.request_id:
            return True
        now = self.clock()
        if now - terminal.held_at < HELD_CHECK_SECONDS:
            return True
        row = self.runner.held_sign_ins().get(terminal.request_id)
        if row is None or row["session_id"] != terminal.session_id:
            return False
        terminal.held_at = now
        return True

    async def _take(self, worker_name: str, project_ref: str, item: TerminalInput) -> None:
        if item.op == "open":
            await self._open(worker_name, project_ref, item)
            return
        terminal = self.terminals.get(item.terminal_id)
        if terminal is None:
            # Arrived before its open: held for GAP_SECONDS, then dropped.
            held = self._early.setdefault(item.terminal_id, [])
            if len(held) < EARLY_MAX:
                held.append((self.clock(), item))
            return
        if terminal.worker_name != worker_name:
            _log("refused", "work_agent_terminal_wrong_agent", terminal=_short(item.terminal_id))
            return
        await terminal.queue.put(item)

    # --- open -------------------------------------------------------------------------------------------------------
    async def _open(self, worker_name: str, project_ref: str, item: TerminalInput) -> None:
        signing = worker_name == SIGN_IN_KEY
        if signing != bool(item.request_id) or (not signing and item.worker_name != worker_name):
            # an agent's channel never opens a sign-in, and the machine's Card opens nothing else
            _log("refused", "work_agent_terminal_wrong_agent", terminal=_short(item.terminal_id))
            return
        if item.terminal_id in self.terminals:
            self._room_offer(self.terminals[item.terminal_id], item)   # a renewal keeps, replaces or ends it
            return   # a repeat of the open
        try:
            resolve = self._resolve_sign_in if signing else self._resolve
            terminal = await asyncio.to_thread(resolve, item, project_ref)
        except DomainError as exc:
            _log("refused", exc.code, terminal=_short(item.terminal_id), agent=worker_name)
            await self._send(worker_name, project_ref, {"terminal_id": item.terminal_id, "state": "refused",
                                                        "code": exc.code})
            return
        # One agent session, one terminal. The operator, 11 Dec 2026: "one agent - one \"channel\", shard in that bus";
        # "for client, even if 20 windoes of the same agent is opened. its the same \"event stream\"."; "nothing should
        # fun out"; and on a second client: "if we have client 1 - server - host than what should prevent the client 1
        # from listening?". So the board keeps one terminal per agent session and every client of its owner joins it;
        # the relay captures the pane once and sends each piece once. No view replaces another (the operator, 7 Dec
        # 2026: "nothing must replace"): a second terminal for a session this relay already shows can only be a race,
        # and is refused, and the one already open is never ended for it.
        holders = [other for other in self.terminals.values() if other.session_id == terminal.session_id]
        if holders:
            _log("refused", "work_agent_terminal_already_open", terminal=_short(item.terminal_id), agent=worker_name)
            # The one held may be one the board no longer has (its close was lost while the channel reconnected). A
            # quiet pane sends nothing for it, a paused one only said so once, and one on a room sends nothing the
            # board's way, so nothing would ever find out: ask the board about it now, the board's way. If the board
            # answers not_found, it ends (_send_stream, _send_terminal) and the board's next renewal of this open,
            # within 20 s, opens it; if the board still has it, it stays and only its views redraw.
            for other in holders:
                await self._ask_board(other)
            await self._send(worker_name, project_ref, {"terminal_id": item.terminal_id, "state": "refused",
                                                        "code": "work_agent_terminal_already_open"})
            return
        if item.seq > 1:
            # W1258: the board's renewal opened it again after this relay restarted: inputs go on from that seq
            terminal.next_seq = item.seq + 1
            _log("reopened", "", terminal=_short(item.terminal_id), agent=worker_name, seq=item.seq)
        self.terminals[item.terminal_id] = terminal
        for _, early in sorted(self._early.pop(item.terminal_id, []), key=lambda pair: pair[1].seq):
            await terminal.queue.put(early)
        if item.mode == "stream":
            refusal = self._start_stream(terminal)
            if refusal == "work_agent_terminal_stream_pipe_busy":
                # Someone else's pipe on the pane (a person's own logging): it stays, and this terminal follows the
                # screen by copies instead of ending; the panel still opens and still takes keys.
                _log("screen", refusal, terminal=_short(item.terminal_id), agent=worker_name)
            elif refusal:
                await self._end(terminal, "refused", code=refusal)   # the panel says why
                return
            else:
                self._output_ready(terminal)    # the opening full screen goes out at once
                self._room_offer(terminal, item)
        terminal.task = asyncio.get_running_loop().create_task(self._serve(terminal))
        _log("opened", "", terminal=_short(item.terminal_id), agent=worker_name, session=terminal.session_id,
             mode=item.mode or "screen")

    def _resolve(self, item: TerminalInput, project_ref: str) -> Terminal:
        """The agent's board-started session from this relay's own record, checked to still be it."""

        try:
            channel = self.runner._channel(item.worker_name)
        except DomainError:
            raise _refuse("work_agent_terminal_agent_unknown", "That agent isn't recorded on this machine.") from None
        _, known = self.runner._known(channel)
        session_id = str(known.get("session_id") or "")
        name = str(known.get("name") or "")
        program = str(known.get("program") or PROGRAMS.get(channel.runtime_kind, ""))
        if not _SESSION_ID.match(session_id):
            if known.get("stopped_at"):
                raise _refuse("work_agent_terminal_agent_not_running", "That agent was stopped on this machine.")
            raise _refuse("work_agent_terminal_agent_unknown", "That agent wasn't started from the board here.")
        if not self.tmux.has_session(session_id) or self.tmux.name_of(session_id) != name \
                or not self.tmux.runs(session_id, program):
            raise _refuse("work_agent_terminal_agent_not_running", "That agent isn't running on this machine.")
        folder = str(known.get("folder") or channel.working_directory or "")
        return Terminal(terminal_id=item.terminal_id, worker_name=item.worker_name, project_ref=project_ref,
                        session_id=session_id, session_name=name, program=program,
                        folder=folder if self.runner._inside_root(folder) else "")

    def _resolve_sign_in(self, item: TerminalInput, project_ref: str) -> Terminal:
        """W1177 sign-in: the Run session this relay holds for that request, its login still open, for the Run's own
        name and project; nothing else is ever opened through the machine's Card."""

        row = self.runner.held_sign_ins().get(item.request_id)
        if row is None or row["key"] != f"run:{item.worker_name}" or (row["project_ref"] and row["project_ref"] != project_ref):
            raise _refuse("work_agent_terminal_sign_in_not_held", "That sign-in isn't open on this machine.")
        return Terminal(terminal_id=item.terminal_id, worker_name=SIGN_IN_KEY, project_ref=project_ref,
                        session_id=row["session_id"], session_name=row["name"], program=row["program"], folder="",
                        request_id=item.request_id, held_at=self.clock())

    # --- serving one terminal ---------------------------------------------------------------------------------------
    async def _serve(self, terminal: Terminal) -> None:
        try:
            while terminal.terminal_id in self.terminals:
                tick = self._stream_wait(terminal) if terminal.chunks is not None else self.capture_seconds
                tick = self._settle_wait(terminal, tick)
                try:
                    item = await asyncio.wait_for(terminal.queue.get(), timeout=tick)
                except asyncio.TimeoutError:
                    item = None
                if item is _OUTPUT_READY:
                    terminal.signalled = False
                    item = None
                if item is not None:
                    # keys from the room are already in the room's order (its own n); the board's in seq
                    ordered = [item] if item.lane == "room" else self._in_order(terminal, item)
                    for ready in ordered:
                        if not await self._apply(terminal, ready):
                            return
                    if not terminal.queue.empty():
                        continue
                for ready in self._gap_passed(terminal):
                    if not await self._apply(terminal, ready):
                        return
                await self._resize_settled(terminal)
                self._expire_parts(terminal)
                step = self._stream_step if terminal.chunks is not None else self._screen
                if not await step(terminal):
                    return
        except asyncio.CancelledError:
            raise
        except Exception as exc:  # noqa: BLE001 - one terminal's failure ends it, never the relay
            _log("failed", str(getattr(exc, "code", "") or type(exc).__name__), terminal=_short(terminal.terminal_id))
            await self._end(terminal, "failed", code="work_agent_terminal_failed")

    def _in_order(self, terminal: Terminal, item: TerminalInput) -> list[TerminalInput]:
        if item.seq < terminal.next_seq or item.seq in terminal.waiting:
            return []   # a repeat
        if item.seq > terminal.next_seq:
            terminal.waiting[item.seq] = (self.clock(), item)
            return []
        ready = [item]
        terminal.next_seq += 1
        while terminal.next_seq in terminal.waiting:
            ready.append(terminal.waiting.pop(terminal.next_seq)[1])
            terminal.next_seq += 1
        return ready

    def _gap_passed(self, terminal: Terminal) -> list[TerminalInput]:
        if not terminal.waiting:
            return []
        oldest = min(at for at, _ in terminal.waiting.values())
        if self.clock() - oldest < GAP_SECONDS:
            return []
        lost = min(terminal.waiting) - terminal.next_seq
        _log("refused", "work_agent_terminal_keys_out_of_order", terminal=_short(terminal.terminal_id), missing=lost)
        terminal.next_seq = min(terminal.waiting)
        ready: list[TerminalInput] = []
        while terminal.next_seq in terminal.waiting:
            ready.append(terminal.waiting.pop(terminal.next_seq)[1])
            terminal.next_seq += 1
        return ready

    async def _apply(self, terminal: Terminal, item: TerminalInput) -> bool:
        """Apply one input in order; False when it ended the terminal."""

        if item.op == "close":
            await self._end(terminal, item.reason, publish=False)
            return False
        if not await asyncio.to_thread(self._still_held, terminal):   # the login is done, or its time is up
            await self._end(terminal, "sign_in_over", code="work_agent_terminal_sign_in_over")
            return False
        if item.op == "file" and terminal.request_id:   # files go to the agent once it has joined
            _log("refused", "work_agent_terminal_sign_in_no_files", terminal=_short(terminal.terminal_id))
            return True
        if item.op == "paste":
            return await self._paste_part(terminal, item)
        if item.op == "file":
            return await self._file_part(terminal, item)
        if not await self._live(terminal):
            return terminal.terminal_id in self.terminals
        if item.op == "history":
            await self._history(terminal, item)
            return True
        if item.op == "resize":
            want = (item.cols, item.rows)
            if self.clock() < terminal.size_settle_until:
                terminal.size_want = want      # applied when the window ends (_resize_settled), the last one only
            elif want != terminal.size:
                terminal.size_want = None
                await self._resize(terminal, want)
            return True
        sent = True
        if item.text:
            sent = await asyncio.to_thread(self.tmux.send_text, terminal.session_id, item.text)
        if sent and item.key:
            sent = await asyncio.to_thread(self.tmux.send_key, terminal.session_id, item.key)
        if not sent:
            # the reason and the size, never the text (rule 2); the page is told over the room, as a paste is
            _log("failed", "work_agent_terminal_keys_failed", terminal=_short(terminal.terminal_id),
                 bytes=len(item.text.encode("utf-8")), reason=_failure(self.tmux))
            if item.lane == "room":
                self._room_refuse(terminal, item.room_member, item.room_n, "work_agent_terminal_keys_failed")
        return True

    async def _resize(self, terminal: Terminal, want: tuple[int, int]) -> None:
        terminal.size_settle_until = self.clock() + RESIZE_SETTLE_SECONDS
        if not await asyncio.to_thread(self.tmux.resize, terminal.session_id, want[0], want[1]):
            _log("failed", "work_agent_terminal_resize_failed", terminal=_short(terminal.terminal_id))
            return
        _log("resized", "", terminal=_short(terminal.terminal_id), cols=want[0], rows=want[1])
        terminal.size, terminal.resized = want, True
        # The next screen goes at once, at that size (a full screen carries cols and rows).
        terminal.last_frame = ""
        if terminal.chunks is not None:
            terminal.chunks.resync()

    async def _resize_settled(self, terminal: Terminal) -> None:
        """The resize that waited for the settle window, once it ended: applied unless it is the size already there."""

        want = terminal.size_want
        if want is None or self.clock() < terminal.size_settle_until:
            return
        terminal.size_want = None
        if want != terminal.size and await self._live(terminal):
            await self._resize(terminal, want)

    def _settle_wait(self, terminal: Terminal, wait: float) -> float:
        if terminal.size_want is None:
            return wait
        return min(wait, max(0.01, terminal.size_settle_until - self.clock()))

    async def _live(self, terminal: Terminal) -> bool:
        """Whether input may pass now: the session is still the agent's and its recorded program is in front."""

        pane = await asyncio.to_thread(self.tmux.pane, terminal.session_id)
        if pane is None:
            await self._end(terminal, "gone", code="work_agent_terminal_agent_not_running")
            return False
        # Input passes only while the agent holds the pane's foreground group (in_front): never into a password prompt.
        if not await asyncio.to_thread(self.tmux.in_front, terminal.session_id, terminal.program):
            _log("refused", "work_agent_terminal_paused", terminal=_short(terminal.terminal_id))
            return False
        return True

    # --- paste ------------------------------------------------------------------------------------------------------
    async def _paste_part(self, terminal: Terminal, item: TerminalInput) -> bool:
        held = terminal.pastes.setdefault(item.part_id, _Parts(parts=item.parts, started=self.clock()))
        if held.parts != item.parts:
            terminal.pastes.pop(item.part_id, None)
            self._paste_refused(terminal, item, "work_agent_terminal_paste_incomplete")
            return True
        held.chunks[item.part] = item.text
        held.size += len(item.text.encode("utf-8"))
        if held.size > PASTE_MAX:
            terminal.pastes.pop(item.part_id, None)
            self._paste_refused(terminal, item, "work_agent_terminal_paste_too_large")
            return True
        if len(held.chunks) < held.parts:
            return True
        terminal.pastes.pop(item.part_id, None)
        text = pasted_text("".join(held.chunks[i] for i in range(1, held.parts + 1)))
        if not text or not await self._live(terminal):
            return terminal.terminal_id in self.terminals
        buffer = f"pb-paste-{secrets.token_hex(4)}"
        if not await asyncio.to_thread(self.tmux.paste, terminal.session_id, buffer, text):
            _log("failed", "work_agent_terminal_paste_failed", terminal=_short(terminal.terminal_id),
                 bytes=len(text.encode("utf-8")), reason=_failure(self.tmux))
            if item.lane == "room":
                self._room_refuse(terminal, item.room_member, item.room_n, "work_agent_terminal_paste_failed")
        else:
            _log("pasted", "", terminal=_short(terminal.terminal_id), bytes=len(text.encode("utf-8")))
        return True

    def _paste_refused(self, terminal: Terminal, item: TerminalInput, code: str) -> None:
        _log("refused", code, terminal=_short(terminal.terminal_id), **({"step": "room"} if item.lane == "room" else {}))
        if item.lane == "room":
            self._room_refuse(terminal, item.room_member, item.room_n, code)

    # --- files ------------------------------------------------------------------------------------------------------
    async def _file_part(self, terminal: Terminal, item: TerminalInput) -> bool:
        short = _short(terminal.terminal_id)
        held = terminal.files.get(item.part_id)
        if held is None:
            if len(terminal.saved) >= FILES_PER_OPEN or len(terminal.files) >= FILES_IN_TRANSIT:
                _log("refused", "work_agent_terminal_file_limit", terminal=short)
                return True
            held = terminal.files[item.part_id] = _Parts(parts=item.parts, started=self.clock(), size=item.size,
                                                         sha256=item.sha256, name=item.name)
        if (held.parts, held.size, held.sha256) != (item.parts, item.size, item.sha256):
            terminal.files.pop(item.part_id, None)
            _log("refused", "work_agent_terminal_file_incomplete", terminal=short)
            return True
        try:
            held.chunks[item.part] = base64.b64decode(item.data, validate=True)
        except ValueError:
            terminal.files.pop(item.part_id, None)
            _log("refused", "work_agent_terminal_input_invalid", terminal=short)
            return True
        if sum(len(chunk) for chunk in held.chunks.values()) > held.size:
            terminal.files.pop(item.part_id, None)
            _log("refused", "work_agent_terminal_file_too_large", terminal=short)
            return True
        if len(held.chunks) < held.parts:
            return True
        terminal.files.pop(item.part_id, None)
        content = b"".join(held.chunks[i] for i in range(1, held.parts + 1))
        digest = hashlib.sha256(content).hexdigest()
        if len(content) != held.size or digest != held.sha256:
            _log("refused", "work_agent_terminal_file_hash_mismatch", terminal=short, bytes=len(content))
            return True
        if terminal.saved_bytes + len(content) > OPEN_TOTAL:
            _log("refused", "work_agent_terminal_file_limit", terminal=short)
            return True
        if not await self._live(terminal):
            return terminal.terminal_id in self.terminals
        try:
            path = await asyncio.to_thread(self._write, terminal, held.name, content)
        except DomainError as exc:
            _log("refused", exc.code, terminal=short, bytes=len(content))
            return True
        terminal.saved.append(path)
        terminal.saved_bytes += len(content)
        ext = path.rpartition(".")[2] if "." in os.path.basename(path) else ""
        _log("saved", "", terminal=short, bytes=len(content), ext=ext or "-", sha=digest[:8])
        typed = path if re.fullmatch(r"[A-Za-z0-9_./-]+", path) else shlex.quote(path)
        if not await asyncio.to_thread(self.tmux.send_text, terminal.session_id, typed):
            _log("failed", "work_agent_terminal_keys_failed", terminal=short, step="file_path", reason=_failure(self.tmux))
        return True

    def _write(self, terminal: Terminal, page_name: str, content: bytes) -> str:
        if not terminal.folder:
            raise _refuse("work_agent_terminal_file_no_folder", "The agent's folder isn't inside an approved root.")
        folder = Path(terminal.folder) / PASTE_FOLDER
        try:
            os.mkdir(folder, 0o700)
        except FileExistsError:
            pass
        except OSError:
            raise _refuse("work_agent_terminal_file_write_failed", "The file couldn't be saved.") from None
        info = os.lstat(folder)
        if stat.S_ISLNK(info.st_mode) or not stat.S_ISDIR(info.st_mode):
            raise _refuse("work_agent_terminal_file_folder_refused", "The paste folder isn't a plain folder.")
        flags = os.O_WRONLY | os.O_CREAT | os.O_EXCL | getattr(os, "O_NOFOLLOW", 0)
        for _ in range(5):
            path = folder / saved_name(page_name, secrets.token_hex(4))
            try:
                fd = os.open(path, flags, 0o600)
            except FileExistsError:
                continue
            except OSError:
                raise _refuse("work_agent_terminal_file_write_failed", "The file couldn't be saved.") from None
            try:
                os.fchmod(fd, 0o600)
                view = memoryview(content)
                while view:
                    view = view[os.write(fd, view):]
            except OSError:
                os.close(fd)
                _unlink(path)
                raise _refuse("work_agent_terminal_file_write_failed", "The file couldn't be saved.") from None
            os.close(fd)
            return str(path)
        raise _refuse("work_agent_terminal_file_write_failed", "The file couldn't be saved.")

    def _expire_parts(self, terminal: Terminal) -> None:
        now = self.clock()
        for book, code in ((terminal.pastes, "work_agent_terminal_paste_incomplete"),
                           (terminal.files, "work_agent_terminal_file_incomplete")):
            for key in [k for k, held in book.items() if now - held.started > PART_SECONDS]:
                book.pop(key, None)
                _log("refused", code, terminal=_short(terminal.terminal_id))
        for key in [k for k, held in self._early.items() if held and now - held[0][0] > GAP_SECONDS]:
            self._early.pop(key, None)

    # --- the screen -------------------------------------------------------------------------------------------------
    async def _screen(self, terminal: Terminal) -> bool:
        if not await asyncio.to_thread(self._still_held, terminal):   # nothing is shown after the login
            await self._end(terminal, "sign_in_over", code="work_agent_terminal_sign_in_over")
            return False
        pane = await asyncio.to_thread(self.tmux.pane, terminal.session_id)
        if pane is None:
            await self._end(terminal, "gone", code="work_agent_terminal_agent_not_running")
            return False
        cols, rows = pane[1], pane[2]
        cursor = (pane[3], pane[4]) if len(pane) >= 5 else None
        # Rerun 4: tmux's front name is the wrapper shell after Run and Claude Code's version after Resume, so it
        # can't decide. The coordinator's decision after #1264: the screen pauses when the pane's foreground process
        # group doesn't hold the agent (in_front), so a sudo or ssh password prompt it starts is never shown.
        if not await asyncio.to_thread(self.tmux.in_front, terminal.session_id, terminal.program):
            if terminal.state != "paused":
                if await self._send_terminal(terminal, {"state": "paused", "code": "work_agent_terminal_paused"}):
                    terminal.state, terminal.last_frame = "paused", ""
            return terminal.terminal_id in self.terminals
        text = await asyncio.to_thread(self.tmux.capture, terminal.session_id, colours=True)
        if text is not None and len(text.encode("utf-8")) > FRAME_MAX:
            text = await asyncio.to_thread(self.tmux.capture, terminal.session_id, colours=False)
        if text is None:
            return True
        if len(text.encode("utf-8")) > FRAME_MAX:
            if terminal.state != "refused":
                if await self._send_terminal(terminal, {"state": "refused",
                                                        "code": "work_agent_terminal_screen_too_large"}):
                    terminal.state, terminal.last_frame = "refused", ""
            return terminal.terminal_id in self.terminals
        # The cursor moves without the text changing (typing over a space, the prompt): it counts as a change, and so
        # does a change of the program's terminal modes (it turned the mouse reports on or off).
        modes = await asyncio.to_thread(self._modes, terminal)
        shown = text if cursor is None else f"{cursor[0]},{cursor[1]}\n{text}"
        if modes is not None:
            shown = f"{sorted(modes.items())}\n{shown}"
        if terminal.state == "frame" and shown == terminal.last_frame \
                and self.clock() - terminal.last_sent < REFRESH_SECONDS:
            return True
        frame: dict[str, Any] = {"state": "frame", "text": text, "cols": cols, "rows": rows}
        if cursor is not None and 0 <= cursor[0] <= cols and 0 <= cursor[1] < rows:
            frame["cursor_x"], frame["cursor_y"] = cursor
        if modes is not None:
            frame["modes"] = modes
        if await self._send_terminal(terminal, frame):
            terminal.state, terminal.last_frame, terminal.last_sent = "frame", shown, self.clock()
        return terminal.terminal_id in self.terminals

    async def _ask_board(self, terminal: Terminal) -> None:
        """Make the held terminal send the board its next message the board's way, whatever its lane or pause: a frame
        terminal its next frame even when nothing changed; a paused stream its paused state again (what its views
        already show); any other stream its next whole screen, routed once past its room (both lanes feed the page's
        one assembler, and the piece keeps its seq). A board that no longer has it answers not_found, which ends it."""

        if terminal.chunks is None:
            terminal.last_sent = 0.0
        elif terminal.chunks.paused:
            await self._send_stream(terminal, {"state": "paused", "code": "work_agent_terminal_paused"})
        else:
            terminal.ask_board = True
            terminal.chunks.resync()

    # --- W1183: the program's output as a stream ----------------------------------------------------------------------
    def _start_stream(self, terminal: Terminal) -> str:
        """Start the pane's stream for its one terminal: "" when streaming, else the refusal code for the panel."""

        from .terminal_stream import ChunkQueue, OutputStream, stream_folder

        async def send(payload: dict[str, Any]) -> bool:
            return await self._send_stream(terminal, payload)

        async def full_screen() -> dict[str, Any] | None:
            return await asyncio.to_thread(self._full_screen, terminal)

        terminal.chunks = ChunkQueue(send=send, full_screen=full_screen, clock=self.clock,
                                     on_ready=lambda: self._output_ready(terminal))
        try:
            folder = stream_folder(getattr(self.host, "field_root", "") or Path.home() / ".kdcube")
        except OSError:
            terminal.chunks = None
            return "work_agent_terminal_stream_unavailable"
        session = terminal.session_id

        def deliver(data: bytes) -> None:
            if self.terminals.get(terminal.terminal_id) is terminal and terminal.chunks is not None:
                terminal.chunks.add(data)

        output = OutputStream(self.tmux, session, folder, terminal.terminal_id, deliver)
        if not output.start():
            terminal.chunks = None
            busy = self.tmux.pane_piped(session) is not False
            return "work_agent_terminal_stream_pipe_busy" if busy else "work_agent_terminal_stream_unavailable"
        # One foreground answer per pane, shared by its views (the pause rule): checked under the lock, at most every
        # STREAM_FRONT_SECONDS while there is output to send, and rarely otherwise.
        self._streams[session] = {"output": output, "terminals": {terminal.terminal_id},
                                  "front": "", "front_at": float("-inf"), "lock": asyncio.Lock()}
        return ""

    def _output_ready(self, terminal: Terminal) -> None:
        """The stream has something to send: wake this terminal's serve loop now, once until it runs."""

        if not terminal.signalled and terminal.terminal_id in self.terminals:
            terminal.signalled = True
            terminal.queue.put_nowait(_OUTPUT_READY)   # type: ignore[arg-type]

    def _stream_wait(self, terminal: Terminal) -> float:
        """How long the serve loop may sleep when nothing arrives: output wakes it at once, so this only paces the
        pane check (paused, idle), an input gap and a backoff."""

        chunks = terminal.chunks
        wait = STREAM_PAUSED_SECONDS if chunks.paused else STREAM_IDLE_SECONDS
        if terminal.waiting:
            wait = min(wait, GAP_SECONDS / 4)
        if chunks.pending or chunks.need_screen or chunks.need_targeted:
            wait = min(wait, STREAM_FRONT_SECONDS)   # something not sent yet (a screen that failed): try again soon
        screen_in = chunks.screen_in()
        if screen_in is not None:
            wait = min(wait, max(0.01, screen_in))   # over the bucket: the next whole screen's turn
        tail_in = chunks.tail_in() if terminal.room_joined else None
        if tail_in is not None:
            wait = min(wait, max(0.05, tail_in))     # W1183 S5: the stream's last seq, once it has been quiet
        retry_in = terminal.stream_retry_at - self.clock()
        if retry_in > 0:
            return max(0.05, retry_in)                # backing off: nothing goes out before the retry time
        return wait

    async def _front(self, terminal: Terminal, fresh_for: float) -> str:
        """The pane's foreground answer for this terminal's program: "front", "back" or "gone". One check per pane,
        shared by its views, reused while younger than ``fresh_for``."""

        shared = self._streams.get(terminal.session_id)
        if shared is None:
            pane = await asyncio.to_thread(self.tmux.pane, terminal.session_id)
            if pane is None:
                return "gone"
            return "front" if await asyncio.to_thread(self.tmux.in_front, terminal.session_id, terminal.program) \
                else "back"
        async with shared["lock"]:
            if shared["front"] == "gone" or (shared["front"] and self.clock() - shared["front_at"] < fresh_for):
                return shared["front"]
            pane = await asyncio.to_thread(self.tmux.pane, terminal.session_id)
            if pane is None:
                answer = "gone"
            else:
                front = await asyncio.to_thread(self.tmux.in_front, terminal.session_id, terminal.program)
                answer = "front" if front else "back"
            shared["front"], shared["front_at"] = answer, self.clock()
            return answer

    def _leave_stream(self, terminal: Terminal) -> None:
        """This terminal leaves the pane's stream; the pipe closes when the last of ours leaves (and it is ours)."""

        shared = self._streams.get(terminal.session_id)
        if shared is not None:
            shared["terminals"].discard(terminal.terminal_id)
            if not shared["terminals"]:
                self._streams.pop(terminal.session_id, None)
                shared["output"].stop()
        terminal.chunks = None

    def _modes(self, terminal: Terminal) -> dict[str, Any] | None:
        """The pane's terminal modes (TerminalTmux.modes), or None when this tmux can't read them."""

        read = getattr(self.tmux, "modes", None)
        return read(terminal.session_id) if callable(read) else None

    def _full_screen(self, terminal: Terminal) -> dict[str, Any] | None:
        """The whole screen, ready to write to a reset terminal: clear, the lines, then the cursor where tmux has it."""

        pane = self.tmux.pane(terminal.session_id)
        text = self.tmux.capture(terminal.session_id, colours=True)
        if pane is None or text is None:
            return None
        cols, rows = pane[1], pane[2]
        cursor = (pane[3], pane[4]) if len(pane) >= 5 else (0, 0)
        body = "\x1b[H\x1b[2J" + "\r\n".join(text.split("\n")[:rows]) + f"\x1b[{cursor[1] + 1};{cursor[0] + 1}H"
        screen: dict[str, Any] = {"raw": body.encode("utf-8"), "cols": cols, "rows": rows, "cursor_x": cursor[0],
                                  "cursor_y": cursor[1]}
        # the modes the program asked for, so a view starting from this screen sets them too (the raw output that
        # asked for them went before this screen, and a view that joins or resyncs never saw it)
        modes = self._modes(terminal)
        if modes is not None:
            screen["modes"] = modes
        return screen

    async def _stream_step(self, terminal: Terminal) -> bool:
        """One tick of the stream: the pause rule at most every FRONT_SECONDS, then what waits goes out in order."""

        chunks = terminal.chunks
        now = self.clock()
        if now < terminal.stream_retry_at:
            return terminal.terminal_id in self.terminals      # backing off after a failed send; then a full screen
        # Output goes out only after a foreground answer at most STREAM_FRONT_SECONDS old (the pause rule); with nothing
        # to send, the pane is looked at only to notice a resume (paused) or that it is gone (idle).
        if chunks.pending or chunks.need_screen or chunks.need_targeted:
            fresh_for = STREAM_FRONT_SECONDS
        else:
            fresh_for = STREAM_PAUSED_SECONDS if chunks.paused else STREAM_IDLE_SECONDS
        front = await self._front(terminal, fresh_for)
        if front == "gone":
            await self._end(terminal, "gone", code="work_agent_terminal_agent_not_running")
            return False
        if front == "back":
            if not chunks.paused:
                chunks.pause()
                if not await self._send_stream(terminal, {"state": "paused", "code": "work_agent_terminal_paused"}):
                    return terminal.terminal_id in self.terminals
            return terminal.terminal_id in self.terminals
        chunks.resume()
        if not await chunks.flush():
            return terminal.terminal_id in self.terminals
        return terminal.terminal_id in self.terminals

    async def _send_stream(self, terminal: Terminal, payload: Mapping[str, Any]) -> bool:
        """One stream message with the agent's own Card over its Data Bus socket. False stops this tick's sending.

        Without the socket (the coordinator's decision, no stopgaps): the panel is told once that the live connection
        is unavailable, and the stream tries again after a backoff (1 s, doubling, at most 15 s) with a full screen;
        nothing is sent by HTTPS per chunk."""

        if payload.get("state") == "tail":
            # W1183 S5: the last seq, said only over a joined room (a page behind it asks for a whole screen). Never
            # the board's way: a board that predates it would refuse it, and nothing is lost when it isn't said.
            if terminal.room_lane and terminal.room_joined:
                await self._room_send_piece(terminal, payload)
            return True
        if terminal.ask_board and payload.get("state") == "screen":
            terminal.ask_board = False    # _ask_board: this whole screen goes the board's way, past the room, once
        elif terminal.room_lane and payload.get("state") in {"output", "screen"}:
            if terminal.room_joined and await self._room_send_piece(terminal, payload):
                if terminal.stream_down:
                    _log("resumed", "", terminal=_short(terminal.terminal_id), step="room")
                terminal.stream_down, terminal.stream_delay, terminal.stream_retry_at = False, 0.0, 0.0
            # A piece the room didn't carry is dropped, never sent the board's way: the next join (the same room again,
            # or the board's next offer at its renewal) sends a whole screen first (_room_join), and a terminal the
            # board ended is ended by the board.
            return True
        route = self.stream_for(terminal.worker_name)
        try:
            if route is None:
                raise DomainError("work_agent_terminal_stream_no_socket", "No live connection for this agent.",
                                  status=503)
            await asyncio.wait_for(route(terminal.project_ref, SCREEN_ACTION, {
                "terminal_id": terminal.terminal_id, "stream": terminal.stream_id, **payload}), SEND_SECONDS)
        except asyncio.TimeoutError:
            _log("failed", "work_agent_terminal_send_timeout", terminal=_short(terminal.terminal_id), step="stream",
                 seconds=SEND_SECONDS)
            self._stream_backoff(terminal)
            return False
        except DomainError as exc:
            if exc.code in {"work_agent_terminal_not_found", "work_agent_terminal_wrong_sender"}:
                _log("refused", exc.code, terminal=_short(terminal.terminal_id), step="stream")
                await self._end(terminal, "board", publish=False)
                return False
            if exc.code == "work_agent_terminal_stream_no_socket":
                self._stream_backoff(terminal)
                if not terminal.stream_down:
                    terminal.stream_down = True
                    _log("refused", exc.code, terminal=_short(terminal.terminal_id), step="stream")
                    # one message, with the code the page shows ("That machine's live connection isn't available...")
                    await self._send_terminal(terminal, {"state": "unavailable",
                                                         "code": "work_agent_terminal_stream_unavailable"})
                return False
            _log("refused", exc.code, terminal=_short(terminal.terminal_id), step="stream")
            self._stream_backoff(terminal)          # a failing board is retried after 1 s, doubling, never at once
            return False
        except Exception as exc:  # noqa: BLE001 - a lost message: a full screen follows, after the backoff
            _log("failed", type(exc).__name__, terminal=_short(terminal.terminal_id), step="stream")
            self._stream_backoff(terminal)
            return False
        if terminal.stream_down:
            _log("resumed", "", terminal=_short(terminal.terminal_id), step="stream")
        terminal.stream_down, terminal.stream_delay, terminal.stream_retry_at = False, 0.0, 0.0
        return True

    def _stream_backoff(self, terminal: Terminal) -> None:
        """After any failed send: the next try waits 1 s, doubling, at most 15 s, and then sends a full screen."""

        terminal.stream_delay = min(15.0, max(1.0, terminal.stream_delay * 2))
        terminal.stream_retry_at = self.clock() + terminal.stream_delay
        if terminal.chunks is not None:
            terminal.chunks.resync(wake=False)

    async def _send_terminal(self, terminal: Terminal, payload: Mapping[str, Any]) -> bool:
        answer = await self._send(terminal.worker_name, terminal.project_ref,
                                  {"terminal_id": terminal.terminal_id, **payload})
        if answer in {"work_agent_terminal_not_found", "work_agent_terminal_wrong_sender"}:
            await self._end(terminal, "board", publish=False)
            return False
        return answer == ""

    async def _history(self, terminal: Terminal, item: TerminalInput) -> None:
        """Scrolling back: the asked lines of the agent's window history, to the opener's page only. Read while the
        agent is live, like the screen; nothing is sent to the agent. With colours when they fit, else plain, else
        fewer lines; one line that still doesn't fit is refused by code."""

        count, colours, found = item.count, True, None
        while True:
            found = await asyncio.to_thread(self.tmux.history, terminal.session_id, item.before, count, colours=colours)
            if found is None:
                await self._end(terminal, "gone", code="work_agent_terminal_agent_not_running")
                return
            if len(found[0].encode("utf-8")) <= FRAME_MAX:
                break
            if colours:
                colours = False
            elif count > 1:
                count //= 2
            else:
                _log("refused", "work_agent_terminal_screen_too_large", terminal=_short(terminal.terminal_id),
                     step="history")
                await self._send(terminal.worker_name, terminal.project_ref, {
                    "terminal_id": terminal.terminal_id, "state": "history", "before": item.before, "count": 0,
                    "history_size": found[1], "code": "work_agent_terminal_screen_too_large"})
                return
        text, size, given = found
        _log("history", "", terminal=_short(terminal.terminal_id), before=item.before, lines=given, size=size,
             colours=colours)
        await self._send(terminal.worker_name, terminal.project_ref, {
            "terminal_id": terminal.terminal_id, "state": "history", "text": text, "before": item.before,
            "count": given, "history_size": size})

    async def _send(self, worker_name: str, project_ref: str, payload: Mapping[str, Any]) -> str:
        """Publish one screen payload with the agent's own Card: "" on success, else the refusal code."""

        publish = self.publish_for(worker_name)
        if publish is None:
            _log("refused", "work_agent_terminal_no_route", agent=worker_name)
            return "work_agent_terminal_no_route"
        try:
            await asyncio.wait_for(publish(project_ref, SCREEN_ACTION, dict(payload)), SEND_SECONDS)
        except asyncio.TimeoutError:
            _log("failed", "work_agent_terminal_send_timeout", terminal=_short(str(payload.get("terminal_id") or "")),
                 step="screen", seconds=SEND_SECONDS)
            return "work_agent_terminal_send_timeout"
        except DomainError as exc:
            _log("refused", exc.code, terminal=_short(str(payload.get("terminal_id") or "")), step="screen")
            return exc.code
        except Exception as exc:  # noqa: BLE001 - lost: the next change is sent again
            _log("failed", type(exc).__name__, terminal=_short(str(payload.get("terminal_id") or "")), step="screen")
            return "work_agent_terminal_screen_failed"
        return ""

    # --- the terminal's Data Bus room ----------------------------------------------------------------------------
    def _room_offer(self, terminal: Terminal, item: TerminalInput) -> None:
        """The board's open (first or a renewal) names the room, or none: keep the joined one, join a new one, or leave
        it (today's path). Only a streaming terminal uses a room."""

        wanted = item.room_id if terminal.chunks is not None else ""
        if wanted and wanted == terminal.room_id:
            if not terminal.room_joined and terminal.room_client is None:
                self._spawn(self._room_join(terminal, wanted))   # an earlier join failed: try again
            return
        if not wanted and not terminal.room_id:
            return
        self._room_leave(terminal)
        if terminal.chunks is not None:
            terminal.chunks.use_room_rate(bool(wanted))   # a room stores nothing: its larger bucket
        if not wanted:
            terminal.room_lane = False
            _log("durable", "terminal_room_none", terminal=_short(terminal.terminal_id))
            return
        terminal.room_lane = True
        terminal.room_id, terminal.room_generation = wanted, item.room_generation
        self._rooms[wanted] = terminal.terminal_id
        self._spawn(self._room_join(terminal, wanted))

    async def _room_join(self, terminal: Terminal, room_id: str) -> None:
        client = self.room_for(terminal.worker_name, terminal.project_ref)
        terminal.room_client = client     # marks a join in flight; cleared when it fails
        answer: Mapping[str, Any] = {"ok": False, "error": "room_unsupported"}
        if client is not None and callable(getattr(client, "room_join", None)):
            setter = getattr(client, "set_room_hook", None)
            if callable(setter):
                setter(ROOM_HOOK_KEY, self.on_room_event)
            try:
                answer = await asyncio.wait_for(client.room_join(room_id), SEND_SECONDS)
            except Exception:  # noqa: BLE001 - a lost answer is a failed join: today's path
                answer = {"ok": False, "error": "room_timeout"}
        if terminal.room_id != room_id or terminal.terminal_id not in self.terminals:
            return     # replaced or ended meanwhile
        if answer.get("ok") is not True:
            code = str(answer.get("error") or "room_refused")[:64]
            _log("durable", f"terminal_{code}" if code.startswith("room_") else "terminal_room_refused",
                 terminal=_short(terminal.terminal_id), step="join")
            terminal.room_client = None
            return
        terminal.room_joined, terminal.room_out = True, 0
        terminal.room_senders.clear()
        terminal.room_snapshots.clear()
        terminal.room_refusal = ""
        _log("room", "terminal_room_joined", terminal=_short(terminal.terminal_id))
        if terminal.chunks is not None:
            terminal.chunks.resync()    # a whole screen goes over the room first

    def _room_leave(self, terminal: Terminal) -> None:
        if terminal.room_id and self._rooms.get(terminal.room_id) == terminal.terminal_id:
            self._rooms.pop(terminal.room_id, None)
        terminal.room_id, terminal.room_generation, terminal.room_joined = "", 0, False
        terminal.room_client = None
        terminal.room_senders.clear()
        terminal.room_snapshots.clear()

    async def _room_send_piece(self, terminal: Terminal, payload: Mapping[str, Any]) -> bool:
        """One piece of the screen over the room; False when the room didn't carry it (the piece is then dropped, and a
        refusal that ends the room leaves it until the board offers one again)."""

        client, room_id = terminal.room_client, terminal.room_id
        targeted = payload.get("targeted") is True
        body = {"t": "piece", "terminal_id": terminal.terminal_id, "stream": terminal.stream_id,
                **{key: value for key, value in payload.items() if key != "targeted"}}
        if payload.get("state") == "screen" and terminal.room_snapshots:
            # A whole screen some browsers asked for: one copy to each, at its own n (its snapshot boundary). A
            # targeted screen goes to them alone at the shared seq (the others draw on, no gap); a whole screen for
            # everyone also goes to the room below. One send per asking browser, never per piece.
            asked, terminal.room_snapshots = dict(terminal.room_snapshots), {}
            carried = False
            for member, generation in asked.items():
                terminal.room_out += 1
                answer = await self._room_call(client.room_send(room_id, body, n=terminal.room_out,
                                                                snapshot_member=member,
                                                                snapshot_generation=generation))
                carried = carried or answer.get("ok") is True
                if answer.get("ok") is not True:
                    _log("durable", "terminal_room_snapshot_refused", terminal=_short(terminal.terminal_id),
                         reason=str(answer.get("error") or "room_refused")[:64])
            if carried:
                terminal.room_refusal = ""
            if targeted:
                return carried
        elif targeted:
            return True     # nobody waits for it any more (the asking browser left or a whole screen served it)
        terminal.room_out += 1
        answer = await self._room_call(client.room_send(room_id, body, n=terminal.room_out))
        if answer.get("ok") is True:
            terminal.room_refusal = ""
            return True
        code = str(answer.get("error") or "room_refused")[:64]
        if code != terminal.room_refusal:
            terminal.room_refusal = code
            _log("durable", f"terminal_{code}" if code.startswith("room_") else "terminal_room_refused",
                 terminal=_short(terminal.terminal_id), step="piece")
        if (code in ROOM_GONE or code.startswith("room_card_")) and terminal.room_id == room_id:
            self._room_leave(terminal)
        return False

    @staticmethod
    async def _room_call(call: Any) -> dict[str, Any]:
        try:
            return await asyncio.wait_for(call, SEND_SECONDS)
        except Exception:  # noqa: BLE001 - unknown outcome
            return {"ok": False, "error": "room_timeout"}

    def on_room_event(self, kind: str, data: Mapping[str, Any]) -> None:
        """The Card socket's room hook: a key or a resync from the page, or the room's end. Nothing typed is logged."""

        room_id = str(data.get("room_id") or "")
        terminal = self.terminals.get(self._rooms.get(room_id, ""))
        if terminal is None or terminal.room_id != room_id:
            return
        if kind == "closed":
            _log("durable", "terminal_room_closed", terminal=_short(terminal.terminal_id),
                 reason=str(data.get("code") or "")[:64])
            self._room_leave(terminal)
            return
        if kind != "message" or str(data.get("from") or "page") != "page":
            return
        body = data.get("data") if isinstance(data.get("data"), Mapping) else {}
        if str(body.get("terminal_id") or "") != terminal.terminal_id:
            _log("refused", "work_agent_terminal_wrong_room", terminal=_short(terminal.terminal_id))
            return
        if data.get("owner_client_control") == "snapshot_request":
            # One of the owner's browsers joined (or joined again): a whole screen addressed to it, at the next flush.
            member, generation = data.get("member_id"), data.get("member_generation")
            if isinstance(member, str) and member and isinstance(generation, str):
                terminal.room_snapshots[member] = generation
                if terminal.chunks is not None:
                    terminal.chunks.resync_targeted()
            return
        if body.get("t") == "resync":
            if terminal.chunks is not None:
                terminal.chunks.resync()
            return
        n = body.get("n", data.get("n"))
        if body.get("t") != "input" or body.get("kind") != "keys" or isinstance(n, bool) or not isinstance(n, int) \
                or not 1 <= n <= 2**31:
            _log("refused", "work_agent_terminal_input_invalid", terminal=_short(terminal.terminal_id), step="room")
            return
        member, generation = data.get("member_id"), data.get("member_generation")
        member = member if isinstance(member, str) else ""
        # W1183, the operator 11 Dec 2026 about 13:55Z: "the big text buffeer must be solved now", and earlier that day
        # "we do not want old path": a paste's parts come over the room too, and are pasted the durable lane's way
        # (joined, then one bracketed paste), in the room's order between the keys around them.
        fields = {"action": "paste", "paste_id": body.get("paste_id"), "part": body.get("part"),
                  "parts": body.get("parts"), "text": body.get("text")} if body.get("paste") is True \
            else {"action": "keys", "text": body.get("text"), "key": body.get("key")}
        try:
            item: TerminalInput | None = replace(input_from({
                **fields, "terminal_id": terminal.terminal_id, "seq": 1}), lane="room", room_n=n, room_member=member)
        except DomainError as exc:
            _log("refused", exc.code, terminal=_short(terminal.terminal_id), step="room")
            self._room_refuse(terminal, member, n, exc.code)
            item = None      # its number is still used up, so later keys aren't held behind it
        sender = f"{member}:{generation}" if member else ""
        if self._room_take(terminal, sender, n, item) and body.get("paste") is not True:
            _key_to_screen(terminal, body)   # once per key: a resend carries the same time

    def _room_refuse(self, terminal: Terminal, member: str, n: int, code: str) -> None:
        """A room input the relay refused is answered over the room (``{t: "refused", n, code}``), so the page says so:
        the room send itself succeeded, and without this the person was never told (W1183, a pasted table that
        vanished, 11 Dec 2026). Like a nack it names its member, and only that browser shows it."""

        client, room_id = terminal.room_client, terminal.room_id
        if client is None or not terminal.room_joined or not n:
            return
        terminal.room_out += 1   # every Card send carries its n (the platform refuses one without)
        answer = {"t": "refused", "terminal_id": terminal.terminal_id, "n": n, "code": code}
        if member:
            answer["member_id"] = member
        self._spawn(client.room_send(room_id, answer, n=terminal.room_out))

    def _room_take(self, terminal: Terminal, sender_key: str, n: int, item: TerminalInput | None) -> bool:
        """Take the room input ``n`` in its sender's order; False when it is a repeat, already taken or waiting."""

        sender = terminal.room_senders.get(sender_key)
        if sender is None:
            member = sender_key.split(":", 1)[0]
            # a member's new generation (its browser's new leader tab, a reload) numbers from 1 again: the old one ends
            for key in [k for k in terminal.room_senders if member and k.split(":", 1)[0] == member]:
                terminal.room_senders.pop(key, None)
            sender = terminal.room_senders[sender_key] = RoomSender(member=member)
        if n < sender.next or n in sender.waiting:
            return False    # a repeat (the page's one resend after a nack that crossed the key)
        sender.waiting[n] = (self.clock(), item)
        self._room_release(terminal, sender)
        if sender.waiting:
            self._room_later(terminal, sender_key)
        return True

    @staticmethod
    def _room_release(terminal: Terminal, sender: RoomSender) -> None:
        # every sender's keys go to the terminal's one queue, so the agent types one order
        while sender.next in sender.waiting:
            _, ready = sender.waiting.pop(sender.next)
            sender.nacked.discard(sender.next)
            sender.next += 1
            if ready is not None:
                terminal.queue.put_nowait(ready)

    def _room_later(self, terminal: Terminal, sender_key: str) -> None:
        try:
            asyncio.get_running_loop().call_later(GAP_SECONDS, self._room_gap, terminal.terminal_id, sender_key)
        except RuntimeError:
            pass   # no loop (a test calling directly): _room_gap is called by hand

    def _room_gap(self, terminal_id: str, sender_key: str = "") -> None:
        """A key missing for GAP_SECONDS is asked for once (nack: the page resends it, or says it was lost); missing
        for twice that, it is skipped and what came after it is typed. The nack names its member: it reaches every
        browser of the room, and only that one resends."""

        terminal = self.terminals.get(terminal_id)
        sender = terminal.room_senders.get(sender_key) if terminal is not None else None
        if terminal is None or sender is None or not sender.waiting:
            return
        missing = sender.next
        age = self.clock() - min(at for at, _ in sender.waiting.values())
        if age < GAP_SECONDS:
            self._room_later(terminal, sender_key)
            return
        if missing not in sender.nacked:
            sender.nacked.add(missing)
            client, room_id = terminal.room_client, terminal.room_id
            if client is not None and terminal.room_joined:
                terminal.room_out += 1   # every Card send carries its n (the platform refuses one without)
                nack = {"t": "nack", "terminal_id": terminal_id, "n": missing}
                if sender.member:
                    nack["member_id"] = sender.member
                self._spawn(client.room_send(room_id, nack, n=terminal.room_out))
            self._room_later(terminal, sender_key)
            return
        if age < 2 * GAP_SECONDS:
            self._room_later(terminal, sender_key)
            return
        _log("refused", "work_agent_terminal_keys_out_of_order", terminal=_short(terminal_id), step="room",
             missing=min(sender.waiting) - missing)
        sender.next = min(sender.waiting)
        self._room_release(terminal, sender)
        if sender.waiting:
            self._room_later(terminal, sender_key)

    def _spawn(self, work: Awaitable[Any]) -> None:
        task = asyncio.ensure_future(work)
        self._tasks.add(task)
        task.add_done_callback(self._tasks.discard)

    # --- ending -----------------------------------------------------------------------------------------------------
    async def _end(self, terminal: Terminal, reason: str, *, code: str = "", publish: bool = True) -> None:
        if self.terminals.pop(terminal.terminal_id, None) is None:
            return
        self._room_leave(terminal)
        if terminal.chunks is not None:
            _log("stream", "", terminal=_short(terminal.terminal_id), messages=terminal.chunks.sent_messages,
                 dropped=terminal.chunks.dropped)
            self._leave_stream(terminal)
        removed = await asyncio.to_thread(_remove_all, terminal.saved)
        if terminal.resized:
            try:
                restored = await asyncio.to_thread(self.tmux.unsize, terminal.session_id)
            except Exception:  # noqa: BLE001 - a session already gone, or tmux timing out, must not keep it open
                restored = False
            if not restored:
                _log("failed", "work_agent_terminal_unsize_failed", terminal=_short(terminal.terminal_id))
        if publish and code:
            await self._send(terminal.worker_name, terminal.project_ref,
                             {"terminal_id": terminal.terminal_id, "state": "ended", "code": code})
        _log("closed", code, terminal=_short(terminal.terminal_id), reason=reason, files_removed=removed)
        current = asyncio.current_task()
        if terminal.task is not None and terminal.task is not current and not terminal.task.done():
            terminal.task.cancel()

    def sweep(self) -> int:
        """At relay start: remove the pasted files a crash left in the recorded agents' folders."""

        from .terminal_stream import sweep as sweep_streams

        try:
            sweep_streams(getattr(self.host, "field_root", "") or Path.home() / ".kdcube", self.tmux)   # stale FIFOs, pipes
        except OSError:
            pass
        folders = {str(row.get("folder") or "") for row in self.runner.record.read().values()}
        removed = 0
        for folder in folders:
            if not folder or not self.runner._inside_root(folder):
                continue
            base = Path(folder) / PASTE_FOLDER
            try:
                info = os.lstat(base)
            except OSError:
                continue
            if stat.S_ISLNK(info.st_mode) or not stat.S_ISDIR(info.st_mode):
                continue
            for entry in os.scandir(base):
                if _SAVED.match(entry.name) and entry.is_file(follow_symlinks=False):
                    removed += _unlink(Path(entry.path))
        if removed:
            _log("swept", "", files_removed=removed)
        return removed

    async def farewell(self, timeout: float = FAREWELL_SECONDS) -> int:
        """W1258: the relay is stopping: each open terminal's page is told its machine is reconnecting (state
        ``unavailable``), within ``timeout`` in all, so it keeps its screen instead of going dark. Returns how many
        were told; one that can't be told only waits for its renewal to say the same."""

        terminals = list(self.terminals.values())
        if not terminals:
            return 0

        async def tell(terminal: Terminal) -> bool:
            return not await self._send(terminal.worker_name, terminal.project_ref,
                                        {"terminal_id": terminal.terminal_id, "state": "unavailable",
                                         "code": RECONNECTING_CODE})

        try:
            told = await asyncio.wait_for(asyncio.gather(*(tell(t) for t in terminals), return_exceptions=True),
                                          timeout=timeout)
        except asyncio.TimeoutError:
            told = []
        count = sum(1 for result in told if result is True)
        _log("farewell", "", terminals=len(terminals), told=count)
        return count

    async def aclose(self) -> None:
        for terminal in list(self.terminals.values()):
            await self._end(terminal, "relay_stopped", publish=False)
        for task in list(self._tasks):
            task.cancel()


def _unlink(path: Path) -> int:
    try:
        os.unlink(path)
        return 1
    except OSError:
        return 0


def _remove_all(paths: Sequence[str]) -> int:
    return sum(_unlink(Path(path)) for path in paths)


__all__ = ["ACTIONS", "FILE_MAX", "FRAME_MAX", "HOOK_PREFIX", "INPUT_KIND", "KEYS", "SCREEN_ACTION", "Terminal",
           "TerminalHost", "TerminalInput", "TerminalTmux", "input_from", "is_input_event", "pasted_text",
           "saved_name", "typed_text"]
