"""W1174: the Resources pool's operations in the contract, and the grants that keep agents out of them."""

from project_board.contract import refs
from project_board.contract.worker_operation_contract import (
    PROBLEM_BOARD_OPERATIONS_BY_KIND, READ_OPERATIONS, required_grants_for_operation,
)

MACHINE_CARD = ("machine.register", "machine.attachments.list", "machine.attach.request")
PERSON_WRITES = ("machine.join.create", "machine.attach.confirm", "machine.remove",
                 "project.resource.attach", "project.resource.detach")


def test_a_machine_is_its_own_object_kind():
    assert refs.KINDS["machine"] == "work.machine"
    assert set(PROBLEM_BOARD_OPERATIONS_BY_KIND["work.machine"]) == {*MACHINE_CARD, "machine.join.create",
                                                                     "machine.attach.confirm", "machine.list",
                                                                     "machine.remove", "machine.join.get",
                                                                     "machine.adopt.request", "machine.approval.report"}
    assert {"project.resource.attach", "project.resource.detach", "project.resources.list"} <= set(
        PROBLEM_BOARD_OPERATIONS_BY_KIND["work.project"])


def test_the_machine_cards_operations_need_relay_like_the_residents():
    # A profile scope is not a grant in this catalog (the resident's serving operations need only work:relay); the
    # board keeps agent Cards out by name and by the machine profile's operation list (work_machine_card_required).
    for operation in MACHINE_CARD:
        assert required_grants_for_operation(operation) == {"work:relay"}, operation
    assert required_grants_for_operation("project.core.serving.register") == {"work:relay"}


def test_a_persons_machine_and_resource_writes_are_coordinate_not_the_read_grant_agents_hold():
    for operation in PERSON_WRITES:
        assert required_grants_for_operation(operation) == {"work:coordinate"}, operation
        assert operation not in READ_OPERATIONS
    assert required_grants_for_operation("machine.list") == {"work:observe"}
    assert {"machine.list", "machine.attachments.list", "machine.join.get", "project.resources.list"} <= READ_OPERATIONS
    assert required_grants_for_operation("project.resources.list") == {"work:observe"}


# W1178: "Found on your machines" and a machine waiting for its person's approval.

def test_confirm_is_a_persons_write_and_the_waiting_report_an_agent_cards_report():
    from project_board.contract.operation_shapes import PROBLEM_BOARD_OPERATION_SHAPES as OPERATION_SHAPES
    from project_board.contract.worker_operation_contract import PERSON_ONLY_OPERATIONS, MACHINE_ONLY_OPERATIONS

    assert {"machine.adopt.request", "machine.approval.report"} <= set(PROBLEM_BOARD_OPERATIONS_BY_KIND["work.machine"])
    # Confirm is the person's own board session only, like the other person writes; never a read agents hold.
    assert required_grants_for_operation("machine.adopt.request") == {"work:coordinate"}
    assert "machine.adopt.request" in PERSON_ONLY_OPERATIONS and "machine.adopt.request" not in READ_OPERATIONS
    # The waiting report comes from an agent's own Card, granted as its siblings are; no new scope.
    for sibling in ("machine.approval.report", "project.worker.card_link.report", "project.machine.settings.report"):
        assert required_grants_for_operation(sibling) == {"work:coordinate"}, sibling
    assert "machine.approval.report" not in PERSON_ONLY_OPERATIONS | MACHINE_ONLY_OPERATIONS
    assert "machine.approval.report" not in READ_OPERATIONS
    # Public fields only: no device code anywhere in the report's shape.
    report = OPERATION_SHAPES["machine.approval.report"]["payload"]
    assert set(report) == {"host_id", "machine_label", "user_code", "verification_uri", "verification_uri_complete",
                           "expires_at"}
    assert not any("device_code" in field for field in report)


def test_machine_register_names_the_machine_card_link_it_closes():
    from project_board.contract.operation_shapes import PROBLEM_BOARD_OPERATION_SHAPES as OPERATION_SHAPES

    assert {"host_id", "host_label", "join_id", "card_link_id"} == set(OPERATION_SHAPES["machine.register"]["payload"])
    assert set(OPERATION_SHAPES["machine.adopt.request"]["payload"]) == {"host_id", "project_ref"}
