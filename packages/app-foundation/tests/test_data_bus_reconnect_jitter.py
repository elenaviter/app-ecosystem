"""Reconnect after the board didn't answer: full jitter, a one-minute cap, and a
named log line with when it tries again (no status came, so never a rate limit)."""

from __future__ import annotations

import asyncio
import logging
import re
from typing import Any
from unittest.mock import MagicMock

import pytest

from app_foundation.data_bus import DataBusClaim, DataBusIngressRejected, FederatedDataBusClient
from app_foundation.data_bus import client as client_module


def _claim() -> DataBusClaim:
    return DataBusClaim(
        tenant="tenant-a",
        project="project-a",
        bundle_id="problem-board@1-0",
        session_id="session-a",
        expires_at=2_000_000_000,
        federated_token="secret-token",
        partition_ref="work:worker-stream:abc",
    )


def test_one_wait_is_random_between_the_first_delay_and_the_cap() -> None:
    low = client_module._jittered_reconnect_delay(8.0, 1.0, uniform=lambda a, b: a)
    high = client_module._jittered_reconnect_delay(8.0, 1.0, uniform=lambda a, b: b)
    assert (low, high) == (1.0, 8.0)
    # never below the first delay, even for a cap under it
    assert client_module._jittered_reconnect_delay(0.5, 1.0, uniform=lambda a, b: a) == 1.0
    assert client_module._RECONNECT_DELAY_MAX_SECONDS == 60.0


@pytest.mark.asyncio
async def test_failed_reconnects_wait_with_jitter_up_to_a_minute_and_say_when(
    monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture
) -> None:
    client = FederatedDataBusClient(
        platform_url="https://platform.example",
        credential=_claim(),
        socket_factory=lambda: MagicMock(),
    )
    slept: list[float] = []

    async def no_wait(seconds: float) -> None:
        slept.append(seconds)

    failures = {"left": 9}

    async def connect() -> None:
        if failures["left"]:
            failures["left"] -= 1
            raise ConnectionError("no answer")

    monkeypatch.setattr(client_module.asyncio, "sleep", no_wait)
    monkeypatch.setattr(client_module.random, "uniform", lambda a, b: b)   # the top of each range
    monkeypatch.setattr(client, "_connect_namespace", connect)
    caplog.set_level(logging.WARNING, logger=client_module.logger.name)

    await client._reconnect()

    # the first wait is the first delay; each failure doubles the cap, held at a minute
    assert slept == [1.0, 2.0, 4.0, 8.0, 16.0, 32.0, 60.0, 60.0, 60.0, 60.0]
    lines = [r.getMessage() for r in caplog.records if "reconnect_attempt_failed" in r.getMessage()]
    assert len(lines) == 9
    for n, line in enumerate(lines, start=1):
        assert "code=data_bus_connect_unanswered" in line
        assert f"attempt={n} " in line
        assert re.search(r"retry_at=\d{4}-\d\d-\d\dT\d\d:\d\d:\d\d\+00:00", line)
        assert "error=ConnectionError" in line
        assert "secret-token" not in line


@pytest.mark.asyncio
async def test_relays_that_failed_together_do_not_wait_the_same(monkeypatch: pytest.MonkeyPatch) -> None:
    waits: set[float] = set()
    for _ in range(20):
        waits.add(round(client_module._jittered_reconnect_delay(60.0, 1.0), 3))
    assert len(waits) > 10
    assert all(1.0 <= w <= 60.0 for w in waits)
    await asyncio.sleep(0)


class _HttpAnswer(Exception):
    status = 503


@pytest.mark.parametrize(
    ("error", "code"),
    [
        (ConnectionError("no answer"), "data_bus_connect_unanswered"),
        (TimeoutError(), "data_bus_connect_unanswered"),
        (_HttpAnswer("Service Unavailable"), "data_bus_connect_failed"),
        (OSError("connection error: status code 502"), "data_bus_connect_failed"),
        (DataBusIngressRejected("data_bus_namespace_busy", "busy, try later"), "data_bus_namespace_busy"),
    ],
)
def test_only_a_failure_nothing_answered_is_called_unanswered(error: BaseException, code: str) -> None:
    assert client_module._reconnect_failure_code(error) == code


@pytest.mark.asyncio
async def test_a_retryable_answered_refusal_keeps_its_code_and_still_waits_with_jitter(
    monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture
) -> None:
    client = FederatedDataBusClient(
        platform_url="https://platform.example",
        credential=_claim(),
        socket_factory=lambda: MagicMock(),
    )
    slept: list[float] = []

    async def no_wait(seconds: float) -> None:
        slept.append(seconds)

    left = {"n": 2}

    async def connect() -> None:
        if left["n"]:
            left["n"] -= 1
            raise DataBusIngressRejected("data_bus_namespace_busy", "busy, try later")

    monkeypatch.setattr(client_module.asyncio, "sleep", no_wait)
    monkeypatch.setattr(client_module.random, "uniform", lambda a, b: b)
    monkeypatch.setattr(client, "_connect_namespace", connect)
    caplog.set_level(logging.WARNING, logger=client_module.logger.name)

    await client._reconnect()

    assert slept == [1.0, 2.0, 4.0]
    lines = [r.getMessage() for r in caplog.records if "reconnect_attempt_failed" in r.getMessage()]
    assert len(lines) == 2
    assert all("code=data_bus_namespace_busy" in line for line in lines)
    assert not any("data_bus_connect_unanswered" in line for line in lines)
    assert all("retry_at=" in line for line in lines)
