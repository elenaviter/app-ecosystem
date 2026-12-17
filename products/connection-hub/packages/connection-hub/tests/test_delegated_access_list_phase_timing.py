# SPDX-License-Identifier: MIT
# Copyright (c) 2026 Elena Viter

"""A Card listing parses each catalog once, and says where its time went.

delegated_access_list took 13 to 23 s on a live runtime with 200-odd Cards.
It parsed the active catalog twice per Card, and a stale Card's baseline once
more, and one parse of that deployment's catalog costs milliseconds. The
listing now parses each catalog document once, whatever the number of Cards.
It also laps a phase timer that its handler starts; without one, the laps
record nothing and cost nothing.
"""

from __future__ import annotations

import asyncio
import time

import pytest

from connection_hub.delegated_credentials.oauth import config as oauth_config
from connection_hub.phase_timing import PhaseTimer, current_phase_timer, timing_phases
from test_resident_profile_cards import MEMORIES, USER, _Harness


async def _harness_with_cards(tmp_path, count: int) -> _Harness:
    harness = _Harness(tmp_path)
    for index in range(count):
        created = await harness.service.create_access(
            USER,
            label=f"card-{index}",
            resource_grants={MEMORIES: ["memories:read"]},
            resource_operations={MEMORIES: ["search"]},
            ttl_seconds=3600,
        )
        assert created["ok"] is True, created
    return harness


async def _parses_in_one_listing(harness: _Harness, monkeypatch) -> int:
    parses = 0
    parse = oauth_config._parse_config

    def counted(*args, **kwargs):
        nonlocal parses
        parses += 1
        return parse(*args, **kwargs)

    with monkeypatch.context() as patch:
        patch.setattr(oauth_config, "_parse_config", counted)
        listed = await harness.service.list_access(USER)
    assert listed["ok"] is True, listed
    return parses


@pytest.mark.asyncio
async def test_the_listing_parses_the_catalog_once_however_many_cards(tmp_path, monkeypatch):
    few = await _parses_in_one_listing(
        await _harness_with_cards(tmp_path / "few", 2), monkeypatch
    )
    many = await _parses_in_one_listing(
        await _harness_with_cards(tmp_path / "many", 12), monkeypatch
    )

    assert many == few, (few, many)


@pytest.mark.asyncio
async def test_cards_saved_against_an_older_catalog_parse_that_baseline_once(tmp_path, monkeypatch):
    async def stale(path, count):
        harness = await _harness_with_cards(path, count)
        # A new generation of the same content: every Card is now one behind.
        newer = harness.catalog.publish(harness.connections)
        card = await harness.card(next(iter(harness.persistence.cards)))
        assert card is not None and card.catalog_version != newer.version
        return harness

    few = await _parses_in_one_listing(await stale(tmp_path / "few", 2), monkeypatch)
    many = await _parses_in_one_listing(await stale(tmp_path / "many", 12), monkeypatch)

    assert many == few, (few, many)


def test_laps_add_up_per_phase_and_counts_accumulate():
    timer = PhaseTimer()
    time.sleep(0.02)
    timer.lap("first")
    time.sleep(0.01)
    timer.lap("second")
    time.sleep(0.01)
    timer.lap("first")
    timer.count("cards", 3)
    timer.count("cards")

    assert timer.phases["first"] >= 30.0
    assert 10.0 <= timer.phases["second"] < timer.phases["first"]
    assert timer.counts == {"cards": 4}
    summary = timer.summary()
    assert summary.startswith("cards=4 first_ms=")
    assert " second_ms=" in summary and summary.split()[-1].startswith("total_ms=")


def test_without_a_running_timer_laps_record_nothing():
    timer = current_phase_timer()
    timer.lap("anything")
    timer.count("anything")
    assert not isinstance(timer, PhaseTimer)


def test_a_timer_is_current_only_inside_its_block_and_per_task():
    async def inner() -> object:
        return current_phase_timer()

    async def run() -> None:
        with timing_phases() as timer:
            assert current_phase_timer() is timer
            assert await asyncio.create_task(inner()) is timer
        assert not isinstance(current_phase_timer(), PhaseTimer)

    asyncio.run(run())


@pytest.mark.asyncio
async def test_the_listing_laps_each_phase_and_counts_its_cards(tmp_path):
    harness = await _harness_with_cards(tmp_path, 3)

    with timing_phases() as timer:
        listed = await harness.service.list_access(USER)

    assert len(listed["items"]) == 3
    assert timer.counts["cards"] == 3
    assert timer.counts["controlled"] == 0
    for phase in (
        "list_cards",
        "catalog_drift",
        "catalog",
        "resource_options",
        "control_views",
        "rows",
        "grant_options",
    ):
        assert phase in timer.phases, phase
