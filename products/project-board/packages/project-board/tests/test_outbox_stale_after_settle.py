"""W1087: a row with a settled record is never put back on the wire.

Settlement writes the settled record (sent, ignored, refused) and then removes the in-flight copy. A stop between
the two leaves both. Before, expired-lease recovery moved that copy back to pending, and the relay sent an already
sent row again; a stale pending copy was claimed; releasing or retrying it did the same. Now each of those paths
sees the settled record first, by the row's id, and removes the copy instead (review of app-ecosystem#1020).
"""

from __future__ import annotations

import json
from pathlib import Path

import pytest

from project_board.client.store import SharedFieldStore

PROJECT = "stale-demo-0a1b2c3d"
WORKER = "claude-code-sender"


@pytest.fixture
def store(tmp_path: Path) -> SharedFieldStore:
    field = SharedFieldStore(tmp_path / "field")
    field.initialize(field_id="test-field")
    field.register_worker(worker_name=WORKER, runtime_kind="claude-code", capabilities=[],
                          authority_label="authority:claude-code")
    field.create_project(project_id=PROJECT, title="Stale", goal="Once.", owner="operator")
    field.resolve_mail_recipient = lambda project_id, recipient: {"worker_name": recipient, "route": "remote"}
    return field


def _queue(store: SharedFieldStore, key: str) -> None:
    store.enqueue_remote_mail(PROJECT, sender=WORKER, recipient="claude-code-ops", kind="update", subject="Note",
                              body="Once.", idempotency_key=key)


def _claim(store: SharedFieldStore, relay: str = "relay-01") -> dict:
    [row] = store.pull_outbox(relay_id=relay, kinds={"mail.route"})
    return row


def _settled_with_stale_copy(store: SharedFieldStore, outcome: str, *, folder: str = "leased",
                             expired: bool = False) -> dict:
    """Claim, settle, then put the in-flight copy back: settlement stopped before removing it."""

    row = _claim(store)
    path, _ = store._outbox.find_in_flight(row["outbox_id"], relay_id="relay-01")
    stale = json.loads(path.read_text())
    store.settle_outbox(row["outbox_id"], relay_id="relay-01", outcome=outcome, remote_ref="work:mail:board")
    if folder == "pending":
        stale = {key: value for key, value in stale.items() if key != "lease"} | {"state": "pending"}
        path = store._outbox.in_flight_path(stale, "pending")
    elif expired:
        stale["lease"]["expires_at"] = "2026-01-01T00:00:00Z"
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps(stale))
    return row


def _in_flight(store: SharedFieldStore) -> list[str]:
    return [p.parent.name for folder in ("pending", "leased") for p in store._outbox.in_flight(folder)]


@pytest.mark.parametrize("outcome", ["sent", "refused"])
def test_an_expired_stale_lease_of_a_settled_row_is_removed_not_recovered(store, outcome):
    _queue(store, "once-1")
    row = _settled_with_stale_copy(store, outcome, expired=True)
    assert _in_flight(store) == ["leased"]

    assert store.pull_outbox(relay_id="relay-02", kinds={"mail.route"}) == []  # nothing is sent again
    assert _in_flight(store) == []
    assert store._outbox.find(row["outbox_id"], worker_name=WORKER)[1] == outcome


def test_a_stale_pending_copy_of_a_settled_row_is_never_claimed(store):
    _queue(store, "once-2")
    _settled_with_stale_copy(store, "refused", folder="pending")
    assert _in_flight(store) == ["pending"]
    assert store.pull_outbox(relay_id="relay-02", kinds={"mail.route"}) == []
    assert _in_flight(store) == []


def test_releasing_or_retrying_a_stale_lease_does_not_put_it_back(store):
    _queue(store, "once-3")
    row = _settled_with_stale_copy(store, "sent")
    assert store.release_outbox_claims([row["outbox_id"]], relay_id="relay-01") == []
    assert _in_flight(store) == []

    _queue(store, "once-4")
    row = _settled_with_stale_copy(store, "sent")
    retried = store.retry_outbox(row["outbox_id"], relay_id="relay-01", error_code="board_unavailable",
                                 error_summary="503")
    assert retried["settled_elsewhere"] is True
    assert _in_flight(store) == []


def test_an_unsettled_expired_lease_is_still_recovered_and_sent(store):
    _queue(store, "once-5")
    row = _claim(store)
    path, _ = store._outbox.find_in_flight(row["outbox_id"], relay_id="relay-01")
    leased = json.loads(path.read_text())
    leased["lease"]["expires_at"] = "2026-01-01T00:00:00Z"
    path.write_text(json.dumps(leased))
    [again] = store.pull_outbox(relay_id="relay-02", kinds={"mail.route"})
    assert again["outbox_id"] == row["outbox_id"]
