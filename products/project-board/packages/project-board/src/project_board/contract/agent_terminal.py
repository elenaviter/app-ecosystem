"""W1183: a board-started agent's terminal in the board, the limits the board and the relay share.

The person who owns the machine and is the agent's grantor opens the terminal from the board. The board pushes
what they type, paste or drop to the opened agent's own live channel (``TERMINAL_PUSH_KIND``), numbered per terminal
(``seq``), and that agent Card returns the screen with ``machine.agent.terminal.screen``, which the board publishes to
the opener's page session only. The screen, the keys, the pasted text and the files are never stored on the platform
and never logged: codes, sizes and counts only.

The board never sends a tmux session, name or program: the push names the agent (``worker_name``), and the relay
finds its own W1177 record and checks that it still holds. A value the page sends is never a tmux command, an option,
a key name outside ``TERMINAL_KEYS``, or a path.
"""

from __future__ import annotations

# The live push that carries a terminal's input to the opened agent's relay channel.
TERMINAL_PUSH_KIND = "project.agent.terminal.input.v1"
# What one push carries in its ``terminal`` payload, by ``action``.
TERMINAL_PUSH_ACTIONS = ("open", "keys", "paste", "file", "close")
# Why a terminal closed, as the close push says.
TERMINAL_CLOSE_REASONS = ("closed", "lapsed", "removed")

# The terminal id lives this long without a renewal; the page renews it by calling open with the id.
TERMINAL_TTL_SECONDS = 45
TERMINAL_RENEW_SECONDS = 20

# Named keys, the only ones a page may send (tmux key names); text goes in literally (send-keys -l).
TERMINAL_KEYS = ("Enter", "Escape", "Tab", "BTab", "BSpace", "Up", "Down", "Left", "Right", "C-c")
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
TERMINAL_SCREEN_STATES = ("frame", "paused", "ended", "refused")
# The event the board publishes to the opener's page session, with data {terminal_id, state, text?, cols?, rows?,
# code?}; text carries the SGR colour sequences capture-pane -e gives (or none, when sent plain).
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
)

__all__ = [
    "TERMINAL_CLOSE_REASONS", "TERMINAL_FILE_MAX_BYTES", "TERMINAL_FILES_MAX_BYTES_PER_OPEN", "TERMINAL_FILES_PER_OPEN",
    "TERMINAL_KEYS",
    "TERMINAL_KEYS_MAX_BYTES", "TERMINAL_PART_MAX_BYTES", "TERMINAL_PASTE_MAX_BYTES", "TERMINAL_PUSH_ACTIONS",
    "TERMINAL_PUSH_KIND", "TERMINAL_REFUSALS", "TERMINAL_RENEW_SECONDS", "TERMINAL_SCREEN_EVENT", "TERMINAL_SCREEN_MAX_BYTES",
    "TERMINAL_SCREEN_STATES", "TERMINAL_TTL_SECONDS",
]
