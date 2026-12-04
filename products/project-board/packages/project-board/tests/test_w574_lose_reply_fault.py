"""W574: a host operator's one lost reply is settled by the board's receipt.

``pb host relay-fault inject --mode lose-reply`` lets the next keyed mutation
reach the board, discards the board's reply (no late copy is ever written),
and leaves the request to the relay's receipt path: it must be settled by
``operation.receipt.get`` with exactly one mutation send. A channel_open fault
and a lose_reply fault never take each other's step.
"""

from __future__ import annotations

import asyncio
from datetime import datetime, timedelta, timezone

import pytest

from project_board.client import coordinate_queue
from project_board.client.coordinate_queue import CoordinateQueue
from project_board.client.relay_faults import (
    CHANNEL_OPEN_MODE,
    LOSE_REPLY_MODE,
    consume_relay_fault,
    inject_relay_fault,
    pending_relay_faults,
)
from project_board.contract.errors import DomainError
from project_board.contract.operation_outcomes import require_successful_operation_envelope
from relay_helpers import submit_request
from test_connected_degraded_admission import _fixture


def _board_with_a_ledger(client):
    """A board that commits each keyed mutation once and answers its receipt."""

    rows: dict = {}

    async def action(**arguments):
        arguments.setdefault("payload", {})
        client.calls.append(arguments)
        if arguments["action"] == "operation.receipt.get":
            row = rows.get(arguments["payload"]["idempotency_key"])
            body = (
                {"state": "no_record"}
                if row is None
                else {"state": "applied", "outcome": row, "settled_at": "2026-12-03T13:45:00Z"}
            )
            return require_successful_operation_envelope(
                "operation.receipt.get",
                {"ok": True, "operation": "operation.receipt.get", "object": body},
            )
        key = arguments["payload"].get("idempotency_key", "")
        rows.setdefault(key, {"ok": True, "object": {"saved": True}})
        return rows[key]

    client.action_with_transport_identity = action
    return rows


def _mutation_sends(client):
    return [call for call in client.calls if call["action"] != "operation.receipt.get"]


def _receipt_reads(client):
    return [call for call in client.calls if call["action"] == "operation.receipt.get"]


def _serve_twice(supervisor, queue, channel, monkeypatch, *, action, payload):
    async def scenario():
        request = submit_request(queue, channel, action=action, payload=payload)
        supervisor.serve_coordinate_once()
        await asyncio.gather(*supervisor._coordinate_draining.values())
        first = queue.take_response(worker_name=channel.worker_name, request_id=request["request_id"])
        later = datetime.now(timezone.utc) + timedelta(seconds=3)
        monkeypatch.setattr(coordinate_queue, "utc_now", lambda: later.isoformat())
        monkeypatch.setattr(coordinate_queue.time, "time", lambda: later.timestamp())
        supervisor.serve_coordinate_once()
        await asyncio.gather(*supervisor._coordinate_draining.values())
        second = queue.take_response(worker_name=channel.worker_name, request_id=request["request_id"])
        return request, first, second

    return asyncio.run(scenario())


KEYED = {"idempotency_key": "w574-lose-reply-key", "changes": {"title": "Synthetic"}}


def test_a_lost_reply_is_settled_by_the_board_receipt_with_one_send(tmp_path, monkeypatch, caplog):
    host, _identity, channel, supervisor, _session, client = _fixture(tmp_path)
    queue = CoordinateQueue(host.field_root)
    rows = _board_with_a_ledger(client)
    fault = inject_relay_fault(
        supervisor.config_path,
        worker_name=channel.worker_name,
        code="data_bus_outcome_unknown",
        mode=LOSE_REPLY_MODE,
    )

    with caplog.at_level("WARNING", logger="project_board.client.relay"):
        _request, first, second = _serve_twice(
            supervisor, queue, channel, monkeypatch, action="plan.item.update", payload=KEYED,
        )

    assert first is None, "the board's reply was discarded, so no answer reached the queue"
    assert len(rows) == 1, "the board committed exactly once"
    assert len(_mutation_sends(client)) == 1, "zero further mutation sends after the commit"
    assert len(_receipt_reads(client)) == 1, "the outcome was learned from the board's receipt"
    assert second is not None and second["ok"] is True
    assert second["result"]["receipt_read"]["state"] == "applied"
    assert second["result"]["object"] == {"saved": True}
    assert pending_relay_faults(supervisor.config_path) == [], "the fault is one-shot"
    discarded = [r.getMessage() for r in caplog.records if "discarded a reply" in r.getMessage()]
    assert len(discarded) == 1
    assert "code=data_bus_outcome_unknown" in discarded[0]
    assert f"fault_id={fault['fault_id']}" in discarded[0]


@pytest.mark.parametrize(
    ("action", "payload"),
    [
        ("project.plan.item", {"item_key": "W1"}),
        ("plan.item.update", {"changes": {"title": "No key"}}),
    ],
    ids=["declared-read", "keyless-mutation"],
)
def test_a_request_the_receipt_cannot_settle_leaves_the_fault_armed(
    tmp_path, monkeypatch, action, payload,
):
    host, _identity, channel, supervisor, _session, client = _fixture(tmp_path)
    queue = CoordinateQueue(host.field_root)
    _board_with_a_ledger(client)
    inject_relay_fault(
        supervisor.config_path,
        worker_name=channel.worker_name,
        code="data_bus_outcome_unknown",
        mode=LOSE_REPLY_MODE,
    )

    async def scenario():
        request = submit_request(queue, channel, action=action, payload=payload)
        supervisor.serve_coordinate_once()
        await asyncio.gather(*supervisor._coordinate_draining.values())
        return queue.take_response(worker_name=channel.worker_name, request_id=request["request_id"])

    answered = asyncio.run(scenario())

    assert answered is not None and answered["ok"] is True, "its reply is delivered unchanged"
    assert len(_receipt_reads(client)) == 0
    assert [f["mode"] for f in pending_relay_faults(supervisor.config_path)] == [LOSE_REPLY_MODE]


def test_each_mode_is_taken_only_by_its_own_step(tmp_path):
    config = tmp_path / "relay.json"
    inject_relay_fault(config, worker_name="worker-a", code="data_bus_outcome_unknown", mode=LOSE_REPLY_MODE)
    assert consume_relay_fault(config, worker_name="worker-a") is None, "the channel poll leaves it"
    taken = consume_relay_fault(config, worker_name="worker-a", mode=LOSE_REPLY_MODE)
    assert taken is not None and taken["mode"] == LOSE_REPLY_MODE and taken["state"] == "consumed"

    inject_relay_fault(config, worker_name="worker-a", code="state_lock_timeout")
    assert consume_relay_fault(config, worker_name="worker-a", mode=LOSE_REPLY_MODE) is None
    channel_open = consume_relay_fault(config, worker_name="worker-a")
    assert channel_open is not None and channel_open["mode"] == CHANNEL_OPEN_MODE


def test_a_lost_reply_carries_only_the_unknown_outcome_code(tmp_path):
    with pytest.raises(DomainError) as refused:
        inject_relay_fault(
            tmp_path / "relay.json", worker_name="worker-a", code="state_lock_timeout", mode=LOSE_REPLY_MODE,
        )
    assert refused.value.code == "work_relay_fault_mode_code_invalid"
    with pytest.raises(DomainError) as unknown_mode:
        inject_relay_fault(tmp_path / "relay.json", worker_name="worker-a", code="state_lock_timeout", mode="drop")
    assert unknown_mode.value.code == "work_relay_fault_mode_invalid"


def test_a_failing_fault_check_keeps_the_board_answer(tmp_path, monkeypatch, caplog):
    # Review on #1067: the board has already answered, so a local failure of
    # the optional check must not turn that answer into a relay failure.
    from project_board.client import relay

    host, _identity, channel, supervisor, _session, client = _fixture(tmp_path)
    queue = CoordinateQueue(host.field_root)
    rows = _board_with_a_ledger(client)
    inject_relay_fault(
        supervisor.config_path, worker_name=channel.worker_name,
        code="data_bus_outcome_unknown", mode=LOSE_REPLY_MODE,
    )

    def broken(*_args, **_kwargs):
        raise PermissionError("synthetic: fault store unreadable")

    monkeypatch.setattr(relay, "consume_relay_fault_after", broken)

    async def scenario():
        request = submit_request(queue, channel, action="plan.item.update", payload=KEYED)
        supervisor.serve_coordinate_once()
        await asyncio.gather(*supervisor._coordinate_draining.values())
        return queue.take_response(worker_name=channel.worker_name, request_id=request["request_id"])

    with caplog.at_level("WARNING", logger="project_board.client.relay"):
        answered = asyncio.run(scenario())

    assert answered is not None and answered["ok"] is True, "the board's answer is delivered"
    assert answered["result"]["object"] == {"saved": True}
    assert len(rows) == 1 and len(_mutation_sends(client)) == 1 and len(_receipt_reads(client)) == 0
    failed = [r.getMessage() for r in caplog.records if "lose-reply check failed" in r.getMessage()]
    assert len(failed) == 1 and "code=work_relay_fault_check_failed" in failed[0]
    assert "error=PermissionError" in failed[0]


def test_with_no_fault_armed_the_fault_store_is_not_touched(tmp_path, monkeypatch):
    from project_board.client import relay

    host, _identity, channel, supervisor, _session, client = _fixture(tmp_path)
    queue = CoordinateQueue(host.field_root)
    _board_with_a_ledger(client)
    touched: list = []
    monkeypatch.setattr(relay, "consume_relay_fault_after", lambda *a, **k: touched.append(k) or None)

    async def scenario():
        request = submit_request(queue, channel, action="plan.item.update", payload=KEYED)
        supervisor.serve_coordinate_once()
        await asyncio.gather(*supervisor._coordinate_draining.values())
        return queue.take_response(worker_name=channel.worker_name, request_id=request["request_id"])

    answered = asyncio.run(scenario())

    assert answered is not None and answered["ok"] is True
    assert touched == [], "the unarmed path takes no fault-store lock"


def test_a_cancelled_drain_after_the_fault_is_taken_still_settles_by_receipt(tmp_path, monkeypatch):
    # Review on #1067: a cancellation between taking the one-shot fault and
    # recording the unknown outcome let the reclaimed request be sent again.
    # Taking the fault and deferring the request are now one store-thread call
    # that the cancellation waits for.
    import threading

    from project_board.client import relay
    from project_board.client.coordinate_queue import COORDINATE_LEASE_SECONDS

    host, _identity, channel, supervisor, _session, client = _fixture(tmp_path)
    queue = CoordinateQueue(host.field_root)
    rows = _board_with_a_ledger(client)
    inject_relay_fault(
        supervisor.config_path, worker_name=channel.worker_name,
        code="data_bus_outcome_unknown", mode=LOSE_REPLY_MODE,
    )
    taken = threading.Event()
    release = threading.Event()
    real_consume = relay.consume_relay_fault_after

    def paused_consume(*args, **kwargs):
        fault = real_consume(*args, **kwargs)
        taken.set()
        release.wait(timeout=10)
        return fault

    monkeypatch.setattr(relay, "consume_relay_fault_after", paused_consume)

    async def scenario():
        request = submit_request(queue, channel, action="plan.item.update", payload=KEYED)
        supervisor.serve_coordinate_once()
        tasks = list(supervisor._coordinate_draining.values())
        for _ in range(500):
            if taken.is_set():
                break
            await asyncio.sleep(0.01)
        assert taken.is_set(), "the drain reached the fault"
        for task in tasks:
            task.cancel()
        release.set()
        await asyncio.gather(*tasks, return_exceptions=True)
        first = queue.take_response(worker_name=channel.worker_name, request_id=request["request_id"])
        later = datetime.now(timezone.utc) + timedelta(seconds=COORDINATE_LEASE_SECONDS + 5)
        monkeypatch.setattr(coordinate_queue, "utc_now", lambda: later.isoformat())
        monkeypatch.setattr(coordinate_queue.time, "time", lambda: later.timestamp())
        supervisor.serve_coordinate_once()
        await asyncio.gather(*supervisor._coordinate_draining.values())
        second = queue.take_response(worker_name=channel.worker_name, request_id=request["request_id"])
        return first, second

    first, second = asyncio.run(scenario())

    assert first is None
    assert len(rows) == 1
    assert len(_mutation_sends(client)) == 1, "the reclaimed request is never sent again"
    assert len(_receipt_reads(client)) == 1
    assert second is not None and second["ok"] is True
    assert second["result"]["receipt_read"]["state"] == "applied"


def test_a_replaced_lease_leaves_the_fault_armed(tmp_path, monkeypatch):
    # Review on #1067 (8f03e6bd): the old check accepted any copy of the
    # request. The deferral now checks this exact lease under the queue lock
    # before the fault record is touched.
    from project_board.client import relay
    from project_board.client.coordinate_queue import COORDINATE_LEASE_LOST, COORDINATE_LEASE_SECONDS

    host, _identity, channel, supervisor, _session, _client = _fixture(tmp_path)
    queue = CoordinateQueue(host.field_root)
    submit_request(queue, channel, action="plan.item.update", payload=KEYED)
    [old] = queue.claim(worker_name=channel.worker_name)
    later = datetime.now(timezone.utc) + timedelta(seconds=COORDINATE_LEASE_SECONDS + 5)
    monkeypatch.setattr(coordinate_queue, "utc_now", lambda: later.isoformat())
    monkeypatch.setattr(coordinate_queue.time, "time", lambda: later.timestamp())
    [current] = queue.claim(worker_name=channel.worker_name)
    assert current["request_id"] == old["request_id"]
    assert current.get("lease_id") != old.get("lease_id"), "the request was reclaimed under a new lease"
    inject_relay_fault(
        supervisor.config_path, worker_name=channel.worker_name,
        code="data_bus_outcome_unknown", mode=LOSE_REPLY_MODE,
    )

    with pytest.raises(DomainError) as lost:
        relay._complete_or_drop_reply(
            queue, old, {"ok": True, "object": {"saved": True}}, supervisor.config_path, channel.worker_name,
        )

    assert lost.value.code == COORDINATE_LEASE_LOST
    assert [f["mode"] for f in pending_relay_faults(supervisor.config_path)] == [LOSE_REPLY_MODE]


def test_a_failed_deferral_under_cancellation_keeps_the_fault_and_delivers_the_answer(tmp_path, monkeypatch):
    # Review on #1067 (8f03e6bd): with the defer write failing while the
    # drain was cancelled, the fault was gone and the reclaimed request was
    # sent again. The fault is now removed only after the deferral is
    # durable; a failed deferral keeps it armed and completes the answer in
    # the same store-thread call.
    import threading

    from project_board.client.coordinate_queue import COORDINATE_LEASE_SECONDS

    host, _identity, channel, supervisor, _session, client = _fixture(tmp_path)
    queue = CoordinateQueue(host.field_root)
    rows = _board_with_a_ledger(client)
    inject_relay_fault(
        supervisor.config_path, worker_name=channel.worker_name,
        code="data_bus_outcome_unknown", mode=LOSE_REPLY_MODE,
    )
    reached = threading.Event()
    release = threading.Event()

    def failing_defer(self, request, *, error):
        reached.set()
        release.wait(timeout=10)
        raise PermissionError("synthetic: queue write refused")

    monkeypatch.setattr(CoordinateQueue, "defer_after_unknown", failing_defer)

    async def scenario():
        request = submit_request(queue, channel, action="plan.item.update", payload=KEYED)
        supervisor.serve_coordinate_once()
        tasks = list(supervisor._coordinate_draining.values())
        for _ in range(500):
            if reached.is_set():
                break
            await asyncio.sleep(0.01)
        assert reached.is_set(), "the drain reached the deferral"
        for task in tasks:
            task.cancel()
        release.set()
        await asyncio.gather(*tasks, return_exceptions=True)
        first = queue.take_response(worker_name=channel.worker_name, request_id=request["request_id"])
        later = datetime.now(timezone.utc) + timedelta(seconds=COORDINATE_LEASE_SECONDS + 5)
        monkeypatch.setattr(coordinate_queue, "utc_now", lambda: later.isoformat())
        monkeypatch.setattr(coordinate_queue.time, "time", lambda: later.timestamp())
        supervisor.serve_coordinate_once()
        await asyncio.gather(*supervisor._coordinate_draining.values())
        return first

    first = asyncio.run(scenario())

    assert first is not None and first["ok"] is True, "the board's answer was completed in the same step"
    assert len(rows) == 1
    assert len(_mutation_sends(client)) == 1, "the request is never sent again"
    assert len(_receipt_reads(client)) == 0
    assert [f["mode"] for f in pending_relay_faults(supervisor.config_path)] == [LOSE_REPLY_MODE]


def test_a_failed_record_removal_never_lets_one_fault_drop_a_second_reply(tmp_path, monkeypatch, caplog):
    # Review on #1067 (39ea9abb): with removal of the fault file failing once,
    # one fault id discarded the replies of two keyed mutations, and the first
    # discard logged no fault id. The record is now retired as "spent" before
    # its effect, so it is inert even when its removal fails.
    import pathlib

    host, _identity, channel, supervisor, _session, client = _fixture(tmp_path)
    queue = CoordinateQueue(host.field_root)
    rows = _board_with_a_ledger(client)
    fault = inject_relay_fault(
        supervisor.config_path, worker_name=channel.worker_name,
        code="data_bus_outcome_unknown", mode=LOSE_REPLY_MODE,
    )
    real_unlink = pathlib.Path.unlink
    failures = []

    def unlink_failing_once(self, *args, **kwargs):
        if self.parent.name == "relay-faults" and self.suffix == ".json" and not failures:
            failures.append(str(self))
            raise PermissionError("synthetic: cannot remove the fault record")
        return real_unlink(self, *args, **kwargs)

    monkeypatch.setattr(pathlib.Path, "unlink", unlink_failing_once)
    second_key = {"idempotency_key": "w574-lose-reply-second", "changes": {"title": "Second"}}

    async def scenario():
        one = submit_request(queue, channel, action="plan.item.update", payload=KEYED)
        supervisor.serve_coordinate_once()
        await asyncio.gather(*supervisor._coordinate_draining.values())
        first = queue.take_response(worker_name=channel.worker_name, request_id=one["request_id"])
        later = datetime.now(timezone.utc) + timedelta(seconds=3)
        monkeypatch.setattr(coordinate_queue, "utc_now", lambda: later.isoformat())
        monkeypatch.setattr(coordinate_queue.time, "time", lambda: later.timestamp())
        supervisor.serve_coordinate_once()
        await asyncio.gather(*supervisor._coordinate_draining.values())
        settled = queue.take_response(worker_name=channel.worker_name, request_id=one["request_id"])
        two = submit_request(queue, channel, action="plan.item.update", payload=second_key)
        supervisor.serve_coordinate_once()
        await asyncio.gather(*supervisor._coordinate_draining.values())
        answered = queue.take_response(worker_name=channel.worker_name, request_id=two["request_id"])
        return first, settled, answered

    with caplog.at_level("WARNING", logger="project_board.client.relay"):
        first, settled, answered = asyncio.run(scenario())

    assert failures, "the removal failed once"
    assert first is None
    assert settled is not None and settled["result"]["receipt_read"]["state"] == "applied"
    assert answered is not None and answered["ok"] is True, "the second request gets its original answer"
    assert "receipt_read" not in answered["result"]
    assert len(rows) == 2 and len(_mutation_sends(client)) == 2
    reads = _receipt_reads(client)
    assert [r["payload"]["idempotency_key"] for r in reads] == [KEYED["idempotency_key"]]
    discarded = [r.getMessage() for r in caplog.records if "discarded a reply" in r.getMessage()]
    assert len(discarded) == 1, "one fault discards one reply"
    assert f"fault_id={fault['fault_id']}" in discarded[0]
    assert pending_relay_faults(supervisor.config_path) == []


def _two_keyed_mutations(supervisor, queue, channel, monkeypatch, *, retry_after=3):
    second_key = {"idempotency_key": "w574-lose-reply-second", "changes": {"title": "Second"}}

    async def scenario():
        one = submit_request(queue, channel, action="plan.item.update", payload=KEYED)
        supervisor.serve_coordinate_once()
        await asyncio.gather(*supervisor._coordinate_draining.values())
        first = queue.take_response(worker_name=channel.worker_name, request_id=one["request_id"])
        later = datetime.now(timezone.utc) + timedelta(seconds=retry_after)
        monkeypatch.setattr(coordinate_queue, "utc_now", lambda: later.isoformat())
        monkeypatch.setattr(coordinate_queue.time, "time", lambda: later.timestamp())
        supervisor.serve_coordinate_once()
        await asyncio.gather(*supervisor._coordinate_draining.values())
        settled = queue.take_response(worker_name=channel.worker_name, request_id=one["request_id"])
        two = submit_request(queue, channel, action="plan.item.update", payload=second_key)
        supervisor.serve_coordinate_once()
        await asyncio.gather(*supervisor._coordinate_draining.values())
        answered = queue.take_response(worker_name=channel.worker_name, request_id=two["request_id"])
        return first, settled, answered

    return asyncio.run(scenario())


def _assert_one_fault_one_reply(fault, client, rows, caplog, first, settled, answered, supervisor):
    assert first is None
    assert settled is not None and settled["result"]["receipt_read"]["state"] == "applied"
    assert answered is not None and answered["ok"] is True, "the second request gets its original answer"
    assert "receipt_read" not in answered["result"]
    assert len(rows) == 2 and len(_mutation_sends(client)) == 2
    assert [r["payload"]["idempotency_key"] for r in _receipt_reads(client)] == [KEYED["idempotency_key"]]
    discarded = [r.getMessage() for r in caplog.records if "discarded a reply" in r.getMessage()]
    assert len(discarded) == 1, "one fault discards one reply"
    assert f"fault_id={fault['fault_id']}" in discarded[0]
    assert pending_relay_faults(supervisor.config_path) == []


def test_a_queue_step_failing_after_the_durable_deferral_keeps_the_fault_spent(tmp_path, monkeypatch, caplog):
    # Review on #1067 (56c2d7df): the pending row's timestamp update failed
    # after the unknown outcome was already durable; the deferral raised and
    # the fault was re-armed, so it dropped a second reply. The queue now
    # treats that step as best effort (the row's not_before still applies).
    host, _identity, channel, supervisor, _session, client = _fixture(tmp_path)
    queue = CoordinateQueue(host.field_root)
    rows = _board_with_a_ledger(client)
    fault = inject_relay_fault(
        supervisor.config_path, worker_name=channel.worker_name,
        code="data_bus_outcome_unknown", mode=LOSE_REPLY_MODE,
    )
    real_utime = coordinate_queue.os.utime
    failures = []

    def utime_failing_once_on_pending(path, *args, **kwargs):
        if "pending" in str(path) and not failures:
            failures.append(str(path))
            raise PermissionError("synthetic: cannot set the pending row's time")
        return real_utime(path, *args, **kwargs)

    monkeypatch.setattr(coordinate_queue.os, "utime", utime_failing_once_on_pending)

    with caplog.at_level("WARNING"):
        first, settled, answered = _two_keyed_mutations(supervisor, queue, channel, monkeypatch)

    assert failures, "the timestamp update failed once"
    _assert_one_fault_one_reply(fault, client, rows, caplog, first, settled, answered, supervisor)


def test_a_deferral_that_raises_after_it_was_recorded_keeps_the_fault_spent(tmp_path, monkeypatch, caplog):
    # The relay side of the same rule: whatever step fails after the unknown
    # outcome is recorded under this fault's id, the fault stays spent.
    host, _identity, channel, supervisor, _session, client = _fixture(tmp_path)
    queue = CoordinateQueue(host.field_root)
    rows = _board_with_a_ledger(client)
    fault = inject_relay_fault(
        supervisor.config_path, worker_name=channel.worker_name,
        code="data_bus_outcome_unknown", mode=LOSE_REPLY_MODE,
    )
    real_defer = CoordinateQueue.defer_after_unknown
    raised = []

    def defer_then_fail_once(self, request, *, error):
        row = real_defer(self, request, error=error)
        if not raised:
            raised.append(row["request_id"])
            raise PermissionError("synthetic: a step after the durable deferral failed")
        return row

    monkeypatch.setattr(CoordinateQueue, "defer_after_unknown", defer_then_fail_once)

    with caplog.at_level("WARNING"):
        first, settled, answered = _two_keyed_mutations(supervisor, queue, channel, monkeypatch)

    assert raised, "the deferral raised after it was recorded"
    _assert_one_fault_one_reply(fault, client, rows, caplog, first, settled, answered, supervisor)


def test_a_deferral_committed_in_the_leased_row_keeps_the_fault_spent(tmp_path, monkeypatch, caplog):
    # Review on #1067 (ad9dde3e): the unknown outcome is committed once the
    # leased row holds it. Publishing it as pending failed, the decision was
    # read only from pending, and the fault was re-armed for a second reply.
    # Now a failed publication is logged; the lease reclaimer recovers the
    # leased row with its evidence and the request settles by receipt.
    from project_board.client.coordinate_queue import COORDINATE_LEASE_SECONDS

    host, _identity, channel, supervisor, _session, client = _fixture(tmp_path)
    queue = CoordinateQueue(host.field_root)
    rows = _board_with_a_ledger(client)
    fault = inject_relay_fault(
        supervisor.config_path, worker_name=channel.worker_name,
        code="data_bus_outcome_unknown", mode=LOSE_REPLY_MODE,
    )
    real_replace = coordinate_queue.os.replace
    failures = []

    def replace_failing_once_into_pending(src, dst, *args, **kwargs):
        if "pending" in str(dst) and "leased" in str(src) and not failures:
            failures.append(str(dst))
            raise PermissionError("synthetic: cannot publish the deferred row")
        return real_replace(src, dst, *args, **kwargs)

    monkeypatch.setattr(coordinate_queue.os, "replace", replace_failing_once_into_pending)

    with caplog.at_level("WARNING"):
        first, settled, answered = _two_keyed_mutations(
            supervisor, queue, channel, monkeypatch, retry_after=COORDINATE_LEASE_SECONDS + 5,
        )

    assert failures, "publishing the deferred row failed once"
    _assert_one_fault_one_reply(fault, client, rows, caplog, first, settled, answered, supervisor)


def test_unreadable_deferral_evidence_keeps_the_fault_spent_and_delivers_the_answer(tmp_path, monkeypatch, caplog):
    # Unreadable evidence is not confirmed absence: the fault is not re-armed,
    # and with no recorded deferral the board's answer is completed, once.
    host, _identity, channel, supervisor, _session, client = _fixture(tmp_path)
    queue = CoordinateQueue(host.field_root)
    rows = _board_with_a_ledger(client)
    inject_relay_fault(
        supervisor.config_path, worker_name=channel.worker_name,
        code="data_bus_outcome_unknown", mode=LOSE_REPLY_MODE,
    )

    def defer_refused(self, request, *, error):
        raise PermissionError("synthetic: the deferral could not be written")

    def evidence_unreadable(self, request):
        raise PermissionError("synthetic: the queue rows cannot be read")

    monkeypatch.setattr(CoordinateQueue, "defer_after_unknown", defer_refused)
    monkeypatch.setattr(CoordinateQueue, "recorded_unknown", evidence_unreadable)

    async def scenario():
        request = submit_request(queue, channel, action="plan.item.update", payload=KEYED)
        supervisor.serve_coordinate_once()
        await asyncio.gather(*supervisor._coordinate_draining.values())
        return queue.take_response(worker_name=channel.worker_name, request_id=request["request_id"])

    with caplog.at_level("WARNING", logger="project_board.client.relay"):
        answered = asyncio.run(scenario())

    assert answered is not None and answered["ok"] is True, "the board's answer is delivered"
    assert len(rows) == 1 and len(_mutation_sends(client)) == 1 and len(_receipt_reads(client)) == 0
    assert pending_relay_faults(supervisor.config_path) == [], "unreadable evidence does not re-arm the fault"
    assert not [r for r in caplog.records if "discarded a reply" in r.getMessage()]
    assert [r for r in caplog.records if "could not read whether a deferral was recorded" in r.getMessage()]
