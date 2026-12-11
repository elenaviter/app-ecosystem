"""W1215: a run that only repeats the last receipt's report failures keeps no new receipt until that one is a day old."""

from __future__ import annotations

from datetime import datetime, timedelta, timezone

from project_board.client import reconciliation_receipts as receipts
from project_board.contract.mailbox_reconciliation_contract import (
    MAILBOX_RECONCILIATION_RECEIPT_SCHEMA,
    MAILBOX_RECONCILIATION_RETENTION_DAYS,
    normalize_receipt,
)
from project_board.contract.reference_records import reference_for_record

from test_relay_local_state import PROJECT, WORKER, field  # noqa: F401

PENDING = {"source_message_ref": "work:mail:one", "failed_recipient": "retired-worker", "notice_recipient": "operator",
           "code": "canonical_notice_coverage_pending", "reason": "Canonical retirement notice coverage remains pending."}


def _run(index: int, at: datetime, failures: list[dict], archived: int = 0) -> dict:
    stamp = at.strftime("%Y-%m-%dT%H:%M:%SZ")
    value = {
        "schema": MAILBOX_RECONCILIATION_RECEIPT_SCHEMA,
        "receipt_id": f"mailbox-reconciliation_{at.strftime('%Y%m%dT%H%M%SZ')}_{index:04d}",
        "project_ref": f"work:project:{PROJECT}", "reporter_worker_name": WORKER,
        "host_id": "host-01", "relay_id": "relay-01", "started_at": stamp, "completed_at": stamp,
        "examined": {"recipient_directory_entries": 1, "undeliverable_records": 0, "mailboxes": []},
        "archived_count": archived,
        "archived_mailboxes": ([{"recipient": "retired-worker", "count": archived, "archive_ref": "local:archive:one"}]
                               if archived else []),
        "failure_notices": [], "report_failures": failures,
    }
    value["receipt_ref"] = reference_for_record("mail_reconciliation", value)
    return normalize_receipt(value)


def test_the_window_is_the_coordinators_fourteen_days():
    assert MAILBOX_RECONCILIATION_RETENTION_DAYS == 14


def test_a_pending_notice_is_recorded_once_a_day_not_every_run(field, monkeypatch):
    now = datetime.now(timezone.utc).replace(microsecond=0)
    first = receipts.record_receipt(field, PROJECT, worker_name=WORKER, receipt=_run(1, now - timedelta(hours=2), [PENDING]))
    assert first["stored"] is True
    marker = receipts.read_marker(field, PROJECT, WORKER)
    assert marker["last_report_failures_key"] == receipts.report_failures_key({"report_failures": [PENDING]})

    # the next run, same failure: the marker counts it, no receipt is kept
    again = receipts.record_receipt(field, PROJECT, worker_name=WORKER, receipt=_run(2, now - timedelta(hours=1), [PENDING]))
    assert again["stored"] is False
    marker = receipts.read_marker(field, PROJECT, WORKER)
    assert marker["runs_since_receipt"] == 1 and marker["last_receipt_ref"] == first["receipt"]["receipt_ref"]

    # a different failure set, or anything archived, is information again
    other = dict(PENDING, source_message_ref="work:mail:two")
    assert receipts.record_receipt(field, PROJECT, worker_name=WORKER,
                                   receipt=_run(3, now - timedelta(minutes=50), [PENDING, other]))["stored"] is True
    assert receipts.record_receipt(field, PROJECT, worker_name=WORKER,
                                   receipt=_run(4, now - timedelta(minutes=40), [PENDING, other], archived=1))["stored"] is True

    # once the last receipt is a day old, the same failures are recorded again, so the evidence outlives the window
    later = now + timedelta(seconds=receipts.REPEATED_FAILURES_REFRESH_SECONDS)
    real = receipts.datetime

    class Clock(real):
        @classmethod
        def now(cls, tz=None):
            return later

    monkeypatch.setattr(receipts, "datetime", Clock)
    assert receipts.record_receipt(field, PROJECT, worker_name=WORKER,
                                   receipt=_run(5, later, [PENDING, other], archived=0))["stored"] is True


def test_a_failure_that_clears_and_comes_back_is_recorded_again(field):
    now = datetime.now(timezone.utc).replace(microsecond=0)
    receipts.record_receipt(field, PROJECT, worker_name=WORKER, receipt=_run(1, now - timedelta(hours=1), [PENDING]))
    assert receipts.record_receipt(field, PROJECT, worker_name=WORKER, receipt=_run(2, now, []))["stored"] is False
    assert receipts.read_marker(field, PROJECT, WORKER)["last_report_failures_key"] == ""
    # claude-app-eg's review: it cleared, then came back; that is information again
    assert receipts.record_receipt(field, PROJECT, worker_name=WORKER,
                                   receipt=_run(3, now + timedelta(minutes=1), [PENDING]))["stored"] is True


def test_a_changed_reason_under_the_same_original_and_code_is_a_repeat(field):
    now = datetime.now(timezone.utc).replace(microsecond=0)
    receipts.record_receipt(field, PROJECT, worker_name=WORKER, receipt=_run(1, now - timedelta(hours=1), [PENDING]))
    reworded = dict(PENDING, reason="Still pending.", notice_recipient="claude-code-other")
    assert receipts.record_receipt(field, PROJECT, worker_name=WORKER, receipt=_run(2, now, [reworded]))["stored"] is False
