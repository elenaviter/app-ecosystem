"""pb coordinate under a board rate limit names it, with the time, instead of a bare "unknown".

Before, a request waited out its 60 to 90 s deadline while the host relay was
paused, then ended in work_coordinate_relay_unavailable or
work_coordinate_outcome_unknown with no word about load (overload map, gap 4).
"""

from __future__ import annotations

import json
from pathlib import Path

import pytest

from project_board.client import cli
from project_board.client.coordinate_recovery import NOT_SENT_CODES
from project_board.contract.errors import DomainError
from project_board.client.relay_pacing import PACING_FILENAME


class _Queue:
    def __init__(self, *, claimed: bool) -> None:
        self.claimed = claimed
        self.withdrawn: list[str] = []

    def take_response(self, *, worker_name: str, request_id: str):
        return None

    def cancel_pending_if_unclaimed(self, *, worker_name: str, request_id: str):
        if self.claimed:
            return None
        self.withdrawn.append(request_id)
        return {"request_id": request_id}

    def cancel_pending(self, *, worker_name: str, request_id: str):
        return {"request_id": request_id, "claimed_once": self.claimed, "transport_attempts": 2}


def _paused(tmp_path: Path, seconds: float) -> Path:
    import time

    config = tmp_path / "relay.yaml"
    config.write_text("{}", encoding="utf-8")
    (tmp_path / PACING_FILENAME).write_text(json.dumps({"host_quiet_until": time.time() + seconds}), encoding="utf-8")
    return config


def test_an_unclaimed_request_under_a_paused_relay_is_withdrawn_and_named_at_once(tmp_path: Path) -> None:
    queue = _Queue(claimed=False)
    with pytest.raises(DomainError) as caught:
        cli._await_coordinate_response(queue, _paused(tmp_path, 600), worker_name="w", request_id="r1", timeout_seconds=30)
    error = caught.value
    assert error.code == "work_coordinate_rate_limited"
    assert error.status == 429
    assert queue.withdrawn == ["r1"], "withdrawn unclaimed, so nothing is sent later"
    assert error.details["sent"] is False
    assert 590 <= error.details["retry_after_seconds"] <= 600
    assert "Not sent" in str(error) and "Run the same command again after" in str(error)
    assert "work_coordinate_rate_limited" in NOT_SENT_CODES, "the idempotency key is freed"


def test_a_claimed_request_past_its_deadline_says_the_rate_limit_is_the_likely_cause(tmp_path: Path) -> None:
    queue = _Queue(claimed=True)
    with pytest.raises(DomainError) as caught:
        cli._await_coordinate_response(queue, _paused(tmp_path, 600), worker_name="w", request_id="r2", timeout_seconds=1.2)
    error = caught.value
    assert error.code == "work_coordinate_outcome_unknown", "a claimed request may still finish"
    assert "paused by a rate limit until" in str(error)
    assert "read its state before you repeat it" in str(error)
    assert error.details["transport_attempts"] == 2
    assert error.details["retry_after_seconds"] > 0


def test_without_a_pause_the_old_answers_stand(tmp_path: Path) -> None:
    config = tmp_path / "relay.yaml"
    config.write_text("{}", encoding="utf-8")
    with pytest.raises(DomainError) as caught:
        cli._await_coordinate_response(_Queue(claimed=False), config, worker_name="w", request_id="r3", timeout_seconds=1.1)
    assert caught.value.code == "work_coordinate_relay_unavailable"
    with pytest.raises(DomainError) as caught:
        cli._await_coordinate_response(_Queue(claimed=True), config, worker_name="w", request_id="r4", timeout_seconds=1.1)
    assert caught.value.code == "work_coordinate_outcome_unknown"
    assert "rate" not in str(caught.value)
    assert "retry_after_seconds" not in caught.value.details


def test_a_pause_that_ends_before_the_deadline_is_waited_out_not_refused(tmp_path: Path) -> None:
    queue = _Queue(claimed=False)
    with pytest.raises(DomainError) as caught:
        cli._await_coordinate_response(queue, _paused(tmp_path, 1), worker_name="w", request_id="r5", timeout_seconds=1.5)
    assert queue.withdrawn == [], "not withdrawn while the pause ends in time"
    # the pause is over by the deadline, so the old answer stands
    assert caught.value.code == "work_coordinate_relay_unavailable"
