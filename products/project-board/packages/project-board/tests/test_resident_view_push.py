"""Adapter contract only; SDK transport/authority proofs belong to the SDK."""
from __future__ import annotations

import asyncio
from types import SimpleNamespace

import pytest

from project_board.contract.resident_view import (
    RESIDENT_VIEW_INPUT_EVENT,
    RESIDENT_VIEW_INPUT_MAX_BYTES,
    ResidentRouteUnavailable,
    ResidentViewPush,
)


def adapter(publish):
    publisher = SimpleNamespace(publish_exact=publish)
    push = ResidentViewPush(redis=object(), tenant="t", project="p", bundle_id="b",
                            publisher_factory=lambda **_kwargs: publisher)
    route = SimpleNamespace(tenant="t", project="p", bundle_id="b")
    return push, route


def send(push, route, **overrides):
    args = {"project_ref": "work:project:p", "enrollment_id": "resident_1",
            "generation": 3, "request_id": "read_1", "payload": {"tool": "knowledge_read"}}
    args.update(overrides)
    return push.notify_input(route, **args)


def test_input_has_its_own_event_and_exact_route_without_principal_fanout():
    calls = []

    async def publish(**kwargs):
        calls.append(kwargs)

    push, route = adapter(publish)
    assert asyncio.run(send(push, route)) == 1  # Queued, not delivered.
    assert len(calls) == 1
    call = calls[0]
    assert call["route"] is route
    assert call["event_type"] == RESIDENT_VIEW_INPUT_EVENT
    assert call["data"] == {
        "schema": RESIDENT_VIEW_INPUT_EVENT, "kind": "view.input",
        "refs": {"project_ref": "work:project:p", "enrollment_id": "resident_1",
                 "generation": "3", "request_id": "read_1"},
        "payload": {"tool": "knowledge_read"},
    }
    assert "principal" not in call


def test_caller_mutation_during_authority_await_cannot_change_private_input():
    async def scenario():
        entered, release = asyncio.Event(), asyncio.Event()
        calls = []

        async def publish(**kwargs):
            entered.set()
            await release.wait()
            calls.append(kwargs)

        push, route = adapter(publish)
        payload = {"input": {"query": "original"}}
        task = asyncio.create_task(send(push, route, payload=payload))
        await entered.wait()
        payload["input"]["query"] = "changed"
        release.set()
        await task
        assert calls[0]["data"]["payload"] == {"input": {"query": "original"}}

    asyncio.run(scenario())


@pytest.mark.parametrize("field", ["tenant", "project", "bundle_id"])
def test_cross_scope_route_never_reaches_transport(field):
    async def forbidden(**_kwargs):
        pytest.fail("cross-scope input reached transport")

    push, route = adapter(forbidden)
    setattr(route, field, "another")
    with pytest.raises(ResidentRouteUnavailable, match="current authenticated route"):
        asyncio.run(send(push, route))


@pytest.mark.parametrize("overrides", [
    {"generation": True}, {"generation": 0}, {"generation": 2**63},
    {"request_id": ""}, {"enrollment_id": "x" * 513}, {"project_ref": "private\nvalue"},
    {"payload": []}, {"payload": {"input": object()}}, {"payload": {"input": float("nan")}},
    {"payload": {"input": "x" * RESIDENT_VIEW_INPUT_MAX_BYTES}},
])
def test_invalid_or_oversize_input_is_refused_before_transport(overrides):
    async def forbidden(**_kwargs):
        pytest.fail("invalid input reached transport")

    push, route = adapter(forbidden)
    with pytest.raises(ValueError):
        asyncio.run(send(push, route, **overrides))


def test_provider_failure_has_only_fixed_safe_public_reason():
    async def publish(**_kwargs):
        raise RuntimeError("PRIVATE_PAYLOAD_SENTINEL")

    push, route = adapter(publish)
    with pytest.raises(ResidentRouteUnavailable) as failure:
        asyncio.run(send(push, route))
    assert failure.value.code == "work_resident_route_unavailable"
    assert "PRIVATE_PAYLOAD_SENTINEL" not in str(failure.value)
    assert failure.value.__suppress_context__ is True


def test_cancellation_reaches_the_transport_without_conversion_to_route_failure():
    async def scenario():
        entered = asyncio.Event()

        async def publish(**_kwargs):
            entered.set()
            await asyncio.Future()

        push, route = adapter(publish)
        task = asyncio.create_task(send(push, route))
        await entered.wait()
        task.cancel()
        with pytest.raises(asyncio.CancelledError):
            await task

    asyncio.run(scenario())
