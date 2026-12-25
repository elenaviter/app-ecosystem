"""W294: a delegated Card renews its credential on the live socket, when ingress offers it.

Origin (13 Dec 2026): the W1140 renewal dropped the socket and reconnected with
the newer credential. On a socket that also carries a room, an open terminal
went away for about 10 s once an hour and the keys typed meanwhile were lost.
Ingress now advertises ``data_bus.credential_renew.v1`` in ``session_info`` and
accepts ``data_bus.credential.renew`` on the live socket; the client uses it,
and renews by a new transport only when ingress does not offer it or refuses.

The gateway is the W1140 one (a real Socket.IO server whose bearers live
seconds), plus that capability and request.
"""

from __future__ import annotations

import asyncio
import logging
import time
from contextlib import asynccontextmanager
from typing import Any

import pytest
import socketio
import uvicorn

from app_foundation.data_bus import FederatedDataBusClient

from test_w1140_session_renewal import LIFETIME, _Gateway, _TokenEndpoint, _client, _keep_publishing


class _RenewingGateway(_Gateway):
    """Advertises in-place renewal and applies it, unless told to refuse or not to offer it."""

    def __init__(self, *, offer: bool = True) -> None:
        super().__init__()
        self.offer = offer
        self.refuse: str | None = None
        self.renewals: list[str] = []
        self.connects = 0

        connect_admit = self.sio.handlers["/"]["connect"]

        async def connect(sid: str, environ: dict[str, Any], auth: Any) -> bool:
            accepted = await connect_admit(sid, environ, auth)
            self.connects += 1
            info = {"session_id": f"session-{sid}", "capabilities": (
                ["data_bus.credential_renew.v1"] if self.offer else [])}
            asyncio.get_running_loop().call_soon(
                lambda: asyncio.ensure_future(self.sio.emit("session_info", info, to=sid)))
            return accepted

        self.sio.on("connect", connect)

        @self.sio.on("data_bus.credential.renew")
        async def renew(sid: str, data: dict[str, Any]) -> Any:
            bearer = str((data or {}).get("delegated_bearer_token") or "")
            self.renewals.append(bearer)
            if self.refuse:
                return {"ok": False, "code": self.refuse}
            expiry = self.minted.get(bearer, 0.0)
            if expiry <= time.time():
                return {"ok": False, "code": "renew_credential_expired"}
            self.admitted[sid] = expiry
            self.admitted_bearers.append(bearer)
            return {"ok": True, "expires_at": int(expiry)}


@asynccontextmanager
async def _gateway(**options: Any):
    import socket as _socket

    gateway = _RenewingGateway(**options)
    listener = _socket.socket(_socket.AF_INET, _socket.SOCK_STREAM)
    listener.setsockopt(_socket.SOL_SOCKET, _socket.SO_REUSEADDR, 1)
    listener.bind(("127.0.0.1", 0))
    listener.listen(16)
    port = listener.getsockname()[1]
    server = uvicorn.Server(uvicorn.Config(socketio.ASGIApp(gateway.sio), host="127.0.0.1", port=port,
                                           lifespan="off", log_level="critical"))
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


def _transports(client: FederatedDataBusClient) -> int:
    return client.connection_generation


@pytest.mark.asyncio
async def test_renewal_keeps_the_socket_when_ingress_offers_it(caplog) -> None:
    """Three bearer lifetimes on one socket: renewed in place each time, never refused, never reconnected."""

    async with _gateway() as (url, gateway):
        tokens = _TokenEndpoint(gateway)
        with caplog.at_level(logging.INFO, logger="app_foundation.data_bus.client"):
            client = await _client(url, tokens)
            socket_id = client.socket_id
            sent, refusals = await _keep_publishing(client, LIFETIME * 3)
            await client.close()
    assert refusals == []
    assert sent >= 20
    assert len(gateway.renewals) >= 2, "renewed at least twice in three lifetimes"
    assert gateway.connects == 1, "one socket for the whole run: no drop, no reconnect"
    assert _transports(client) == 1 and client.socket_id == socket_id
    assert "event=session_renewed_in_place" in caplog.text
    assert "event=session_renewed connection_generation" not in caplog.text
    assert "event=reconnected" not in caplog.text


@pytest.mark.asyncio
async def test_without_the_capability_the_renewal_reconnects_as_before() -> None:
    async with _gateway(offer=False) as (url, gateway):
        tokens = _TokenEndpoint(gateway)
        client = await _client(url, tokens)
        _, refusals = await _keep_publishing(client, LIFETIME * 2)
        await client.close()
    assert refusals == []
    assert gateway.renewals == [], "never asked a server that did not offer it"
    assert gateway.connects >= 2, "renewed by a new transport"


@pytest.mark.asyncio
@pytest.mark.parametrize("code", ["renew_session_changed", "renew_scope_mismatch"])
async def test_a_refused_renewal_falls_back_to_a_new_transport_with_the_same_credential(code, caplog) -> None:
    async with _gateway() as (url, gateway):
        gateway.refuse = code
        tokens = _TokenEndpoint(gateway)
        with caplog.at_level(logging.INFO, logger="app_foundation.data_bus.client"):
            client = await _client(url, tokens)
            _, refusals = await _keep_publishing(client, LIFETIME * 2)
            await client.close()
    assert refusals == []
    assert len(gateway.renewals) >= 1 and gateway.connects >= 2
    # The reconnect presents the credential the refused renewal carried: no second bearer minted for it.
    assert gateway.admitted_bearers[1] == gateway.renewals[0]
    assert f"code={code}" in caplog.text


@pytest.mark.asyncio
async def test_a_busy_authority_is_asked_once_more_before_falling_back() -> None:
    async with _gateway() as (url, gateway):
        gateway.refuse = "renew_authority_unavailable"
        tokens = _TokenEndpoint(gateway)
        client = await _client(url, tokens)
        await asyncio.sleep(LIFETIME)
        await client.close()
    assert len(gateway.renewals) >= 2
    assert gateway.renewals[0] == gateway.renewals[1], "the same credential, asked again"
    assert gateway.connects >= 2
