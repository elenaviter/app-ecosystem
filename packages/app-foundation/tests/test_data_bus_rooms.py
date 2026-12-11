"""Rooms on the Data Bus client: a Card socket joins, sends and hears its room (the platform's Data Bus README,
"Rooms Between A Card Socket And A Page Socket"); every refusal is an answer with a fixed code, never an exception."""

from __future__ import annotations

import asyncio
from typing import Any

from app_foundation.data_bus import client as module
from app_foundation.data_bus.client import FederatedDataBusClient as DataBusClient


class _Socket:
    connected = True

    def __init__(self, answers: dict[str, Any]) -> None:
        self.answers = answers
        self.calls: list[tuple[str, dict[str, Any]]] = []
        self.handlers: dict[str, Any] = {}

    def on(self, event: str, handler: Any) -> None:
        self.handlers[event] = handler

    async def call(self, event: str, body: dict[str, Any], timeout: float) -> Any:
        self.calls.append((event, body))
        answer = self.answers.get(event)
        if isinstance(answer, BaseException):
            raise answer
        return answer


def _client(socket: _Socket) -> DataBusClient:
    client = DataBusClient.__new__(DataBusClient)
    client._event_hooks = {}  # noqa: SLF001
    client._room_hooks = {}  # noqa: SLF001
    client._connected = asyncio.Event()  # noqa: SLF001
    client._connected.set()  # noqa: SLF001
    client._expires_at = 0  # noqa: SLF001
    client.ingress_timeout_seconds = 1.0
    client._expired = lambda: False  # noqa: SLF001
    client._activate_socket(socket)  # noqa: SLF001
    return client


def test_join_and_send_carry_the_room_and_the_ingress_answer():
    async def scenario():
        socket = _Socket({module.ROOM_JOIN_EVENT: {"ok": True, "room_id": "r1", "role": "card", "generation": 1},
                          module.ROOM_SEND_EVENT: {"ok": True}})
        client = _client(socket)
        assert (await client.room_join("r1"))["role"] == "card"
        assert await client.room_send("r1", {"t": "piece"}, n=3) == {"ok": True}
        assert socket.calls == [(module.ROOM_JOIN_EVENT, {"room_id": "r1"}),
                                (module.ROOM_SEND_EVENT, {"room_id": "r1", "data": {"t": "piece"}, "n": 3})]
        # a whole screen addressed to one of the owner's browsers (its snapshot request): its member and generation ride
        # beside n, where the platform reads them
        assert await client.room_send("r1", {"t": "piece"}, n=4, snapshot_member="m-1", snapshot_generation="g1") \
            == {"ok": True}
        assert socket.calls[-1] == (module.ROOM_SEND_EVENT, {"room_id": "r1", "data": {"t": "piece"}, "n": 4,
                                                             "snapshot_member": "m-1", "snapshot_generation": "g1"})

    asyncio.run(scenario())


def test_refusals_lost_acks_and_a_closed_socket_are_codes():
    async def scenario():
        socket = _Socket({module.ROOM_JOIN_EVENT: {"ok": False, "error": "room_member_mismatch"},
                          module.ROOM_SEND_EVENT: asyncio.TimeoutError()})
        client = _client(socket)
        assert await client.room_join("r1") == {"ok": False, "error": "room_member_mismatch"}
        assert await client.room_send("r1", {}) == {"ok": False, "error": "room_timeout"}
        socket.answers[module.ROOM_SEND_EVENT] = RuntimeError("boom")
        assert await client.room_send("r1", {}) == {"ok": False, "error": "room_unavailable"}
        socket.answers[module.ROOM_SEND_EVENT] = None
        assert await client.room_send("r1", {}) == {"ok": False, "error": "room_refused"}
        socket.connected = False
        assert await client.room_send("r1", {}) == {"ok": False, "error": "room_not_connected"}

    asyncio.run(scenario())


def test_room_events_reach_every_hook_from_the_current_socket_only():
    async def scenario():
        old = _Socket({})
        client = _client(old)
        current = _Socket({})
        client._activate_socket(current)  # noqa: SLF001
        seen: list[tuple[str, str]] = []
        client.set_room_hook("a", lambda kind, data: seen.append((kind, data["room_id"])))
        client.set_room_hook("b", lambda kind, data: (_ for _ in ()).throw(RuntimeError("broken")))
        await old.handlers[module.ROOM_MESSAGE_EVENT]({"room_id": "stale"})
        await current.handlers[module.ROOM_MESSAGE_EVENT]({"room_id": "r1", "n": 1, "data": {}})
        await current.handlers[module.ROOM_CLOSED_EVENT]({"room_id": "r1", "code": "room_closed"})
        assert seen == [("message", "r1"), ("closed", "r1")]
        client.set_room_hook("a", None)
        await current.handlers[module.ROOM_CLOSED_EVENT]({"room_id": "r2"})
        assert seen == [("message", "r1"), ("closed", "r1")]

    asyncio.run(scenario())
