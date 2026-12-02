"""Remote mail admission survives a stop between its two writes (W1067, review of #1018).

Queuing remote mail writes the outbox row and the idempotency receipt. A stop between them let a retry under the
same key mint a fresh source ref, and the board deduplicates by that ref as well as by the key, so the mail could be
delivered twice. The receipt is now written first, as "admitting" with the row; a retry republishes that same row
(or finds it) and finishes the receipt.
"""

from __future__ import annotations

from pathlib import Path

import pytest

from project_board.client.outbox_store import OutboxStore
from project_board.client.store import SharedFieldStore

PROJECT = "admission-demo-0a1b2c3d"
WORKER = "claude-code-sender"


class Stop(Exception):
    pass


def _store(root: Path) -> SharedFieldStore:
    store = SharedFieldStore(root)
    if not (root / ".initialized").exists():
        store.initialize(field_id="test-field")
        store.register_worker(worker_name=WORKER, runtime_kind="claude-code", capabilities=[],
                              authority_label="authority:claude-code")
        store.create_project(project_id=PROJECT, title="Admission", goal="Once.", owner="operator")
        (root / ".initialized").write_text("1")
    store.resolve_mail_recipient = lambda project_id, recipient: {"worker_name": recipient, "route": "remote"}
    return store


def _send(store: SharedFieldStore, attachment: Path) -> dict:
    return store.enqueue_remote_mail(
        PROJECT, sender=WORKER, recipient="claude-code-ops", kind="request", subject="PROVISION e/f",
        body="Attached.", correlation_id="c-1", idempotency_key="exp-provision-c-1",
        attachments=[{"path": str(attachment)}],
    )


def _rows(store: SharedFieldStore) -> list[dict]:
    return [row["payload"] for row in store.pull_outbox(relay_id="relay-01", kinds={"mail.route"})]


@pytest.mark.parametrize("stop", ["before_the_row", "after_the_row"])
def test_a_retry_after_a_stop_queues_the_same_mail_once(tmp_path, monkeypatch, stop):
    attachment = tmp_path / "request.json"
    attachment.write_text('{"kind": "provision"}')
    store = _store(tmp_path / "field")
    original = OutboxStore.write_pending

    def stopping(self, row):
        if stop == "after_the_row":
            original(self, row)
        raise Stop()

    monkeypatch.setattr(OutboxStore, "write_pending", stopping)
    with pytest.raises(Stop):
        _send(store, attachment)
    monkeypatch.setattr(OutboxStore, "write_pending", original)
    assert store.mail_admission(PROJECT, sender=WORKER, idempotency_key="exp-provision-c-1") is None

    restarted = _store(tmp_path / "field")  # a new process on the same root
    first = _send(restarted, attachment)
    second = _send(restarted, attachment)
    assert first["replayed"] is True and second["message_ref"] == first["message_ref"]
    [row] = _rows(restarted)
    assert row["source_message_ref"] == first["message_ref"]
    receipt = restarted.mail_admission(PROJECT, sender=WORKER, idempotency_key="exp-provision-c-1")
    assert receipt["message_ref"] == first["message_ref"] and "row" not in receipt


def test_an_uninterrupted_send_and_its_replay_are_unchanged(tmp_path):
    attachment = tmp_path / "request.json"
    attachment.write_text('{"kind": "provision"}')
    store = _store(tmp_path / "field")
    first = _send(store, attachment)
    again = _send(store, attachment)
    assert first.get("replayed") is not True and again["replayed"] is True
    assert again["message_ref"] == first["message_ref"]
    assert len(_rows(store)) == 1
