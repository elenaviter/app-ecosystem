"""W1183: a board-started agent's terminal in the contract: who may call each operation, and the limits the board and
the relay share (claude-e-main's design GO, 6 Dec 21:08Z, and its file and paste points)."""

from project_board.contract import agent_terminal as terminal
from project_board.contract.operation_shapes import PROBLEM_BOARD_OPERATION_SHAPES as SHAPES
from project_board.contract.worker_operation_contract import (
    MACHINE_ONLY_OPERATIONS, PERSON_ONLY_OPERATIONS, PROBLEM_BOARD_OPERATIONS_BY_KIND, READ_OPERATIONS,
    required_grants_for_operation,
)

PERSON = ("machine.agent.terminal.open", "machine.agent.terminal.close", "machine.agent.terminal.keys",
          "machine.agent.terminal.file")
SCREEN = "machine.agent.terminal.screen"
LIVE_PUSH_CAP = 16_384          # the board's live push (core_view.CORE_VIEW_MAX_INPUT_BYTES)
PAGE_EVENT_CAP = 1_048_576      # what the board already publishes to a page session (CORE_VIEW_MAX_ANSWER_BYTES)


def test_the_person_writes_are_the_owners_own_board_session_only():
    for operation in PERSON:
        assert required_grants_for_operation(operation) == {"work:coordinate"}, operation
        assert operation in PERSON_ONLY_OPERATIONS and operation not in READ_OPERATIONS, operation
        assert operation in PROBLEM_BOARD_OPERATIONS_BY_KIND["work.machine"], operation
        assert SHAPES[operation]["object_ref"] == "work:machine:self", operation


def test_the_screen_comes_from_the_opened_agents_card_on_its_project():
    # An agent Card calls project-scoped operations; the board accepts only the Card it chose at open (wrong_sender).
    assert required_grants_for_operation(SCREEN) == {"work:relay"}
    assert SCREEN in PROBLEM_BOARD_OPERATIONS_BY_KIND["work.project"]
    assert SHAPES[SCREEN]["object_ref"] == "work:project:<project_id>"
    assert SCREEN not in PERSON_ONLY_OPERATIONS | MACHINE_ONLY_OPERATIONS | READ_OPERATIONS


def test_no_shape_carries_a_tmux_target_a_path_or_a_command():
    # The board names the agent; the relay finds its own W1177 record and trusts no tmux value from the board.
    forbidden = {"session", "session_id", "session_name", "program", "target", "pane", "command", "argv", "path",
                 "cwd", "device_code"}
    for operation in (*PERSON, SCREEN):
        assert not forbidden & set(SHAPES[operation]["payload"]), operation
    # W1183 stream: "mode" is one fixed word ("stream"), never a value the relay runs or a tmux target
    assert set(SHAPES["machine.agent.terminal.open"]["payload"]) == {"host_id", "project_ref", "worker_name",
                                                                    "terminal_id", "mode"}


def test_keys_come_from_the_fixed_list_and_the_caps_hold():
    assert terminal.TERMINAL_KEYS[:10] == ("Enter", "Escape", "Tab", "BTab", "BSpace", "Up", "Down", "Left", "Right",
                                           "C-c")
    # the operator, 7 Dec 2026 (W1183): "it should be like in terminal"; never a key that suspends, freezes or quits
    assert {"C-d", "C-r", "PPage", "NPage", "Home", "End", "DC", "M-Enter"} <= set(terminal.TERMINAL_KEYS)
    assert not {"C-z", "C-s", "C-q", "C-\\"} & set(terminal.TERMINAL_KEYS)
    assert len(set(terminal.TERMINAL_KEYS)) == len(terminal.TERMINAL_KEYS)
    assert {"cols", "rows"} <= set(SHAPES["machine.agent.terminal.keys"]["payload"])
    assert {"cursor_x", "cursor_y"} <= set(SHAPES["machine.agent.terminal.screen"]["payload"])
    assert 0 < terminal.TERMINAL_COLS_MIN < terminal.TERMINAL_COLS_MAX
    assert 0 < terminal.TERMINAL_ROWS_MIN < terminal.TERMINAL_ROWS_MAX
    assert "|".join(terminal.TERMINAL_KEYS) in SHAPES["machine.agent.terminal.keys"]["payload"]["key"].replace(" ", "")
    assert terminal.TERMINAL_KEYS_MAX_BYTES == 4096 < terminal.TERMINAL_PASTE_MAX_BYTES == 65536
    # one part and its envelope stay under the live push's cap; a screen stays far under the page event's
    # a part is counted as it travels (a file's base64 text), so 12 KB of it is about 9 KB of the file
    assert terminal.TERMINAL_PART_MAX_BYTES + 1024 < LIVE_PUSH_CAP
    assert terminal.TERMINAL_KEYS_MAX_BYTES + 1024 < LIVE_PUSH_CAP
    assert terminal.TERMINAL_SCREEN_MAX_BYTES < PAGE_EVENT_CAP
    assert terminal.TERMINAL_RENEW_SECONDS < terminal.TERMINAL_TTL_SECONDS
    # the coordinator's caps (6 Dec 21:18Z): 10 MB per file, 20 files and 30 MB per open terminal
    assert terminal.TERMINAL_FILE_MAX_BYTES == 10 * 1024 * 1024
    assert terminal.TERMINAL_FILES_PER_OPEN == 20
    assert terminal.TERMINAL_FILE_MAX_BYTES < terminal.TERMINAL_FILES_MAX_BYTES_PER_OPEN == 30 * 1024 * 1024


def test_the_push_and_the_refusals_are_one_shared_list():
    assert terminal.TERMINAL_PUSH_KIND == "project.agent.terminal.input.v1"
    assert terminal.TERMINAL_PUSH_ACTIONS == ("open", "keys", "paste", "file", "close", "resize", "history")
    assert terminal.TERMINAL_SCREEN_STATES == ("frame", "paused", "ended", "refused", "history")
    assert (terminal.TERMINAL_HISTORY_LINES, terminal.TERMINAL_HISTORY_CHUNK_LINES) == (10_000, 500)
    assert terminal.TERMINAL_SCREEN_EVENT == "machine.agent.terminal.screen"
    assert len(set(terminal.TERMINAL_REFUSALS)) == len(terminal.TERMINAL_REFUSALS)
    assert all(code.startswith("work_agent_terminal_") for code in terminal.TERMINAL_REFUSALS)
    for code in ("work_agent_terminal_wrong_sender", "work_agent_terminal_paused", "work_agent_terminal_file_too_large",
                 "work_agent_terminal_agent_not_running",
                 "work_agent_terminal_screen_too_large", "work_agent_terminal_keys_out_of_order"):
        assert code in terminal.TERMINAL_REFUSALS
