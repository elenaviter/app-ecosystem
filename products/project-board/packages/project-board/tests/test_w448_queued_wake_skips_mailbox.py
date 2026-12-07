"""A wake waiting in the native queue does not re-read the mailbox (W448 fix 3).

On dev-main, 2026-10-05 01:18-01:34Z, after fixes 1 and 2, the relay's
accounting still named ``SharedFieldStore.pending_worker_mail_refs`` as the
holder of a channel's store thread 22 times, up to 10.7 s. The relay log had
80 ``wake deduplicated`` cycles for the coordinator in those 15 minutes and one
push: every cycle read its 382-message inbox twice, though a wake already in
the native queue is never pushed again and the cycle could only end as a
deduplicated wake. While a queued wake waits before its deadline, its own refs
now stand in for the mailbox; nothing is kept between cycles (the operator,
2026-10-03: "we are distributed system, and no we do not use any module level
caches!"). Past the deadline, or in any other wake state, the mailbox is read
as before.
"""

from __future__ import annotations

import asyncio

import pytest

from project_board.client import relay
from project_board.client import store as store_module
from project_board.client.store import SharedFieldStore
from relay_helpers import make_host, make_supervisor

WAKE = "wake_0000000000000000000000000000f448"
REAL_FUTURE = store_module._future


def _queued(tmp_path, monkeypatch, *, deadline_passed: bool = False):
    host, identity, channel = make_host(tmp_path)
    field = SharedFieldStore(host.field_root)
    field.initialize(field_id="w448-fix3")
    field.register_worker(
        worker_name=identity.worker_name, worker_identity=identity.worker_identity,
        runtime_kind=identity.runtime_kind, runtime_session_id=identity.runtime_session_id,
        capabilities=[], authority_label="connection-hub:test-profile", control_plane_state="published",
    )
    field.listen_worker(identity.worker_name, check_interval_seconds=30)
    refs = [
        field.send_mail("", sender="control-plane", recipient=identity.worker_name, kind="request",
                        subject=f"Pending {number}", body="Waiting.",
                        idempotency_key=f"pending-{number}")["message_ref"]
        for number in range(3)
    ]
    if deadline_passed:
        monkeypatch.setattr(store_module, "_future", lambda seconds: "2020-01-01T00:00:00Z")
    field.prepare_worker_session_wake(identity.worker_name, message_refs=refs, wake_id=WAKE)
    field.record_worker_session_delivery(
        identity.worker_name, adapter="codex-queue", state="attached", event_kind="input.available",
        delivered=True, message_refs=refs, wake_id=WAKE, prepared=True, queued_submission_id="sub-1",
    )
    monkeypatch.setattr(store_module, "_future", REAL_FUTURE)
    subscription = field.worker_listener_session(identity.worker_name)["subscription"]
    assert subscription["outstanding_wake_id"] == WAKE
    assert subscription["wake_delivery_state"] == "queued"
    return host, identity, channel, field, refs


@pytest.fixture
def driven(monkeypatch):
    """The relay's wake decision with the queue listing and the push replaced."""

    reads: list[str] = []
    real_read = SharedFieldStore.pending_worker_mail_refs
    own: dict[str, object] = {"root": None}

    def counted(self, worker_name, *, wait=True):
        # W1191: only reads of this test's own store count. The patch is process-wide and every test here uses the
        # same worker name, so a read by anything else still running in the process (a store thread an earlier test
        # left) was counted too: one extra read failed these tests twice in pb releases' full-suite prepare.
        if own["root"] is not None and self.root == own["root"]:
            reads.append(worker_name)
        return real_read(self, worker_name, wait=wait)

    monkeypatch.setattr(SharedFieldStore, "pending_worker_mail_refs", counted)
    monkeypatch.setattr(relay, "session_with_limit_state",
                        lambda listener, **_: {**listener, "limit_state": {"kind": "ok", "resets_at": ""}})

    def drive(host, channel):
        own["root"] = SharedFieldStore(host.field_root).root
        supervisor = make_supervisor(host)
        pushes: list[dict] = []

        async def reconcile(*_args, **_kwargs):
            return None

        async def notify(_host, _channel, **kwargs):
            pushes.append(kwargs)
            return {"delivered": True}

        monkeypatch.setattr(supervisor, "_reconcile_session_queue", reconcile)
        monkeypatch.setattr(supervisor, "_notify_session", notify)
        result = asyncio.run(supervisor._notify_available_input(host, channel))
        return result, pushes

    return reads, drive


def test_a_queued_wake_before_its_deadline_reads_no_mailbox(tmp_path, monkeypatch, driven):
    reads, drive = driven
    host, _identity, channel, _field, _refs = _queued(tmp_path, monkeypatch)

    for _cycle in range(4):
        result, pushes = drive(host, channel)
        assert result["deduplicated"] is True and result["wake_id"] == WAKE
        assert pushes == [], "a queued wake is never pushed again"

    assert reads == [], "four cycles read the mailbox 8 times before fix 3"


def test_the_skip_is_said_in_the_dedup_line(tmp_path, monkeypatch, driven, caplog):
    _reads, drive = driven
    host, _identity, channel, _field, _refs = _queued(tmp_path, monkeypatch)
    with caplog.at_level("INFO", logger="project_board.client.relay"):
        drive(host, channel)
    lines = [record.getMessage() for record in caplog.records if "wake deduplicated" in record.getMessage()]
    assert lines and lines[-1].endswith("pending=3 mailbox=unread_queued_wake")


def test_past_the_deadline_the_mailbox_is_read_and_new_mail_rides_the_retry(tmp_path, monkeypatch, driven):
    reads, drive = driven
    host, identity, channel, field, refs = _queued(tmp_path, monkeypatch, deadline_passed=True)
    later = field.send_mail("", sender="control-plane", recipient=identity.worker_name, kind="request",
                            subject="Arrived during the wait", body="New.", idempotency_key="later")["message_ref"]

    _result, pushes = drive(host, channel)

    assert reads, "past its deadline the wake decision reads the mailbox again"
    assert len(pushes) == 1 and pushes[0]["retried"] is True and pushes[0]["wake_id"] == WAKE
    assert set(pushes[0]["message_refs"]) == {*refs, later}


def test_mail_that_arrives_during_a_queued_wake_stays_pending(tmp_path, monkeypatch, driven):
    _reads, drive = driven
    host, identity, channel, field, refs = _queued(tmp_path, monkeypatch)
    later = field.send_mail("", sender="control-plane", recipient=identity.worker_name, kind="request",
                            subject="Arrived during the wait", body="New.", idempotency_key="later")["message_ref"]

    drive(host, channel)

    assert later
    assert field.pending_worker_mail_count_snapshot(identity.worker_name) == len(refs) + 1, \
        "the skipped read changed no delivery state: the new mail waits for the next receive"


def test_a_rate_limited_agent_with_a_queued_wake_is_still_deferred(tmp_path, monkeypatch, driven):
    _reads, drive = driven
    host, identity, channel, field, _refs = _queued(tmp_path, monkeypatch)
    monkeypatch.setattr(
        relay, "session_with_limit_state",
        lambda listener, **_: {**listener, "limit_state": {"kind": "rate_limited", "resets_at": "2999-01-01T00:00:00Z"}},
    )

    result, pushes = drive(host, channel)

    assert result["wake_deferred"] is True and result["wake_deferred_until"] == "2999-01-01T00:00:00Z"
    assert pushes == []
    assert field.wake_hold(identity.worker_name), "the card still shows the hold (W334)"


def test_mail_delivered_during_the_wait_joins_the_queued_wake_without_a_mailbox_read(tmp_path, monkeypatch, driven):
    """Fix 3b: the applications relay tests assert this coalescing (W448 regression, 05:14Z)."""

    reads, drive = driven
    host, identity, channel, field, refs = _queued(tmp_path, monkeypatch)
    later = field.send_mail("", sender="control-plane", recipient=identity.worker_name, kind="request",
                            subject="Arrived during the wait", body="New.", idempotency_key="later")["message_ref"]

    result, pushes = drive(host, channel)

    assert result["deduplicated"] is True and pushes == []
    assert reads == [], "no full mailbox read"
    subscription = field.worker_listener_session(identity.worker_name)["subscription"]
    assert set(subscription["last_wake_message_refs"]) == {*refs, later}


def test_only_the_inbox_files_the_wake_does_not_name_are_opened(tmp_path, monkeypatch, driven):
    _reads, drive = driven
    host, identity, channel, field, refs = _queued(tmp_path, monkeypatch)
    later = field.send_mail("", sender="control-plane", recipient=identity.worker_name, kind="request",
                            subject="Arrived during the wait", body="New.", idempotency_key="later")["message_ref"]
    opened: list[str] = []
    real_read_json = store_module.read_json

    def counting(path, *args, **kwargs):
        if path.parent.name == "inbox":
            opened.append(path.name)
        return real_read_json(path, *args, **kwargs)

    monkeypatch.setattr(store_module, "read_json", counting)

    assert field.inbox_refs_not_in(identity.worker_name, refs) == [later]
    assert len(opened) == 1, f"{len(refs)} known inbox files were not opened: {opened}"
    assert field.inbox_refs_not_in(identity.worker_name, [*refs, later]) == []


def _drain_without_wake_id(field, worker_name):
    """The worker took its mail at a work boundary, not in the wake's turn (review of #518)."""

    worker = field.read_worker(worker_name)
    root = field._mail_root("", str(worker.get("worker_name") or "")) / "inbox"
    done = root.parent / "processed"
    done.mkdir(parents=True, exist_ok=True)
    for path in root.glob("*.json"):
        path.replace(done / path.name)
    assert field.pending_worker_mail_count_snapshot(worker_name) == 0


def test_a_read_of_another_store_for_the_same_worker_is_not_counted(tmp_path, monkeypatch, driven):
    # W1191: what failed the queued-wake tests under the full suite, made deterministic: while this test drives its
    # own store, a read of another store for the same worker name happens in the process.
    reads, drive = driven
    host, identity, channel, _field, _refs = _queued(tmp_path / "own", monkeypatch)
    other = SharedFieldStore(tmp_path / "elsewhere")

    def foreign_read():
        try:
            other.pending_worker_mail_refs(identity.worker_name, wait=False)
        except Exception:
            pass

    foreign_read()                       # before the drive: the counter isn't scoped yet
    result, _pushes = drive(host, channel)
    foreign_read()                       # after: a read of another store
    assert result["deduplicated"] is True and result["wake_id"] == WAKE
    assert reads == []


def _rate_limited(monkeypatch):
    monkeypatch.setattr(
        relay, "session_with_limit_state",
        lambda listener, **_: {**listener, "limit_state": {"kind": "rate_limited", "resets_at": "2999-01-01T00:00:00Z"}},
    )


def test_a_drained_inbox_under_a_queued_wake_records_no_hold(tmp_path, monkeypatch, driven):
    _reads, drive = driven
    host, identity, channel, field, _refs = _queued(tmp_path, monkeypatch)
    _drain_without_wake_id(field, identity.worker_name)
    subscription = field.worker_listener_session(identity.worker_name)["subscription"]
    assert subscription["wake_delivery_state"] == "queued" and subscription["last_wake_message_refs"]
    _rate_limited(monkeypatch)

    drive(host, channel)

    assert field.wake_hold(identity.worker_name) == {}, "the Card shows no hold for mail that is gone"


def test_a_hold_under_a_queued_wake_counts_the_mailbox(tmp_path, monkeypatch, driven):
    reads, drive = driven
    host, identity, channel, field, refs = _queued(tmp_path, monkeypatch)
    for number in range(4):
        field.send_mail("", sender="control-plane", recipient=identity.worker_name, kind="request",
                        subject=f"Later {number}", body="New.", idempotency_key=f"later-{number}")
    _rate_limited(monkeypatch)

    drive(host, channel)

    assert field.wake_hold(identity.worker_name)["pending"] == len(refs) + 4
    assert len(reads) == 1, "the hold branch reads the mailbox once, not the wake's refs"


@pytest.mark.parametrize(
    ("subscription", "expected"),
    [
        ({"outstanding_wake_id": WAKE, "wake_delivery_state": "queued",
          "wake_ack_deadline_at": "2999-01-01T00:00:00Z", "last_wake_message_refs": ["work:mail:a"]}, ["work:mail:a"]),
        ({"outstanding_wake_id": WAKE, "wake_delivery_state": "queued",
          "wake_ack_deadline_at": "2020-01-01T00:00:00Z", "last_wake_message_refs": ["work:mail:a"]}, None),
        ({"outstanding_wake_id": WAKE, "wake_delivery_state": "queued",
          "wake_ack_deadline_at": "", "last_wake_message_refs": ["work:mail:a"]}, None),
        ({"outstanding_wake_id": WAKE, "wake_delivery_state": "queued",
          "wake_ack_deadline_at": "not-a-time", "last_wake_message_refs": ["work:mail:a"]}, None),
        ({"outstanding_wake_id": WAKE, "wake_delivery_state": "failed",
          "wake_ack_deadline_at": "2999-01-01T00:00:00Z", "last_wake_message_refs": ["work:mail:a"]}, None),
        ({"outstanding_wake_id": WAKE, "wake_delivery_state": "consumed",
          "wake_ack_deadline_at": "2999-01-01T00:00:00Z", "last_wake_message_refs": ["work:mail:a"]}, None),
        ({"outstanding_wake_id": WAKE, "wake_delivery_state": "queued",
          "wake_ack_deadline_at": "2999-01-01T00:00:00Z", "last_wake_message_refs": []}, None),
        ({"wake_delivery_state": "queued", "wake_ack_deadline_at": "2999-01-01T00:00:00Z",
          "last_wake_message_refs": ["work:mail:a"]}, None),
    ],
    ids=["queued-before-deadline", "deadline-passed", "no-deadline", "unreadable-deadline",
         "failed", "consumed", "no-refs", "no-outstanding-wake"],
)
def test_only_a_queued_wake_before_its_deadline_stands_in_for_the_mailbox(subscription, expected):
    assert relay._queued_wake_refs({"state": "attached", "subscription": subscription}) == expected


def test_no_listener_or_subscription_reads_the_mailbox():
    assert relay._queued_wake_refs(None) is None
    assert relay._queued_wake_refs({"state": "attached"}) is None
    assert relay._queued_wake_refs({"subscription": "not-a-mapping"}) is None
