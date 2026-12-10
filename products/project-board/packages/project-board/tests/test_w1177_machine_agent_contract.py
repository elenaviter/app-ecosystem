"""W1177: Run, Resume and Stop in the contract, and the grants that keep agents out of them."""

from project_board.contract.operation_shapes import PROBLEM_BOARD_OPERATION_SHAPES as OPERATION_SHAPES
from project_board.contract.worker_operation_contract import (
    MACHINE_ONLY_OPERATIONS, PERSON_ONLY_OPERATIONS, PROBLEM_BOARD_OPERATIONS_BY_KIND, READ_OPERATIONS,
    required_grants_for_operation,
)


def test_the_person_asks_and_the_machine_reports():
    assert {"machine.agent.request", "machine.agent.report"} <= set(PROBLEM_BOARD_OPERATIONS_BY_KIND["work.machine"])
    assert required_grants_for_operation("machine.agent.request") == {"work:coordinate"}
    assert required_grants_for_operation("machine.agent.report") == {"work:relay"}
    assert "machine.agent.request" in PERSON_ONLY_OPERATIONS
    assert "machine.agent.report" in MACHINE_ONLY_OPERATIONS
    assert not {"machine.agent.request", "machine.agent.report"} & READ_OPERATIONS


def test_a_request_carries_only_an_action_and_refs():
    payload = OPERATION_SHAPES["machine.agent.request"]["payload"]
    # W1177 sign-in: one boolean, never a command (claude-e-main's GO, 7 Dec 02:01Z).
    # A Run still signing in is cancelled by its own request id, again never a command.
    assert set(payload) == {"host_id", "project_ref", "action", "worker_name", "kind", "account", "sign_in",
                            "run_request_id"}
    assert set(OPERATION_SHAPES["machine.agent.report"]["payload"]) == {"request_id", "state", "code", "worker_name"}
