"""An item tagged need-journal=true names its journal entry on entering Review.

The board's catalog carries ``review.journal`` on the four operations that can
move an item into Review. pb checks a call against its own copy of the catalog
before sending it, and refuses a field that copy does not name, so the copy
must carry the field too or no agent can enter Review with one.
"""

from __future__ import annotations

import pytest

from project_board.client.coordinate_contract import require_coordinate_shape
from project_board.contract.operation_shapes import PROBLEM_BOARD_OPERATION_SHAPES

PROJECT = "work:project:quickstart-one"
WORK_REF = "work:plan:node:20260929T000000Z:w1:one"
JOURNAL = "journals/review/2026/12/2026.12.11.193000-w1-first-entry.md"
REVIEW = {"look_at": "Run the suite.", "could_not_verify": "None", "journal": JOURNAL}

CALLS = {
    "plan.item.update": {"work_ref": WORK_REF, "expected_revision": 2,
                         "changes": {"review": {"journal": JOURNAL}}, "idempotency_key": "k"},
    "work.status.set": {"work_ref": WORK_REF, "status": "review", "review": REVIEW,
                        "expected_revision": 2, "idempotency_key": "k"},
    "work.item.save": {"work_ref": WORK_REF, "status": "review", "review": REVIEW,
                       "expected_revision": 2, "idempotency_key": "k"},
}


@pytest.mark.parametrize("operation", sorted(CALLS))
def test_a_call_naming_the_journal_entry_is_sent(operation):
    require_coordinate_shape(operation, PROJECT, CALLS[operation])


def test_every_review_shape_names_the_journal():
    review_shapes = {
        "plan.item.update": PROBLEM_BOARD_OPERATION_SHAPES["plan.item.update"]["payload"]["changes"]["review"],
        "work.status.set": PROBLEM_BOARD_OPERATION_SHAPES["work.status.set"]["payload"]["review"],
        "work.item.save": PROBLEM_BOARD_OPERATION_SHAPES["work.item.save"]["payload"]["review"],
        "assignment.report": PROBLEM_BOARD_OPERATION_SHAPES["assignment.report"]["payload"]["review"],
    }
    for operation, review in review_shapes.items():
        assert "need-journal=true" in review["journal"], operation
