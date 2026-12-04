"""Remote mail admission survives a stop between its writes, and a resumed admission never sends twice.

Queuing remote mail writes the outbox row and the idempotency receipt. A stop between them let a retry under the
same key mint a fresh source ref, and the board deduplicates by that ref as well as by the key, so the mail could be
delivered twice (found in the review of app-ecosystem#1018). Now the receipt is written first, as "admitting" with
the row. A retry finishes it: under the outbox lock it publishes that same row only when the row is in no folder (a
row the relay already leased or sent stays there), then records what every admission records: an operator reply's
operator-response record and the project event (under a stable id), then the final receipt.

A relay settlement that refuses the row releases the key under the outbox lock; both the first admission and a
resumed one hold that lock from publishing the row to writing the final receipt, so a refusal can never release the
key before the receipt exists and be undone by it. A resumed admission whose row was already settled as not sent
releases the key itself and becomes a new delivery, as after any refusal.
"""

from __future__ import annotations

import threading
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


def _refuse(store: SharedFieldStore, outbox_id: str) -> None:
    """The relay's definite refusal: claim the row and settle it refused (which releases the key)."""

    claimed = store.pull_outbox(relay_id="relay-01", kinds={"mail.route"})
    assert [row["outbox_id"] for row in claimed] == [outbox_id]
    store.settle_outbox(outbox_id, relay_id="relay-01", outcome="refused", remote_disposition="refused_by_board")


def test_a_refusal_overlapping_the_first_admission_is_not_undone_by_its_receipt(tmp_path, monkeypatch, attachment):
    store = _store(tmp_path / "field")
    original = OutboxStore.write_pending
    relay = {}

    def publish_then_refuse(self, row):
        original(self, row)
        # The relay sees the row at once and refuses it while the sender is still completing the admission.
        relay["thread"] = threading.Thread(target=_refuse, args=(_store(tmp_path / "field"), row["outbox_id"]))
        relay["thread"].start()
        relay["thread"].join(timeout=0.5)
        relay["waited"] = relay["thread"].is_alive()  # it waits for the outbox lock the sender holds

    monkeypatch.setattr(OutboxStore, "write_pending", publish_then_refuse)
    first = _send(store, attachment)
    monkeypatch.undo()
    relay["thread"].join(timeout=10)
    assert relay["waited"] is True and not relay["thread"].is_alive()

    # The refusal released the key after the receipt was written, so it stays released.
    assert store.mail_admission(PROJECT, sender=WORKER, idempotency_key=KEY) is None
    again = _send(store, attachment)  # a verified refusal permits a new same-key delivery
    assert again.get("replayed") is not True and again["message_ref"] != first["message_ref"]
    [row] = store.pull_outbox(relay_id="relay-02", kinds={"mail.route"})
    assert row["payload"]["source_message_ref"] == again["message_ref"]


@pytest.mark.parametrize("corrected", [False, True])
def test_a_restart_after_a_refusal_that_stopped_before_releasing_the_key_is_a_new_delivery(
        tmp_path, monkeypatch, attachment, corrected):
    store = _store(tmp_path / "field")
    _stop_at(monkeypatch, "after_the_row")
    with pytest.raises(Stop):
        _send(store, attachment)
    monkeypatch.undo()
    [claimed] = store.pull_outbox(relay_id="relay-01", kinds={"mail.route"})
    monkeypatch.setattr(SharedFieldStore, "_release_outbox_idempotency", lambda self, row: None)  # it stops here
    store.settle_outbox(claimed["outbox_id"], relay_id="relay-01", outcome="refused",
                        remote_disposition="refused_by_board")
    monkeypatch.undo()

    if corrected:
        attachment.write_text('{"kind": "provision", "fixed": true}')
    retried = _send(_store(tmp_path / "field"), attachment)
    assert retried.get("replayed") is not True
    assert retried["message_ref"] != claimed["payload"]["source_message_ref"]
    [row] = store.pull_outbox(relay_id="relay-02", kinds={"mail.route"})
    assert row["outbox_id"] == retried["outbox_id"]  # the refused row was not published again
    found = store._outbox.find(claimed["outbox_id"], worker_name=WORKER, project_ref=f"work:project:{PROJECT}")
    assert found is not None and found[1] == "refused"


def test_a_stop_after_the_event_and_before_the_final_receipt_records_the_event_once(tmp_path, monkeypatch,
                                                                                    attachment):
    store = _store(tmp_path / "field")
    original = SharedFieldStore._write_mail_idempotency

    def stop_on_final(self, project_id, sender, key, row):
        if row.get("admission") != "admitting":
            raise Stop()
        return original(self, project_id, sender, key, row)

    monkeypatch.setattr(SharedFieldStore, "_write_mail_idempotency", stop_on_final)
    with pytest.raises(Stop):
        _send(store, attachment)
    monkeypatch.undo()
    resumed = _send(_store(tmp_path / "field"), attachment)
    assert resumed["replayed"] is True
    assert len(_events(store, resumed["message_ref"])) == 1
    assert len(store.pull_outbox(relay_id="relay-01", kinds={"mail.route"})) == 1


@pytest.mark.parametrize("corrected", [False, True])
def test_a_refusal_that_stopped_before_releasing_a_final_receipt_still_permits_a_new_delivery(
        tmp_path, monkeypatch, attachment, corrected):
    """codex-app@e-home P1: the admission finished, then the relay wrote the refused row and stopped before it
    released the key. The final receipt must not replay a known refusal or turn a correction into a conflict."""

    store = _store(tmp_path / "field")
    first = _send(store, attachment)
    [claimed] = store.pull_outbox(relay_id="relay-01", kinds={"mail.route"})
    monkeypatch.setattr(SharedFieldStore, "_release_outbox_idempotency", lambda self, row: None)  # it stops here
    store.settle_outbox(claimed["outbox_id"], relay_id="relay-01", outcome="refused",
                        remote_disposition="refused_by_board")
    monkeypatch.undo()
    assert store.mail_admission(PROJECT, sender=WORKER, idempotency_key=KEY) is None

    if corrected:
        attachment.write_text('{"kind": "provision", "fixed": true}')
    again = _send(_store(tmp_path / "field"), attachment)
    assert again.get("replayed") is not True and again["message_ref"] != first["message_ref"]
    [row] = store.pull_outbox(relay_id="relay-02", kinds={"mail.route"})
    assert row["outbox_id"] == again["outbox_id"]


def test_different_content_after_an_interrupted_admission_is_a_conflict_and_publishes_nothing(
        tmp_path, monkeypatch, attachment):
    """codex-app@e-home P2: the stop came before the row was written; a retry with other content is refused before
    the saved row is published or anything recorded. The original content then finishes the send once."""

    from project_board.contract.errors import DomainError

    store = _store(tmp_path / "field")
    _stop_at(monkeypatch, "before_the_row")
    with pytest.raises(Stop):
        _send(store, attachment)
    monkeypatch.undo()
    original = attachment.read_text()
    attachment.write_text('{"kind": "provision", "other": true}')
    with pytest.raises(DomainError) as conflict:
        _send(_store(tmp_path / "field"), attachment)
    assert conflict.value.code == "field_mail_idempotency_conflict"
    assert _pending(store) == []
    assert store.mail_admission(PROJECT, sender=WORKER, idempotency_key=KEY) is None

    attachment.write_text(original)
    finished = _send(_store(tmp_path / "field"), attachment)
    assert finished["replayed"] is True
    [row] = store.pull_outbox(relay_id="relay-01", kinds={"mail.route"})
    assert row["payload"]["source_message_ref"] == finished["message_ref"]
    assert len(_events(store, finished["message_ref"])) == 1


def _settle_and_leave_the_lease(store, monkeypatch, outbox_id: str, outcome: str) -> None:
    """Settlement that stopped after writing the settled record and before removing the leased copy (and, for a
    refusal, before releasing the key): both copies exist afterwards."""

    found = store._outbox.find_in_flight(outbox_id, relay_id="relay-01")
    assert found is not None and found[1] == "leased"
    lease_path, stale = found[0], found[0].read_bytes()
    monkeypatch.setattr(SharedFieldStore, "_release_outbox_idempotency", lambda self, row: None)
    store.settle_outbox(outbox_id, relay_id="relay-01", outcome=outcome, remote_disposition=f"{outcome}_by_board")
    monkeypatch.undo()
    lease_path.write_bytes(stale)  # the stale leased copy survives the stop


def test_a_refusal_interrupted_inside_settlement_still_permits_a_new_delivery(tmp_path, monkeypatch, attachment):
    """codex-app@e-home: the settled record is the outcome even while a stale leased copy remains."""

    store = _store(tmp_path / "field")
    first = _send(store, attachment)
    [claimed] = store.pull_outbox(relay_id="relay-01", kinds={"mail.route"})
    _settle_and_leave_the_lease(store, monkeypatch, claimed["outbox_id"], "refused")
    assert store._outbox.find(claimed["outbox_id"], worker_name=WORKER)[1] == "leased"  # the stale copy is there
    assert store.mail_admission(PROJECT, sender=WORKER, idempotency_key=KEY) is None

    again = _send(_store(tmp_path / "field"), attachment)
    assert again.get("replayed") is not True and again["message_ref"] != first["message_ref"]


def test_a_sent_row_interrupted_inside_settlement_stays_sent_and_is_not_resent(tmp_path, monkeypatch, attachment):
    store = _store(tmp_path / "field")
    first = _send(store, attachment)
    [claimed] = store.pull_outbox(relay_id="relay-01", kinds={"mail.route"})
    _settle_and_leave_the_lease(store, monkeypatch, claimed["outbox_id"], "sent")
    assert store.mail_admission(PROJECT, sender=WORKER, idempotency_key=KEY)["message_ref"] == first["message_ref"]

    again = _send(_store(tmp_path / "field"), attachment)
    assert again["replayed"] is True and again["message_ref"] == first["message_ref"]
    assert _pending(store) == []  # nothing published again


def test_an_old_rows_late_release_leaves_a_newer_deliverys_receipt_alone(tmp_path, monkeypatch, attachment):
    """After a refusal the key names a new delivery; the old row's settlement, arriving late, must not release it."""

    store = _store(tmp_path / "field")
    _send(store, attachment)
    [old] = store.pull_outbox(relay_id="relay-01", kinds={"mail.route"})
    _settle_and_leave_the_lease(store, monkeypatch, old["outbox_id"], "refused")
    newer = _send(store, attachment)  # a new delivery under the same key
    assert newer["outbox_id"] != old["outbox_id"]
    store._release_outbox_idempotency({**old, "state": "refused"})  # the old row's release, late
    receipt = store.mail_admission(PROJECT, sender=WORKER, idempotency_key=KEY)
    assert receipt is not None and receipt["outbox_id"] == newer["outbox_id"]


def test_a_late_release_overlapping_a_new_admission_never_removes_its_admitting_receipt(tmp_path, monkeypatch,
                                                                                        attachment):
    """codex-app@e-home (8bcbc6d3): an old row's release reads the key, then removes it. A new admission whose
    admitting receipt landed between the two lost its durable record; if its sender then stopped after
    publishing, a retry made a second delivery. The admitting write is under the outbox lock the release holds."""

    store = _store(tmp_path / "field")
    _send(store, attachment)
    [old] = store.pull_outbox(relay_id="relay-01", kinds={"mail.route"})
    _settle_and_leave_the_lease(store, monkeypatch, old["outbox_id"], "refused")
    store._remove_mail_idempotency(PROJECT, WORKER, KEY)  # the key is free: the next send is a new delivery

    read_done, proceed = threading.Event(), threading.Event()
    original_read = SharedFieldStore._read_mail_idempotency

    def paused_read(self, project_id, sender, key):
        value = original_read(self, project_id, sender, key)
        if threading.current_thread().name == "late-release":
            read_done.set()
            proceed.wait(timeout=5)  # the release pauses between its read and its delete
        return value

    monkeypatch.setattr(SharedFieldStore, "_read_mail_idempotency", paused_read)
    def late_release():
        from project_board.client.io import exclusive_lock

        with exclusive_lock(store._outbox.lock):  # as settle_outbox and mark_routed_mail_refused hold it
            store._release_outbox_idempotency({**old, "state": "refused"})

    release = threading.Thread(target=late_release, name="late-release")
    release.start()
    assert read_done.wait(timeout=5)

    stopped = {}

    def send_then_stop():
        original_complete = SharedFieldStore._complete_remote_admission

        def stop(self, *args, **kwargs):
            raise Stop()  # the sender stops after publishing its row, before the final receipt

        monkeypatch.setattr(SharedFieldStore, "_complete_remote_admission", stop)
        try:
            _send(_store(tmp_path / "field"), attachment)
        except Stop:
            stopped["yes"] = True
        finally:
            monkeypatch.setattr(SharedFieldStore, "_complete_remote_admission", original_complete)

    sender = threading.Thread(target=send_then_stop, name="new-sender")
    sender.start()
    sender.join(timeout=0.5)
    assert sender.is_alive()  # it waits for the outbox lock the release holds
    proceed.set()
    release.join(timeout=10)
    sender.join(timeout=10)
    monkeypatch.undo()
    assert stopped == {"yes": True}

    # The new delivery's admitting receipt survived the late release: a retry finishes that same delivery.
    resumed = _send(_store(tmp_path / "field"), attachment)
    assert resumed["replayed"] is True
    rows = [row for row in store.pull_outbox(relay_id="relay-02", kinds={"mail.route"})]
    assert [row["payload"]["source_message_ref"] for row in rows] == [resumed["message_ref"]]
