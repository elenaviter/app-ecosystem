"""An agent in several projects settles a control where its message lives (W1098 audit, gap 1).

The board settlement row (``control.worker_settle``) took its project from ``settle --project-ref``. Settling a
further project's control without the flag could not find the lease, and with another project's flag it would go
out under that project's Card. Now a settle without a project finds the lease in the attended projects' mailboxes,
the settlement row carries the project the message lives in (so #1042 sends it with that project's Card), and a
project named that is not where the message lives is refused with a code.
"""

from __future__ import annotations

import logging
from pathlib import Path

import pytest

from project_board.client.io import content_hash
from project_board.client.store import SharedFieldStore
from project_board.contract.errors import DomainError

WORKER = "codex-11111111-1111-4111-8111-111111111111"
PROJECTS = ("project-one", "project-two")


@pytest.fixture
def field(tmp_path: Path) -> SharedFieldStore:
    store = SharedFieldStore(tmp_path / "shared-field")
    store.initialize(field_id="test-field")
    store.register_worker(worker_name=WORKER, runtime_kind="codex", capabilities=[], authority_label="authority:w")
    store.listen_worker(WORKER)
    for project in PROJECTS:
        store.create_project(project_id=project, title=project, goal="Settle mail.", owner="operator")
    store.sync_worker_attendances(WORKER, [f"work:project:{project}" for project in PROJECTS])
    return store


def _control(field, project, ref):
    payload = {"body": "Please note."}
    field.materialize_control({
        "ref": ref, "kind": "update", "project_ref": f"work:project:{project}", "recipient": WORKER,
        "subject": "Board update", "payload": payload, "payload_hash": content_hash(payload),
        "sender_identity": {"kind": "user", "label": "Operator"},
    })
    [held] = field.pull_mail(project, worker_name=WORKER, lease_owner=WORKER)
    return held


def _settlements(field):
    return [row for row in field.pull_outbox(relay_id="relay-1", worker_name=WORKER, wait=False)
            if row["kind"] == "control.worker_settle"]


def test_a_settle_without_a_project_finds_a_further_projects_control_and_settles_it_there(field, caplog):
    held = _control(field, PROJECTS[1], "work:control:two")
    with caplog.at_level(logging.INFO, logger="problem_board.local.store"):
        field.settle_mail("", worker_name=WORKER, message_ref=held["message_ref"], lease_id=held["lease"]["lease_id"],
                          lease_owner=WORKER, outcome="acknowledged", summary="Noted.")
    [row] = _settlements(field)
    assert row["project_ref"] == "work:project:project-two"
    assert row["payload"]["command_ref"] == "work:control:two"
    assert any("mail settle control" in r.getMessage() and "project=project-two" in r.getMessage()
               for r in caplog.records)


def test_a_settle_naming_another_project_is_refused_and_nothing_is_settled(field, caplog):
    held = _control(field, PROJECTS[1], "work:control:two")
    with caplog.at_level(logging.WARNING, logger="problem_board.local.store"), pytest.raises(DomainError) as refused:
        field.settle_mail(PROJECTS[0], worker_name=WORKER, message_ref=held["message_ref"],
                          lease_id=held["lease"]["lease_id"], lease_owner=WORKER, outcome="acknowledged",
                          summary="Noted.")
    assert refused.value.code == "field_mail_project_mismatch"
    assert refused.value.details["message_project_ref"] == "work:project:project-two"
    assert _settlements(field) == []
    assert any("code=field_mail_project_mismatch" in r.getMessage() for r in caplog.records)


def test_a_settle_naming_the_messages_own_project_is_unchanged(field):
    held = _control(field, PROJECTS[0], "work:control:one")
    field.settle_mail(PROJECTS[0], worker_name=WORKER, message_ref=held["message_ref"],
                      lease_id=held["lease"]["lease_id"], lease_owner=WORKER, outcome="acknowledged", summary="Ok.")
    [row] = _settlements(field)
    assert row["project_ref"] == "work:project:project-one"
