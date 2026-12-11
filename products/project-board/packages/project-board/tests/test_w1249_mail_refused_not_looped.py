"""Mail into a project the sender does not attend stops on the first attempt (W1249, 8 Dec 2026).

Live: Quickstart's coordinator sent eight messages in KDCube Maintenance, a project its agent did not attend on that
machine. Each `pb worker send` answered OK (the mail was queued); the relay sent it, the board refused it, and the
relay's refusal notice to the sender could not be written in a project mailbox the sender does not have
(`field_worker_not_linked`). The relay retried that notice for ever: the rows stayed pending, the board's code was
kept nowhere, and two other rows on the same machine had been pending since 30 Oct.

The operator, 8 Dec 2026: "it simply should stop on the firts attempt", "only shread agent can coomunicate with that
project", "and not anyoene outside of it". So the send refuses at once, and a row already queued settles refused with
the board's code (shown by `pb worker deliveries --state refused`, replayable), logged with both codes.
"""

from __future__ import annotations

import asyncio
import logging
from argparse import Namespace
from types import SimpleNamespace

import pytest

from project_board.client import relay
from project_board.contract.errors import DomainError

ATTENDED = "work:project:quickstart"
OTHER = "work:project:kdcube-maintenance"


class RefusingBoard:
    async def action(self, *, object_ref: str, action: str, payload=None, **_kwargs):
        raise DomainError("work_worker_not_linked", "The sending worker is not linked to this project.", status=403)


class Field:
    def __init__(self, rows, notice_error: DomainError):
        self.rows = {row["outbox_id"]: row for row in rows}
        self.notice_error = notice_error
        self.settled: dict[str, dict] = {}
        self.retried: dict[str, str] = {}

    def pull_outbox(self, *, relay_id, worker_name="", project_ref="", limit=20, kinds=None, wait=True, **_):
        return [dict(row, payload=dict(row["payload"])) for oid, row in self.rows.items()
                if oid not in self.settled and oid not in self.retried][:limit]

    def settle_outbox(self, outbox_id, *, relay_id, outcome, remote_disposition="", remote_result=None, wait=False, **_):
        self.settled[outbox_id] = {"outcome": outcome, "remote_disposition": remote_disposition,
                                   "remote_result": remote_result}
        return {"outbox_id": outbox_id}

    def retry_outbox(self, outbox_id, *, relay_id, error_code="", wait=False, **_):
        self.retried[outbox_id] = error_code
        return {"outbox_id": outbox_id}

    def report_mail_delivery_failure(self, *args, **kwargs):
        raise self.notice_error


def _adapter(field):
    adapter = object.__new__(relay.ProblemBoardHostRelayAdapter)
    adapter.config = SimpleNamespace(project_id="", worker_name="worker-a", relay_id="relay-1",
                                     connection_hub_profile="own-profile")
    adapter.field = field
    adapter.client = adapter.own_client = RefusingBoard()
    adapter.project_clients, adapter.project_profiles = {}, {}
    adapter.own_profile = "own-profile"
    adapter._outbox_finishes = set()
    adapter._trace = None
    return adapter


def _row(outbox_id):
    return {"outbox_id": outbox_id, "kind": "mail.route", "project_ref": OTHER, "worker_name": "worker-a",
            "payload": {"recipient": "coordinator", "kind": "update", "subject": "s", "body": "b"}}


def test_a_refused_mail_whose_notice_cannot_be_written_settles_refused_with_the_boards_code(caplog):
    field = Field([_row("o1")], DomainError("field_worker_not_linked", "The addressed worker worker-a is not linked "
                                            "to this project and cannot read its mailbox.", status=403))
    with caplog.at_level(logging.WARNING, logger=relay.logger.name):
        counts = asyncio.run(_adapter(field)._flush_outbox_unlocked())
    assert field.retried == {}, "never retried: it would loop for ever"
    settled = field.settled["o1"]
    assert settled["outcome"] == "refused" and settled["remote_disposition"] == "work_worker_not_linked"
    assert settled["remote_result"]["error"]["code"] == "work_worker_not_linked"
    assert settled["remote_result"]["delivery_failure_notice"]["code"] == "field_worker_not_linked"
    assert counts["outbox_refused"] == 1 and counts["outbox_retried"] == 0
    assert any("outbox_id=o1" in r.getMessage() and "code=work_worker_not_linked" in r.getMessage()
               and "notice_code=field_worker_not_linked" in r.getMessage() for r in caplog.records)


def test_a_notice_that_failed_for_a_passing_reason_is_still_retried():
    field = Field([_row("o1")], DomainError("field_mail_lock_busy", "The mailbox is busy.", status=503))
    counts = asyncio.run(_adapter(field)._flush_outbox_unlocked())
    assert field.retried == {"o1": "field_delivery_failure_notice_failed"} and field.settled == {}
    assert counts["outbox_retried"] == 1


def _send(tmp_path, project_ref, *, attended):
    from project_board.client import cli
    from project_board.client.store import SharedFieldStore
    from relay_helpers import make_host

    host, identity, _channel = make_host(tmp_path)
    field = SharedFieldStore(host.field_root)
    field.initialize(field_id="w1249")
    field.register_worker(
        worker_name=identity.worker_name, worker_identity=identity.worker_identity,
        runtime_kind=identity.runtime_kind, runtime_session_id=identity.runtime_session_id,
        capabilities=[], authority_label="connection-hub:test-profile", control_plane_state="published",
        attended_project_refs=attended,
    )
    values = {
        "command": "worker", "worker_command": "send",
        "runtime_kind": identity.runtime_kind, "runtime_session_id": identity.runtime_session_id,
        "config": str(host.path), "project_ref": project_ref, "recipient": "coordinator", "route": "auto",
        "kind": "update", "subject": "Status", "body": "A status.", "body_file": None, "payload_file": None,
        "work_ref": None, "correlation_id": None, "reply_to": None,
        "idempotency_key": "w1249-send-1", "attach": None,
    }
    return cli, Namespace(**values), field, identity


def test_a_send_into_a_project_the_agent_does_not_attend_is_refused_and_queues_nothing(tmp_path, caplog):
    cli, args, field, identity = _send(tmp_path, OTHER, attended=[ATTENDED])
    with caplog.at_level(logging.WARNING), pytest.raises(DomainError) as refused:
        cli._worker_command(args)
    assert refused.value.code == "field_mail_sender_not_attending"
    assert refused.value.details == {"project_ref": OTHER, "attended_project_refs": [ATTENDED]}
    assert "Nothing was queued" in str(refused.value)
    assert field.list_mail_deliveries(worker_name=identity.worker_name, states=("pending",))["total"] == 0
    assert any("code=field_mail_sender_not_attending" in r.getMessage() for r in caplog.records)


def test_a_send_into_an_attended_project_is_not_refused_by_attendance(tmp_path):
    cli, args, _field, _identity = _send(tmp_path, ATTENDED, attended=[ATTENDED])
    try:
        cli._worker_command(args)
    except DomainError as exc:  # later steps (the recipient, the channel) may refuse in this bare host
        assert exc.code != "field_mail_sender_not_attending"
