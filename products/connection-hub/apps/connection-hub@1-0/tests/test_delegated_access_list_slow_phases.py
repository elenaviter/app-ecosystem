"""A slow delegated_access_list logs one line naming where its time went.

The listing took 13 to 23 s on a live runtime and the log said only that the
handler was slow. A listing at or over the threshold now logs its phases and
Card counts; a fast one logs nothing.
"""

from __future__ import annotations

import asyncio
import logging

import pytest

from test_invocation_policy_entrypoint import entrypoint  # noqa: F401  (fixture)


def _slow_lines(caplog):
    return [
        record.getMessage()
        for record in caplog.records
        if "[connection-hub.delegated_access_list] slow phases" in record.getMessage()
    ]


@pytest.mark.asyncio
async def test_a_slow_listing_logs_its_phases(entrypoint, monkeypatch, caplog):  # noqa: F811
    listed = entrypoint.access.list_access

    async def slow_listing(user):
        await asyncio.sleep(0.05)
        return await listed(user)

    monkeypatch.setattr(entrypoint.access, "list_access", slow_listing)
    monkeypatch.setattr(entrypoint.module, "_SLOW_LISTING_MS", 40.0)
    caplog.set_level(logging.INFO, logger="kdcube.playground.connection_hub")

    listing = await entrypoint.module.ConnectionHubEntrypoint.delegated_access_list(
        entrypoint.instance
    )

    assert listing["ok"] is True
    lines = _slow_lines(caplog)
    assert len(lines) == 1, lines
    assert " service_ms=" in lines[0]
    assert " policies_ms=" in lines[0]
    assert " total_ms=" in lines[0]


@pytest.mark.asyncio
async def test_a_fast_listing_logs_nothing(entrypoint, caplog):  # noqa: F811
    caplog.set_level(logging.INFO, logger="kdcube.playground.connection_hub")

    listing = await entrypoint.module.ConnectionHubEntrypoint.delegated_access_list(
        entrypoint.instance
    )

    assert listing["ok"] is True
    assert _slow_lines(caplog) == []
