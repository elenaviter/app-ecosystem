"""W1183: a board-started agent's terminal in the board, the limits the board and the relay share.

The person who owns the machine and is the agent's grantor opens the terminal from the board. The board pushes
what they type, paste or drop to the opened agent's own live channel (``TERMINAL_PUSH_KIND``), numbered per terminal
(``seq``), and that agent Card returns the screen with ``machine.agent.terminal.screen``, which the board publishes to
the opener's page session only. The screen, the keys, the pasted text and the files are never stored on the platform
and never logged: codes, sizes and counts only.

The board never sends a tmux session, name or program: the push names the agent (``worker_name``), and the relay
finds its own W1177 record and checks that it still holds. A value the page sends is never a tmux command, an option,
a key name outside ``TERMINAL_KEYS``, or a path.

W1177 sign-in: before the agent exists, the person signs its account in on their own machine through the same
terminal. The board pushes it to the machine's own Card, and only while that Run signs in; its open names the Run's
request (``request_id``) with the Run's name. The relay keeps the machine Card's live connection open only while it
holds a sign-in Run whose login is still open, applies input only to a terminal opened for that request, sends the
screen with the machine Card, takes no files, and ends the terminal when the login is done or its time is up.
"""

from __future__ import annotations

# The live push that carries a terminal's input to the opened agent's relay channel.
TERMINAL_PUSH_KIND = "project.agent.terminal.input.v1"
# What one push carries in its ``terminal`` payload, by ``action``.
TERMINAL_PUSH_ACTIONS = ("open", "keys", "paste", "file", "close", "resize", "history")
# Why a terminal closed, as the close push says.
TERMINAL_CLOSE_REASONS = ("closed", "lapsed", "removed")

# The terminal id lives this long without a renewal; the page renews it by calling open with the id.
TERMINAL_TTL_SECONDS = 45
TERMINAL_RENEW_SECONDS = 20

# Named keys, the only ones a page may send (tmux key names); text goes in literally (send-keys -l). The operator, 7 Dec
# 2026 (relayed on W1183): the terminal "should be like in terminal": Ctrl-D, Ctrl-R, the editing Ctrl letters, PgUp
# and PgDn, Home, End, Delete, and Alt-Enter (a new line in Claude Code's prompt). Ctrl-Z, Ctrl-S, Ctrl-Q and Ctrl-\
# are not on the list: they would suspend, freeze or quit the agent's program, out of the page's sight.
TERMINAL_KEYS = ("Enter", "Escape", "Tab", "BTab", "BSpace", "Up", "Down", "Left", "Right", "C-c",
                 "C-a", "C-b", "C-d", "C-e", "C-f", "C-g", "C-k", "C-l", "C-n", "C-o", "C-p", "C-r", "C-t", "C-u",
                 "C-w", "C-y", "PPage", "NPage", "Home", "End", "DC", "M-Enter")
TERMINAL_KEYS_MAX_BYTES = 4 * 1024

# A multi-line paste, in parts under the live push's cap, pasted once all parts arrived (tmux's bracketed paste).
TERMINAL_PASTE_MAX_BYTES = 64 * 1024
# A file pasted or dropped, in base64 parts under the live push's cap; any type (the operator, 6 Dec about 21:15Z).
# The caps are the coordinator's (6 Dec 21:18Z): 10 MB per file, 20 files and 30 MB in all per open terminal.
TERMINAL_FILE_MAX_BYTES = 10 * 1024 * 1024
TERMINAL_FILES_PER_OPEN = 20
TERMINAL_FILES_MAX_BYTES_PER_OPEN = 30 * 1024 * 1024
# One part's payload as it travels: paste text, or a file's base64 text (about 9 KB of the file), so that a push
# stays under the live push's 16 KB cap with its envelope.
TERMINAL_PART_MAX_BYTES = 12 * 1024

# The screen as the agent Card sends it: at most this much text; over it with colours, the relay sends it plain, and
# still over, state refused with work_agent_terminal_screen_too_large (the page event itself carries far more).
TERMINAL_SCREEN_MAX_BYTES = 64 * 1024
TERMINAL_SCREEN_STATES = ("frame", "paused", "ended", "refused", "history")
# Scrolling back (the operator, 8 Dec 2026: "scroll up does not work"). The agent's window keeps its history in tmux on
# its own machine, nowhere else, as many lines as its tmux keeps (2,000 unless the person set history-limit). The page
# asks no further back than TERMINAL_HISTORY_LINES, at most TERMINAL_HISTORY_CHUNK_LINES lines at a time, ``before``
# lines above the top of the visible screen; the relay answers with state ``history`` {text, before, count,
# history_size}, under TERMINAL_SCREEN_MAX_BYTES (plain when the colours don't fit, fewer lines when even that
# doesn't). Scrolling sends nothing to the agent; the board relays the answer to the opener's page and keeps nothing.
TERMINAL_HISTORY_LINES = 10_000
TERMINAL_HISTORY_CHUNK_LINES = 500
# The page fits the agent's window to its own: a resize names columns and rows within these bounds.
TERMINAL_COLS_MIN, TERMINAL_COLS_MAX = 20, 400
TERMINAL_ROWS_MIN, TERMINAL_ROWS_MAX = 5, 200
# The event the board publishes to the opener's page session, with data {terminal_id, state, text?, cols?, rows?,
# cursor_x?, cursor_y?, code?, modes?}; text carries the SGR colour sequences capture-pane -e gives (or none, when sent
# plain), and the cursor is the pane's, counted from 0. A whole screen (a frame, or a stream's state ``screen``) also
# carries ``modes``, the terminal modes the pane's program asked for: {mouse: any | button | standard | none,
# mouse_sgr, mouse_utf8, cursor, alternate} (booleans but mouse); a view sets them before drawing, as a terminal attached
# to the pane has them. Absent when tmux can't say (an older relay sends none): the view keeps the modes it has.
TERMINAL_SCREEN_EVENT = "machine.agent.terminal.screen"

# Every refusal, by code. Each is a sentence on the board and a line in the log, never with the text or the screen.
TERMINAL_REFUSALS = (
    "work_agent_terminal_not_owner",
    "work_agent_terminal_not_found",
    "work_agent_terminal_agent_unknown",
    "work_agent_terminal_agent_not_running",
    "work_agent_terminal_wrong_sender",
    "work_agent_terminal_paused",
    "work_agent_terminal_key_unknown",
    "work_agent_terminal_keys_too_large",
    "work_agent_terminal_keys_out_of_order",
    "work_agent_terminal_paste_too_large",
    "work_agent_terminal_paste_incomplete",
    "work_agent_terminal_file_too_large",
    "work_agent_terminal_file_limit",
    "work_agent_terminal_file_incomplete",
    "work_agent_terminal_screen_too_large",
    "work_agent_terminal_push_failed",
    "work_agent_terminal_size_invalid",
)

__all__ = [
    "TERMINAL_CLOSE_REASONS", "TERMINAL_COLS_MAX", "TERMINAL_COLS_MIN", "TERMINAL_FILE_MAX_BYTES", "TERMINAL_FILES_MAX_BYTES_PER_OPEN", "TERMINAL_FILES_PER_OPEN",
    "TERMINAL_KEYS",
    "TERMINAL_KEYS_MAX_BYTES", "TERMINAL_PART_MAX_BYTES", "TERMINAL_PASTE_MAX_BYTES", "TERMINAL_PUSH_ACTIONS",
    "TERMINAL_PUSH_KIND", "TERMINAL_REFUSALS", "TERMINAL_RENEW_SECONDS", "TERMINAL_ROWS_MAX", "TERMINAL_ROWS_MIN",
    "TERMINAL_SCREEN_EVENT", "TERMINAL_SCREEN_MAX_BYTES",
    "TERMINAL_SCREEN_STATES", "TERMINAL_TTL_SECONDS", "TERMINAL_HISTORY_CHUNK_LINES", "TERMINAL_HISTORY_LINES",
]
