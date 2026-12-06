"""The relay logs why it stops a channel and why it parks a Card, and recovers a gateway "not active" by itself (W1140).

4 Dec 2026, about 12:31Z: dev-main's relay stopped the coordinator's channel with a clean "stopping" and no cause, and
afterwards ``pb status`` showed ``delegated_card_expired`` while Connection Hub had expired nothing. The parked channel
was retried only every thirty minutes, so it looked permanent; the coordinator's ``--replace-card`` then broke the Card.

The operator, 2 Dec 2026, about 20:46Z: "all muyst be always logged. wr cannot have non logged scenarios."
"""

from __future__ import annotations

import ast
import asyncio
import inspect
import logging
import time
from contextlib import asynccontextmanager

import pytest

from project_board.client import host_config, relay, relay_pacing
from project_board.contract.errors import DomainError

from relay_helpers import StableClient, make_host
from test_reauthorization_signal import _cycle, _refusing_supervisor


def _parked_lines(caplog) -> list[str]:
    return [r.getMessage() for r in caplog.records if "event=parked" in r.getMessage()]


@pytest.mark.parametrize("code", ["delegated_card_expired", "delegated_card_not_active"])
def test_a_gateway_card_not_active_parks_with_its_cause_logged_and_rechecks_within_a_minute(tmp_path, caplog, code):
    host, identity, _channel = make_host(tmp_path)
    caplog.set_level(logging.INFO, logger=relay.logger.name)
    before = time.time()

    _cycle(_refusing_supervisor(host, DomainError(code, "Synthetic: the gateway says the Card is not active.",
                                                  status=403)))

    assert host_config.HostRelayConfig.load(host.path).worker(identity).state == "pending_authorization"
    refusal = relay_pacing.channel_pending_refusal(host.path, identity.worker_name)
    assert refusal["permanent"] is True and refusal["credential"] is False and refusal["reason"] == code
    pacing = relay_pacing.RelayPacing(host.path.parent / relay_pacing.PACING_FILENAME)
    next_at = pacing._state["channels"][identity.worker_name]["next_at"]
    assert next_at - before <= relay.CARD_STATUS_RECHECK_SECONDS + 5, "a gateway verdict waits a minute, not thirty"
    assert "no new authorization" in pacing.snapshot()["pending"][identity.worker_name]["retry"]
    (line,) = _parked_lines(caplog)
    assert f"cause={code}" in line and "retry=card_status_recheck_60s" in line
    assert f"worker_name={identity.worker_name}" in line


def test_a_revoked_card_still_waits_for_authorization_and_says_so(tmp_path, caplog):
    host, identity, _channel = make_host(tmp_path)
    caplog.set_level(logging.INFO, logger=relay.logger.name)

    _cycle(_refusing_supervisor(host, DomainError("delegated_card_revoked", "Synthetic: revoked.", status=401)))

    refusal = relay_pacing.channel_pending_refusal(host.path, identity.worker_name)
    assert refusal["credential"] is True
    (line,) = _parked_lines(caplog)
    assert "cause=delegated_card_revoked" in line and "retry=after_authorize" in line


def test_a_parked_channel_is_tried_again_with_the_same_card_after_the_minute(tmp_path, caplog):
    host, identity, _channel = make_host(tmp_path)
    caplog.set_level(logging.INFO, logger=relay.logger.name)
    _cycle(_refusing_supervisor(host, DomainError("delegated_card_expired", "Synthetic outage verdict.", status=403)))
    profile_before = sorted(p.read_bytes() for p in host.path.parent.rglob("*profile*") if p.is_file())

    # The minute passes; nobody runs pb worker authorize.
    pacing = relay_pacing.RelayPacing(host.path.parent / relay_pacing.PACING_FILENAME)
    pacing._state["channels"][identity.worker_name]["next_at"] = time.time() - 1
    pacing._save()
    opens: list[str] = []
    second = _refusing_supervisor(host, DomainError("delegated_card_expired", "Still the outage.", status=403))
    connector = second.connector

    @asynccontextmanager
    async def counting(host_config_, channel, *, replacement_epoch):
        opens.append(channel.worker_name)
        async with connector(host_config_, channel, replacement_epoch=replacement_epoch) as client:
            yield client

    second.connector = counting
    _cycle(second)

    assert opens == [identity.worker_name], "the parked channel was tried again by itself"
    assert sorted(p.read_bytes() for p in host.path.parent.rglob("*profile*") if p.is_file()) == profile_before
    (line,) = [r.getMessage() for r in caplog.records if "event=still_pending" in r.getMessage()]
    assert "cause=delegated_card_expired" in line and "retry=card_status_recheck_60s" in line


def test_a_parked_channel_the_gateway_accepts_again_is_active_and_says_what_it_recovered_from(tmp_path, caplog):
    host, identity, channel = make_host(tmp_path)
    caplog.set_level(logging.INFO, logger=relay.logger.name)
    supervisor = _refusing_supervisor(host, DomainError("delegated_card_expired", "Synthetic outage.", status=403))
    _cycle(supervisor)
    channel = host_config.HostRelayConfig.load(host.path).worker(identity)

    async def no_notify(*_args, **_kwargs):
        return {"delivered": False, "state": "skipped"}

    supervisor._notify_session = no_notify
    try:
        outcome = asyncio.run(supervisor._finish_pending_turn(
            host_config.HostRelayConfig.load(host.path), channel, "same-card", {"worker_name": channel.worker_name}))
    finally:
        supervisor._store_executors.shutdown()

    assert outcome["promoted"] == 1
    assert host_config.HostRelayConfig.load(host.path).worker(identity).state == "active"
    (line,) = [r.getMessage() for r in caplog.records if "event=activated" in r.getMessage()]
    assert "recovered_from=delegated_card_expired" in line


def test_every_stop_logs_its_reason_and_detail(tmp_path, caplog):
    from test_relay_coordinate_beside_cycle import _bound_session

    host, _identity, channel = make_host(tmp_path)
    supervisor = relay.ProblemBoardRelaySupervisor(config_path=host.path, connector=None)
    supervisor._sessions[channel.worker_name] = _bound_session(host, channel, supervisor, StableClient())
    caplog.set_level(logging.INFO, logger=relay.logger.name)
    try:
        asyncio.run(supervisor._drop_session(channel.worker_name, reason="turn_failed",
                                             detail="delegated_card_expired"))
    finally:
        supervisor._store_executors.shutdown()

    (line,) = [r.getMessage() for r in caplog.records if "event=stopping" in r.getMessage()]
    assert "reason=turn_failed" in line and "detail=delegated_card_expired" in line


def test_every_relay_caller_names_why_it_stops_a_channel():
    tree = ast.parse(inspect.getsource(relay))
    unnamed = []
    for node in ast.walk(tree):
        if isinstance(node, ast.Call) and isinstance(node.func, ast.Attribute) and node.func.attr in {
            "_drop_session", "_bounded_drop_session",
        }:
            reason = next((k.value for k in node.keywords if k.arg == "reason"), None)
            if reason is None:
                unnamed.append(node.lineno)
    assert unnamed == [], f"relay.py stops a channel without a reason at lines {unnamed}"


def test_a_cause_is_logged_as_a_code_never_free_text():
    assert relay._stop_code("Delegated Card Expired: token=abc def") == "delegated_card_expired:_token_abc_def"
    assert relay._stop_code("") == ""
    assert len(relay._stop_code("x" * 500)) == 96


def test_a_short_recheck_never_exceeds_the_cap_and_a_plain_permanent_keeps_thirty_minutes(tmp_path):
    now = 1_000_000.0
    pacing = relay_pacing.RelayPacing(tmp_path / relay_pacing.PACING_FILENAME, clock=lambda: now)
    pacing.record_pending_refusal("a", fingerprint="f", permanent=True, reason="delegated_card_expired",
                                  retry_after_seconds=60.0)
    pacing.record_pending_refusal("b", fingerprint="f", permanent=True, reason="delegated_card_not_found")
    pacing.record_pending_refusal("c", fingerprint="f", permanent=True, reason="x", retry_after_seconds=99_999.0)
    assert pacing._state["channels"]["a"]["next_at"] == now + 60.0
    assert pacing._state["channels"]["b"]["next_at"] == now + relay_pacing.CHANNEL_BACKOFF_CAP_SECONDS
    assert pacing._state["channels"]["c"]["next_at"] == now + relay_pacing.CHANNEL_BACKOFF_CAP_SECONDS


def test_the_data_bus_socket_token_expiry_is_a_reconnect_never_a_parked_card(tmp_path):
    """KDCube W115 (4 Dec 2026, from 12:20Z): the Data Bus answered ``delegated_card_expired`` for active Cards.

    It checks the expiry of the access token the socket connected with (``data_bus_scope.expires_at``), so a
    long-lived socket is refused once that token lapses. The relay reconnects with a fresh token instead.
    """

    from app_foundation.data_bus import DataBusIngressRejected

    from project_board.client.authorization import authorization_observation
    from test_w448_transport_evidence import _domain_error

    error = _domain_error(DataBusIngressRejected(
        "data_bus_ingress_rejected", "delegated Card is expired",
        details={"error_type": "delegated_card_expired", "status": 401}))

    assert error.code == "work_relay_card_session_expired"
    observation = authorization_observation(error)
    assert observation["terminal_channel"] is False and observation["action"] == "retry"
    host, _identity, _channel = make_host(tmp_path)
    supervisor = relay.ProblemBoardRelaySupervisor(config_path=host.path, connector=None)
    try:
        assert supervisor._is_retryable(error)
    finally:
        supervisor._store_executors.shutdown()


def test_an_active_card_refused_by_the_socket_expiry_is_never_parked(tmp_path, caplog):
    host, identity, _channel = make_host(tmp_path)
    caplog.set_level(logging.INFO, logger=relay.logger.name)

    _cycle(_refusing_supervisor(host, DomainError("work_relay_card_session_expired", "Synthetic socket expiry.",
                                                  status=401)))

    assert host_config.HostRelayConfig.load(host.path).worker(identity).state == "active"
    assert _parked_lines(caplog) == []
