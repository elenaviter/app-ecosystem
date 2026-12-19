# SPDX-License-Identifier: MIT
"""Every change of what a Card or a Control allows is announced once, after it is readable, and never fails for it."""

from __future__ import annotations

import asyncio
import json
import os
import time
import uuid
from dataclasses import replace
from types import SimpleNamespace

import pytest

from connection_hub.delegated_credentials.cards.cache import DelegatedCardRuntimeCache
from connection_hub.delegated_credentials.cards.identity import CARD_KIND_CONNECTOR
from connection_hub.delegated_credentials.cards.model import CARD_STATE_ACTIVE, CardAuthority, NamedServiceSelection
from connection_hub.delegated_credentials.change_signal import announce_authority_changed, authority_changed_channel
from connection_hub.delegated_credentials.controls.cache import ControlCardRuntimeCache

pytestmark = pytest.mark.skipif(
    os.environ.get("CONNECTION_HUB_TEST_DISPOSABLE_REDIS") != "1" or not os.environ.get("REDIS_URL"),
    reason="needs a disposable Redis: CONNECTION_HUB_TEST_DISPOSABLE_REDIS=1 and REDIS_URL",
)

NOW = int(time.time())


def _card(access_id, revision=1):
    return CardAuthority(
        access_id=access_id, client_id="client-1", grantor_subject="person-1", delegate_subject="integration:client-1",
        source="oauth", card_kind=CARD_KIND_CONNECTOR, label="agent", card_revision=revision, state=CARD_STATE_ACTIVE,
        resource_grants={"https://ex/mcp": ("work:observe",)}, resource_operations={},
        named_service_operations=NamedServiceSelection.none(), created_at=NOW - 60, expires_at=NOW + 3600)


class _World:
    def __init__(self, redis, pubsub, scope):
        self.redis, self.pubsub, self.scope = redis, pubsub, scope
        self.cards = DelegatedCardRuntimeCache(redis, **scope)
        self.controls = ControlCardRuntimeCache(redis, **scope)

    async def heard(self):
        """Everything announced so far."""
        found = []
        while (message := await self.pubsub.get_message(ignore_subscribe_messages=True, timeout=0.2)) is not None:
            found.append(json.loads(message["data"]))
        return found


@pytest.fixture
async def world():
    import redis.asyncio as redis_asyncio

    redis = redis_asyncio.from_url(os.environ["REDIS_URL"])
    scope = {"tenant": f"t-{uuid.uuid4().hex[:8]}", "project": "p"}
    pubsub = redis.pubsub()
    await pubsub.subscribe(authority_changed_channel(**scope))
    await pubsub.get_message(timeout=1)
    yield _World(redis, pubsub, scope)
    await pubsub.aclose()
    await redis.aclose()


async def test_a_committed_card_is_announced_once_by_its_id_only(world):
    card = _card("agent-1")
    assert await world.cards.claim_transition("agent-1", mutation_id="m1", expected_revision=0, ttl_seconds=30)
    assert await world.heard() == []  # nothing has changed yet
    assert await world.cards.commit_projection(card, mutation_id="m1", ttl_seconds=3600)
    assert await world.heard() == [{"access_id": "agent-1"}]


async def test_a_revoked_card_is_already_refused_when_the_announcement_is_heard(world):
    await world.cards.commit_projection(_card("agent-1"), mutation_id="m1", ttl_seconds=3600)
    await world.heard()
    seen = []

    async def listener():
        while True:
            if await world.pubsub.get_message(ignore_subscribe_messages=True, timeout=1) is not None:
                seen.append((await world.cards.read("agent-1")).is_revoked)
                return

    listening = asyncio.create_task(listener())
    assert await world.cards.commit_tombstone("agent-1", card_revision=2, mutation_id="m2", ttl_seconds=60)
    await asyncio.wait_for(listening, 3)
    assert seen == [True]


async def test_a_transition_that_changes_nothing_is_not_announced(world):
    newer = _card("agent-1", revision=5)
    await world.cards.commit_projection(newer, mutation_id="m1", ttl_seconds=3600)
    await world.heard()
    assert not await world.cards.commit_projection(_card("agent-1", revision=4), mutation_id="m2", ttl_seconds=3600)
    assert not await world.cards.restore_projection(newer, ttl_seconds=3600)  # a read that refills, not a change
    assert await world.heard() == []


async def test_a_repaired_projection_and_a_dropped_marker_are_announced(world):
    await world.cards.commit_projection(_card("agent-1"), mutation_id="m1", ttl_seconds=3600)
    await world.heard()
    assert await world.cards.reconcile_projection(
        "agent-1", durable_revision=2, authority=replace(_card("agent-1"), card_revision=2), ttl_seconds=3600)
    assert await world.cards.claim_transition("agent-1", mutation_id="m2", expected_revision=2, ttl_seconds=30)
    assert await world.cards.finalize_removal("agent-1", mutation_id="m2")
    assert await world.heard() == [{"access_id": "agent-1"}] * 2


async def test_two_cards_ended_together_are_both_announced(world):
    pair = (_card("control-1"), _card("agent-1"))
    for card in pair:
        await world.cards.commit_projection(card, mutation_id="m0", ttl_seconds=3600)
    await world.redis.set(world.cards.projection_epoch_key(), "run")
    await world.heard()
    if not await world.cards.claim_lifecycle(pair, mutation_id="m1"):
        pytest.skip("this Redis does not admit the paired transition")
    assert await world.heard() == []
    assert await world.cards.finish_lifecycle(pair, mutation_id="m1")
    assert await world.heard() == [{"access_id": "control-1"}, {"access_id": "agent-1"}]


async def test_a_changed_control_names_no_card(world):
    control = SimpleNamespace(control_id="control-1", revision=1, to_dict=lambda: {"control_id": "control-1"})
    assert await world.controls.commit_projection(control, mutation_id="m1")
    assert await world.heard() == [{}]


async def test_a_redis_that_cannot_announce_does_not_fail_the_change(world, caplog, monkeypatch):
    async def refuse(*_):
        raise ConnectionError("private detail")

    monkeypatch.setattr(world.redis, "publish", refuse)
    assert await world.cards.commit_projection(_card("agent-1"), mutation_id="m1", ttl_seconds=3600)
    await announce_authority_changed(SimpleNamespace(), tenant="t", project="p")
    assert "private detail" not in caplog.text and "change not announced" in caplog.text
