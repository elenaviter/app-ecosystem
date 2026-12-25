"""W794: a keyed push hook sees each Data Bus event as it arrives, beside the queue."""

from __future__ import annotations

import asyncio

from app_foundation.data_bus.client import FederatedDataBusClient as DataBusClient


def test_a_keyed_hook_sees_each_event_and_never_blocks_delivery():
    async def scenario():
        client = DataBusClient.__new__(DataBusClient)
        client._events = asyncio.Queue(maxsize=4)  # noqa: SLF001
        client._event_hooks = {}  # noqa: SLF001
        seen: list[str] = []
        client.set_event_hook("a", lambda event: seen.append("first:" + event["kind"]))
        client.set_event_hook("a", lambda event: seen.append("a:" + event["kind"]))
        client.set_event_hook("b", lambda event: (_ for _ in ()).throw(RuntimeError("broken hook")))
        client._queue_event({"kind": "control.available"})  # noqa: SLF001
        assert seen == ["a:control.available"]
        assert client._events.get_nowait()["kind"] == "control.available"  # noqa: SLF001 - delivered despite the failing hook
        client.set_event_hook("a", None)
        client._queue_event({"kind": "x"})  # noqa: SLF001
        assert seen == ["a:control.available"]

    asyncio.run(scenario())


def test_a_hook_that_returns_true_consumes_the_event_but_every_hook_still_sees_it():
    """W1068 (review of #1051): content a hook must own alone leaves no copy in the generic queue."""

    async def scenario():
        client = DataBusClient.__new__(DataBusClient)
        client._events = asyncio.Queue(maxsize=4)  # noqa: SLF001
        client._event_hooks = {}  # noqa: SLF001
        seen: list[str] = []
        client.set_event_hook("owner", lambda event: event["kind"] == "private")
        client.set_event_hook("other", lambda event: seen.append(event["kind"]))
        client._queue_event({"kind": "private"})  # noqa: SLF001
        assert client._events.empty()  # noqa: SLF001
        client._queue_event({"kind": "public"})  # noqa: SLF001
        assert client._events.get_nowait()["kind"] == "public"  # noqa: SLF001
        assert seen == ["private", "public"]
        client.set_event_hook("broken", lambda event: (_ for _ in ()).throw(RuntimeError("broken")))
        client._queue_event({"kind": "private"})  # noqa: SLF001 - a failing hook does not undo the consumption
        assert client._events.empty()  # noqa: SLF001

    asyncio.run(scenario())


def test_has_event_hook_names_what_is_set_now():
    client = DataBusClient.__new__(DataBusClient)
    client._event_hooks = {}  # noqa: SLF001
    assert client.has_event_hook("a") is False
    client.set_event_hook("a", lambda event: None)
    assert client.has_event_hook("a") is True
    client.set_event_hook("a", None)
    assert client.has_event_hook("a") is False
