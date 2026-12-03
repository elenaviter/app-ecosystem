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
