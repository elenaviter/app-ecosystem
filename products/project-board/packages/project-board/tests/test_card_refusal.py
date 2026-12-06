"""A refused Card operation names the operation, its group and the fix (W262).

On 2026-09-23 `worker.estimate` was declared in the descriptor and every Card
issued before that refused it with `work_worker_operation_not_granted` and a
list of what the Card holds. The operator chose re-approval over a grant
fallback, so the refusal itself has to say which operation, which permission
group, and the fix. Since W420 (2026-09-30) the fix is the normal Card refresh
on the same Card (Fit to role), never a replacement Card.
"""

from __future__ import annotations

import argparse

from project_board.client.card_refusal import (
    CARD_REFRESH_FIX,
    actionable_card_refusal,
    with_actionable_refusal,
)
from project_board.client.cli import _channel_profile
from project_board.client.render import render_envelope

HELD = ["assignment.report", "control.pull", "worker.heartbeat", "worker.rename"]


def test_a_card_whose_list_predates_an_operation_it_holds_the_group_for_gets_the_fix():
    row = actionable_card_refusal(
        "work_worker_operation_not_granted",
        {
            "operation": "worker.estimate",
            "resource": "res:problem-board",
            "reason": "connection_hub_operation_not_granted",
            "granted_operations": HELD,
        },
        profile="dev-main-worker",
    )
    assert row["operation"] == "worker.estimate"
    assert row["permission_group"] == ["work:relay"]
    assert "worker.heartbeat" in row["held_via"]
    assert "predates this operation" in row["why"]
    assert row["fix"] == CARD_REFRESH_FIX
    assert "Fit to role" in row["fix"] and "--replace-card" not in row["fix"]


def test_the_service_named_group_wins_and_a_card_without_the_group_still_gets_the_command():
    row = actionable_card_refusal(
        "work_worker_operation_not_granted",
        {
            "operation": "worker.estimate",
            "reason": "connection_hub_operation_not_granted",
            "required_grants": ["work:coordinate"],
            "granted_operations": ["worker.heartbeat"],
        },
        profile="spark1-worker",
    )
    assert row["permission_group"] == ["work:coordinate"]
    assert row["held_via"] == []
    assert "does not include this operation" in row["why"]
    assert row["fix"] == CARD_REFRESH_FIX
    # An older service that sends no reason still gets the actionable row.
    assert actionable_card_refusal(
        "work_worker_operation_not_granted",
        {"operation": "worker.estimate"},
        profile="",
    )["fix"] == CARD_REFRESH_FIX


def test_other_errors_and_other_reasons_are_left_alone():
    assert actionable_card_refusal("work_worker_card_not_active", {"operation": "worker.estimate"}, profile="p") == {}
    assert actionable_card_refusal(
        "work_worker_operation_not_granted",
        {"operation": "worker.estimate", "reason": "connection_hub_grants_not_granted"},
        profile="p",
    ) == {}
    assert actionable_card_refusal("work_worker_operation_not_granted", {}, profile="p") == {}
    untouched = {"code": "work_assignment_version_conflict", "message": "m", "details": {"current": 2}}
    assert with_actionable_refusal(untouched, profile="p") == untouched


def test_the_cli_output_carries_the_fix_line_and_a_missing_channel_hides_nothing():
    payload = with_actionable_refusal(
        {
            "code": "work_worker_operation_not_granted",
            "message": "The live worker Card does not authorize this Problem Board operation.",
            "details": {
                "operation": "worker.estimate",
                "reason": "connection_hub_operation_not_granted",
                "granted_operations": HELD,
            },
        },
        profile="dev-main-worker",
    )
    text = render_envelope({"ok": False, "error": payload})
    assert text.startswith("ERROR work_worker_operation_not_granted\n")
    assert "  operation = worker.estimate" in text
    assert "  permission_group[0] = work:relay" in text
    assert f"  fix = {CARD_REFRESH_FIX}" in text
    # Reading the profile is best effort: a session with no channel gets an
    # empty profile, and the refusal prints with the placeholder instead of
    # not printing.
    unknown = argparse.Namespace(
        runtime_kind="claude-code",
        runtime_session_id="00000000-0000-4000-8000-000000000000",
        config=None,
    )
    assert _channel_profile(unknown) == ""
    assert isinstance(_channel_profile(argparse.Namespace()), str)


def test_machine_and_person_operations_name_who_can_do_it_never_fit_to_role():
    # W1174 (the UX lead, from a check after the platform refresh): no role ever gives an agent these operations, so
    # the client's refusal (printed before any call reaches the board) names who can, as the board's does.
    from project_board.contract.worker_operation_contract import (
        MACHINE_ONLY_HINT, MACHINE_ONLY_OPERATIONS, PERSON_ONLY_HINT, PERSON_ONLY_OPERATIONS, PROBLEM_BOARD_OPERATIONS,
    )

    assert PERSON_ONLY_OPERATIONS | MACHINE_ONLY_OPERATIONS <= PROBLEM_BOARD_OPERATIONS
    assert not PERSON_ONLY_OPERATIONS & MACHINE_ONLY_OPERATIONS
    details = {"operation": "machine.list", "reason": "connection_hub_operation_not_granted"}
    person = actionable_card_refusal("work_worker_operation_not_granted", details, profile="p")
    assert person["fix"] == PERSON_ONLY_HINT == "Only a signed-in person on the board can do this."
    machine = actionable_card_refusal("work_worker_operation_not_granted",
                                      {**details, "operation": "machine.register"}, profile="p")
    assert machine["fix"] == MACHINE_ONLY_HINT == "Only the machine's own Card can do this."
    for name in sorted(PERSON_ONLY_OPERATIONS | MACHINE_ONLY_OPERATIONS):
        fix = actionable_card_refusal("work_worker_operation_not_granted", {**details, "operation": name}, profile="p")
        assert "Fit to role" not in fix["fix"], name
    other = actionable_card_refusal("work_worker_operation_not_granted",
                                    {**details, "operation": "plan.item.update"}, profile="p")
    assert other["fix"] == CARD_REFRESH_FIX
