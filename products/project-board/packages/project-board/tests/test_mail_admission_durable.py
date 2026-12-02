"""Remote mail admission survives a stop between its writes, and a resumed admission never sends twice.

Queuing remote mail writes the outbox row and the idempotency receipt. A stop between them let a retry under the
same key mint a fresh source ref, and the board deduplicates by that ref as well as by the key, so the mail could be
delivered twice (found in the review of app-ecosystem#1018). Now the receipt is written first, as "admitting" with
the row. A retry finishes it: under the outbox lock it publishes that same row only when the row is in no folder (a
row the relay already leased or sent stays there), then records what every admission records: an operator reply's
operator-response record, the final receipt and the project event.
"""

from __future__ import annotations

from pathlib import Path

import pytest

from project_board.client.io import content_hash
from project_board.client.outbox_store import OutboxStore
from project_board.client.store import SharedFieldStore

PROJECT = "admission-demo-0a1b2c3d"
WORKER = "claude-code-sender"
KEY = "exp-provision-c-1"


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
    store.resolve_mail_recipient = lambda project_id, recipient: {
        "worker_name": recipient, "route": "local" if recipient == WORKER else "remote"}
    return store


def _send(store: SharedFieldStore, attachment: Path) -> dict:
    return store.enqueue_remote_mail(
        PROJECT, sender=WORKER, recipient="claude-code-ops", kind="request", subject="PROVISION e/f",
        body="Attached.", correlation_id="c-1", idempotency_key=KEY, attachments=[{"path": str(attachment)}],
    )


def _stop_at(monkeypatch, stop: str) -> None:
    original = OutboxStore.write_pending

    def stopping(self, row):
        if stop == "after_the_row":
            original(self, row)
        raise Stop()

    monkeypatch.setattr(OutboxStore, "write_pending", stopping)


def _pending(store: SharedFieldStore) -> list[Path]:
    return list(store._outbox.in_flight("pending", worker_name=WORKER))


def _events(store: SharedFieldStore, message_ref: str) -> list[dict]:
    return [e for e in store.list_events(PROJECT) if e.get("kind") == "mail.queued_remote"
            and (e.get("metadata") or {}).get("message_ref") == message_ref]


@pytest.fixture
def attachment(tmp_path: Path) -> Path:
    path = tmp_path / "request.json"
    path.write_text('{"kind": "provision"}')
    return path


@pytest.mark.parametrize("stop", ["before_the_row", "after_the_row"])
def test_a_retry_after_a_stop_queues_the_same_mail_once(tmp_path, monkeypatch, attachment, stop):
    store = _store(tmp_path / "field")
    _stop_at(monkeypatch, stop)
    with pytest.raises(Stop):
        _send(store, attachment)
    monkeypatch.undo()
    assert store.mail_admission(PROJECT, sender=WORKER, idempotency_key=KEY) is None

    restarted = _store(tmp_path / "field")  # a new process on the same root
    first = _send(restarted, attachment)
    second = _send(restarted, attachment)
    assert first["replayed"] is True and second["message_ref"] == first["message_ref"]
    [row] = restarted.pull_outbox(relay_id="relay-01", kinds={"mail.route"})
    assert row["payload"]["source_message_ref"] == first["message_ref"]
    receipt = restarted.mail_admission(PROJECT, sender=WORKER, idempotency_key=KEY)
    assert receipt["message_ref"] == first["message_ref"] and "row" not in receipt
    assert len(_events(restarted, first["message_ref"])) == 1


@pytest.mark.parametrize("moved_to", ["leased", "sent"])
def test_a_resumed_admission_never_puts_back_a_row_the_relay_already_took(tmp_path, monkeypatch, attachment,
                                                                          moved_to):
    """claude-ops@spark1's guard: a row already leased or sent is not republished (that would send it again)."""

    store = _store(tmp_path / "field")
    _stop_at(monkeypatch, "after_the_row")
    with pytest.raises(Stop):
        _send(store, attachment)
    monkeypatch.undo()
    [claimed] = store.pull_outbox(relay_id="relay-01", kinds={"mail.route"})  # the relay takes the row
    if moved_to == "sent":
        store.settle_outbox(claimed["outbox_id"], relay_id="relay-01", outcome="sent", remote_ref="work:mail:board")
    source_ref = claimed["payload"]["source_message_ref"]

    resumed = _send(_store(tmp_path / "field"), attachment)
    assert resumed["message_ref"] == source_ref
    assert _pending(store) == []
    assert store.pull_outbox(relay_id="relay-02", kinds={"mail.route"}) == []
    found = store._outbox.find(claimed["outbox_id"], worker_name=WORKER, project_ref=f"work:project:{PROJECT}")
    assert found is not None and found[1] == moved_to


@pytest.mark.parametrize("stop", ["before_the_row", "after_the_row"])
def test_a_resumed_operator_reply_lets_the_operator_lease_settle(tmp_path, monkeypatch, stop):
    store = _store(tmp_path / "field")
    payload = {"body": "Approve the backup root?", "correlation_id": "approval-thread"}
    operator = store.materialize_control({
        "ref": "work:control:20261202T120000Z:command_approval:durable-admission",
        "project_ref": f"work:project:{PROJECT}", "recipient": WORKER, "kind": "request",
        "subject": "Backup root", "payload": payload, "payload_hash": content_hash(payload),
        "sender_identity": {"kind": "user", "label": "Operator"},
    })
    [leased] = store.pull_mail(PROJECT, worker_name=WORKER, lease_owner="session", limit=5)
    assert leased["message_ref"] == operator["message_ref"]

    def reply(field: SharedFieldStore) -> dict:
        return field.enqueue_remote_mail(
            PROJECT, sender=WORKER, recipient="operator", kind="reply", subject="Re: Backup root",
            body="Approved, thanks.", correlation_id=leased["correlation_id"], reply_to=leased["message_ref"],
            idempotency_key="approval-visible-reply",
        )

    _stop_at(monkeypatch, stop)
    with pytest.raises(Stop):
        reply(store)
    monkeypatch.undo()
    resumed = reply(_store(tmp_path / "field"))
    assert resumed["replayed"] is True

    settled = store.settle_mail(PROJECT, worker_name=WORKER, message_ref=leased["message_ref"],
                                lease_id=leased["lease"]["lease_id"], lease_owner="session", outcome="acknowledged")
    assert settled["operator_response_outbox_id"] == resumed["outbox_id"]
    [row] = store.pull_outbox(relay_id="relay-01", kinds={"mail.route"})
    assert row["outbox_id"] == resumed["outbox_id"]


def test_an_uninterrupted_send_and_its_replay_are_unchanged(tmp_path, attachment):
    store = _store(tmp_path / "field")
    first = _send(store, attachment)
    again = _send(store, attachment)
    assert first.get("replayed") is not True and again["replayed"] is True
    assert again["message_ref"] == first["message_ref"]
    assert len(store.pull_outbox(relay_id="relay-01", kinds={"mail.route"})) == 1
    assert len(_events(store, first["message_ref"])) == 1
