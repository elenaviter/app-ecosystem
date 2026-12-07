"""W1174: the Resources pool's operations in the contract, and the grants that keep agents out of them."""

from project_board.contract import refs
from project_board.contract.worker_operation_contract import (
    PROBLEM_BOARD_OPERATIONS_BY_KIND, READ_OPERATIONS, required_grants_for_operation,
)

MACHINE_CARD = ("machine.register", "machine.attachments.list", "machine.attach.request")
PERSON_WRITES = ("machine.join.create", "machine.attach.confirm", "machine.remove", "machine.person.approve",
                 "project.resource.attach", "project.resource.detach")


def test_a_machine_is_its_own_object_kind():
    assert refs.KINDS["machine"] == "work.machine"
    assert set(PROBLEM_BOARD_OPERATIONS_BY_KIND["work.machine"]) == {*MACHINE_CARD, "machine.join.create",
                                                                     "machine.attach.confirm", "machine.list",
                                                                     "machine.remove", "machine.join.get",
                                                                     # W1177: Run, Resume and Stop
                                                                     "machine.agent.request", "machine.agent.report",
                                                                     # W1183: the agent's terminal (the person's four)
                                                                     "machine.agent.terminal.open",
                                                                     "machine.agent.terminal.close",
                                                                     "machine.agent.terminal.keys",
                                                                     "machine.agent.terminal.file",
                                                                     # W1177: the owner lets another person use it
                                                                     "machine.person.approve"}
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
