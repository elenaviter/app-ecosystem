"""W1140: a Data Bus session is renewed before the bearer it was admitted with lapses.

Origin (4 and 5 Dec 2026): the gateway stores the delegated bearer's expiry
when a socket connects and refuses every publish after it, naming it
``delegated_card_expired`` although the Card is active. A relay restart
reconnects every socket in the same second, so about one bearer lifetime later
every agent's channel was parked until someone ran an authorize by hand.

The gateway here is a real Socket.IO server that behaves that way, with a
lifetime of seconds instead of an hour.
"""

from __future__ import annotations

import asyncio
import logging
import socket
import time
from contextlib import asynccontextmanager
from typing import Any

import pytest
import socketio
import uvicorn

from app_foundation.data_bus import (
    DataBusClientError,
    DataBusIngressRejected,
    DelegatedCardCredential,
    FederatedDataBusClient,
    HandshakeAttempt,
)

LIFETIME = 2.0


class _Gateway:
    """Admits a socket with a bearer and refuses its publishes once that bearer's time has passed."""

    def __init__(self) -> None:
        self.sio = socketio.AsyncServer(async_mode="asgi")
        # bearer -> when it lapses (epoch seconds), as the token endpoint minted it.
        self.minted: dict[str, float] = {}
        self.admitted: dict[str, float] = {}
        self.admitted_bearers: list[str] = []
        self.refused: list[str] = []

        @self.sio.event
        async def connect(sid: str, environ: dict[str, Any], auth: Any) -> bool:
            bearer = str((auth or {}).get("delegated_bearer_token") or "")
            expiry = self.minted.get(bearer, 0.0)
            if expiry <= time.time():
                raise socketio.exceptions.ConnectionRefusedError(
                    {"error_type": "delegated_card_expired", "status": 401, "message": "expired"}
                )
            self.admitted[sid] = expiry
            self.admitted_bearers.append(bearer)
            return True

        @self.sio.on("data_bus.publish")
        async def publish(sid: str, data: dict[str, Any]) -> Any:
            message_id = data["messages"][0]["message_id"]
            if self.admitted.get(sid, 0.0) <= time.time():
                self.refused.append(message_id)
                return {
                    "status": "rejected",
                    "accepted": [],
                    "rejected": [{
                        "message_id": message_id,
                        "error": "delegated Card is expired",
                        "error_type": "delegated_card_expired",
                        "status": 401,
                    }],
                }
            # The outcome follows the acknowledgement, as the board's would.
            await self.sio.emit(
                "chat_service",
                {"type": "kdcube.data_bus.result", "data": {"message_id": message_id, "data": {"ok": True}}},
                to=sid,
            )
            return {"status": "accepted", "accepted": [{"message_id": message_id}]}


@asynccontextmanager
async def _gateway():
    gateway = _Gateway()
    listener = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
    listener.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
    listener.bind(("127.0.0.1", 0))
    listener.listen(16)
    port = listener.getsockname()[1]
    server = uvicorn.Server(
        uvicorn.Config(socketio.ASGIApp(gateway.sio), host="127.0.0.1", port=port,
                       lifespan="off", log_level="critical")
    )
    task = asyncio.create_task(server.serve(sockets=[listener]))
    while not server.started:
        if task.done():
            await task
        await asyncio.sleep(0.01)
    try:
        yield f"http://127.0.0.1:{port}", gateway
    finally:
        server.should_exit = True
        await task


class _TokenEndpoint:
    """Mints bearers the gateway knows, each living ``LIFETIME`` seconds, unless told it cannot."""

    def __init__(self, gateway: _Gateway) -> None:
        self.gateway = gateway
        self.count = 0
        self.down = False
        self.current = self.mint()

    def mint(self) -> tuple[str, float]:
        self.count += 1
        bearer, expiry = f"bearer-{self.count}", time.time() + LIFETIME
        self.gateway.minted[bearer] = expiry
        self.current = (bearer, expiry)
        return self.current


def _card(bearer: str, expiry: float, *, with_time: bool = True) -> DelegatedCardCredential:
    return DelegatedCardCredential(
        tenant="demo-tenant",
        project="demo-project",
        bundle_id="problem-board@1-0",
        resource="problem-board-card",
        bearer_token=bearer,
        session_expires_at=int(expiry) if with_time else 0,
    )


async def _client(url: str, tokens: _TokenEndpoint, *, with_time: bool = True,
                  asked: list[HandshakeAttempt] | None = None) -> FederatedDataBusClient:
    async def source(attempt: HandshakeAttempt) -> DelegatedCardCredential:
        if asked is not None:
            asked.append(attempt)
        if attempt.renewal and not tokens.down:
            bearer, expiry = tokens.mint()
        else:
            bearer, expiry = tokens.current
        return _card(bearer, expiry, with_time=with_time)

    bearer, expiry = tokens.current
    client = FederatedDataBusClient(
        platform_url=url,
        credential=_card(bearer, expiry, with_time=with_time),
        credential_source=source,
        ingress_timeout_seconds=1.0,
        outcome_timeout_seconds=2.0,
        namespace_admission_timeout_seconds=2.0,
        session_renewal_margin_seconds=0.8,
    )
    client._reconnect_delay_seconds = 0.01
    client._session_renewal_min_seconds = 0.2
    await client.connect()
    return client


async def _publish(client: FederatedDataBusClient, index: int) -> Any:
    return await client.request(
        subject="problem_board.command.v1",
        object_ref="work:worker-stream:abc",
        payload={},
        idempotency_key=f"key-{index}",
        message_id=f"message-{index}",
    )


async def _keep_publishing(client: FederatedDataBusClient, seconds: float) -> tuple[int, list[str]]:
    """Publish every 0.1 s for ``seconds``, waiting out a renewal's reconnect as the relay does."""

    sent, refusals = 0, []
    deadline = time.monotonic() + seconds
    while time.monotonic() < deadline:
        if not await client.wait_until_connected(3.0):
            raise AssertionError("the socket did not come back")
        try:
            await _publish(client, sent)
        except DataBusIngressRejected as error:
            refusals.append(str(error.details.get("error_type") or ""))
        except DataBusClientError:
            pass  # sent in the moment a renewal replaced the transport; the relay retries such a request
        sent += 1
        await asyncio.sleep(0.1)
    return sent, refusals


@pytest.mark.asyncio
async def test_a_session_is_renewed_before_its_bearer_lapses_and_never_refused(caplog) -> None:
    async with _gateway() as (url, gateway):
        tokens = _TokenEndpoint(gateway)
        asked: list[HandshakeAttempt] = []
        with caplog.at_level(logging.INFO, logger="app_foundation.data_bus.client"):
            client = await _client(url, tokens, asked=asked)
            # Three bearer lifetimes: without renewal the first refusal comes after one.
            sent, refusals = await _keep_publishing(client, LIFETIME * 3)
            await client.close()

    assert refusals == []
    assert sent > 30
    # Every socket was admitted with a newer bearer than the one before.
    assert len(gateway.admitted_bearers) >= 3
    assert gateway.admitted_bearers == sorted(set(gateway.admitted_bearers), key=lambda b: int(b.split("-")[1]))
    assert asked and all(attempt.renewal for attempt in asked)
    assert caplog.text.count("event=session_renewed") >= 2
    assert "bearer-" not in caplog.text


@pytest.mark.asyncio
async def test_without_a_lapse_time_the_gateway_refuses_after_one_lifetime() -> None:
    # The control: the same gateway, a credential that names no lapse time. This is the field fault.
    async with _gateway() as (url, gateway):
        tokens = _TokenEndpoint(gateway)
        client = await _client(url, tokens, with_time=False)
        _, refusals = await _keep_publishing(client, LIFETIME * 1.6)
        await client.close()

    assert "delegated_card_expired" in refusals
    assert len(gateway.admitted_bearers) == 1


@pytest.mark.asyncio
async def test_a_source_that_cannot_renew_is_asked_a_bounded_number_of_times(caplog) -> None:
    async with _gateway() as (url, gateway):
        tokens = _TokenEndpoint(gateway)
        tokens.down = True
        asked: list[HandshakeAttempt] = []
        with caplog.at_level(logging.INFO, logger="app_foundation.data_bus.client"):
            client = await _client(url, tokens, asked=asked)
            await asyncio.sleep(LIFETIME + 0.5)
            renewals = len(asked)
            await asyncio.sleep(0.5)
            assert len(asked) == renewals  # past the lapse, nothing more is asked
            await client.close()

    assert 1 <= renewals <= 8
    assert "event=session_renewal_skipped" in caplog.text


@pytest.mark.asyncio
async def test_close_cancels_a_planned_renewal() -> None:
    async with _gateway() as (url, gateway):
        tokens = _TokenEndpoint(gateway)
        client = await _client(url, tokens)
        task = client._renewal_task
        assert task is not None and not task.done()
        await client.close()
        assert task.cancelled() or task.done()
        assert client._renewal_task is None
        await asyncio.sleep(LIFETIME)
        assert len(gateway.admitted_bearers) == 1


@pytest.mark.asyncio
async def test_a_credential_with_no_lapse_time_plans_no_renewal() -> None:
    async with _gateway() as (url, gateway):
        tokens = _TokenEndpoint(gateway)
        client = await _client(url, tokens, with_time=False)
        assert client._renewal_task is None
        await client.close()


@pytest.mark.asyncio
@pytest.mark.parametrize("closed_while_asking", [False, True], ids=["closed_any_time", "closed_while_asking"])
async def test_a_slow_token_endpoint_keeps_the_socket_until_the_newer_credential_is_in_hand(
    caplog, closed_while_asking: bool
) -> None:
    # A renewal used to drop the socket and then mint, so a Hub slower than the relay's reconnect grace left the
    # channel without a socket. Now the drop comes only after the mint.
    async with _gateway() as (url, gateway):
        tokens = _TokenEndpoint(gateway)
        connected_while_minting: list[bool] = []
        holder: dict[str, FederatedDataBusClient] = {}
        asked_on: list[int] = []  # which connection was open when the source was asked, counted from 1
        asking = asyncio.Event()

        async def slow_source(attempt: HandshakeAttempt) -> DelegatedCardCredential:
            asked_on.append(len(gateway.admitted_bearers))
            if attempt.renewal:
                connected_while_minting.append(holder["client"].connected)
                asking.set()
                await asyncio.sleep(0.4)
                asking.clear()
                connected_while_minting.append(holder["client"].connected)
                bearer, expiry = tokens.mint()
            else:
                bearer, expiry = tokens.current
            return _card(bearer, expiry)

        bearer, expiry = tokens.current
        client = FederatedDataBusClient(
            platform_url=url, credential=_card(bearer, expiry), credential_source=slow_source,
            ingress_timeout_seconds=1.0, outcome_timeout_seconds=2.0, namespace_admission_timeout_seconds=2.0,
            session_renewal_margin_seconds=0.8,
        )
        holder["client"] = client
        client._reconnect_delay_seconds = 0.01
        client._session_renewal_min_seconds = 0.2
        with caplog.at_level(logging.INFO, logger="app_foundation.data_bus.client"):
            await client.connect()
            sent, refusals = await _keep_publishing(client, LIFETIME * 2.5)
            if closed_while_asking:
                asking.clear()
                await asyncio.wait_for(asking.wait(), LIFETIME * 2)
            await client.close()

    assert refusals == []
    assert connected_while_minting and all(connected_while_minting)
    assert len(gateway.admitted_bearers) >= 2
    # One mint per renewal: the renewal's handshake presents the minted credential and asks the source nothing more.
    # So each connection asks once. The last one may be asking when the client closes, and nobody connects with that.
    renewals = len(gateway.admitted_bearers) - 1
    assert asked_on[:renewals] == list(range(1, renewals + 1))
    assert asked_on[renewals:] in ([], [renewals + 1])
    if closed_while_asking:
        assert asked_on[renewals:] == [renewals + 1]
    assert "credential=renewed" in caplog.text
    assert caplog.text.count("event=session_renewed") >= 1


@pytest.mark.asyncio
async def test_a_failed_mint_keeps_the_socket_and_is_asked_again(caplog) -> None:
    async with _gateway() as (url, gateway):
        tokens = _TokenEndpoint(gateway)
        failures = {"left": 1}
        asked: list[HandshakeAttempt] = []

        async def flaky_source(attempt: HandshakeAttempt) -> DelegatedCardCredential:
            asked.append(attempt)
            if attempt.renewal and failures["left"]:
                failures["left"] -= 1
                raise ConnectionError("token endpoint unreachable")
            bearer, expiry = tokens.mint() if attempt.renewal else tokens.current
            return _card(bearer, expiry)

        bearer, expiry = tokens.current
        client = FederatedDataBusClient(
            platform_url=url, credential=_card(bearer, expiry), credential_source=flaky_source,
            ingress_timeout_seconds=1.0, outcome_timeout_seconds=2.0, namespace_admission_timeout_seconds=2.0,
            session_renewal_margin_seconds=0.8,
        )
        client._reconnect_delay_seconds = 0.01
        client._session_renewal_min_seconds = 0.2
        with caplog.at_level(logging.INFO, logger="app_foundation.data_bus.client"):
            await client.connect()
            _, refusals = await _keep_publishing(client, LIFETIME * 1.5)
            await client.close()

    assert refusals == []
    assert "event=session_renewal_credential_unavailable" in caplog.text
    assert "event=session_renewal_retry" in caplog.text
    # The failed ask dropped nothing: the first socket stayed until the retry's newer bearer.
    assert gateway.admitted_bearers[:2] == ["bearer-1", "bearer-2"]
    assert "token endpoint unreachable" not in caplog.text
