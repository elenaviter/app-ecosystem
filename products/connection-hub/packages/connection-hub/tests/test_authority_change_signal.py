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
from connection_hub.delegated_credentials.cards.identity import CARD_KIND_CONNECTOR, CARD_KIND_CONTROL
from connection_hub.delegated_credentials.cards.model import CARD_STATE_ACTIVE, CardAuthority, NamedServiceSelection
from connection_hub.delegated_credentials.change_signal import (
    CHANGES_GAP_SECONDS, CHANGES_KEPT_SECONDS, CHANGES_STALE_SECONDS, AuthorityChange, AuthorityChangeReader,
    announce_authority_changed, authority_changed_channel, authority_changes_stream, change_entry_args,
    with_change_entries,
)
from connection_hub.delegated_credentials.controls.cache import ControlCardRuntimeCache

pytestmark = pytest.mark.skipif(
    os.environ.get("CONNECTION_HUB_TEST_DISPOSABLE_REDIS") != "1" or not os.environ.get("REDIS_URL"),
    reason="needs a disposable Redis: CONNECTION_HUB_TEST_DISPOSABLE_REDIS=1 and REDIS_URL",
)

NOW = int(time.time())


def _card(access_id, revision=1, kind=CARD_KIND_CONNECTOR):
    return CardAuthority(
        access_id=access_id, client_id="client-1", grantor_subject="person-1", delegate_subject="integration:client-1",
        source="oauth", card_kind=kind, label="agent", card_revision=revision, state=CARD_STATE_ACTIVE,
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

    async def written(self):
        """Every change in the stream, oldest first."""
        entries = await self.redis.xrange(authority_changes_stream(**self.scope))
        return [{k.decode(): v.decode() for k, v in fields.items()} for _, fields in entries]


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
    assert await world.heard() == [{"access_id": "agent-1"}] * 2 + [{}]  # its kind unknown: as any Card too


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


def _change(card="", control="", ended="0"):
    return {"card": card, "control": control, "ended": ended}


async def _entry(world, card="", control="", ended=False):
    """A change of nothing but its entry, written the way every change writes it."""
    stream = authority_changes_stream(**world.scope)
    assert await world.redis.eval(with_change_entries("return 1"), 1, stream, *change_entry_args([(card, control, ended)]))


async def test_the_stream_names_the_card_or_the_control_and_whether_the_access_ended(world):
    await world.cards.commit_projection(_card("agent-1"), mutation_id="m1", ttl_seconds=3600)
    await world.cards.commit_tombstone(
        "agent-1", card_revision=2, mutation_id="m2", ttl_seconds=60, card_kind=CARD_KIND_CONNECTOR)
    await world.cards.commit_projection(_card("agent-2"), mutation_id="m3", ttl_seconds=3600)
    assert await world.cards.reconcile_projection("agent-2", durable_revision=2, authority=None, ttl_seconds=3600)
    control = SimpleNamespace(control_id="control-1", revision=1, to_dict=lambda: {"control_id": "control-1"})
    assert await world.controls.commit_projection(control, mutation_id="m4")
    assert await world.written() == [
        _change("agent-1"), _change("agent-1", ended="1"), _change("agent-2"), _change("agent-2", ended="1"),
        _change(control="agent-2"),  # a removed projection's kind is unknown: it may have been a Control Card
        _change(control="control-1")]
    assert await world.heard() == [{"access_id": "agent-1"}] * 2 + [{"access_id": "agent-2"}] * 2 + [{}, {}]


async def test_a_renewal_says_so_in_the_stream_and_is_not_announced(world):
    """W2538: each agent's key is renewed every hour, and each announcement cost its computer a full report."""
    await world.cards.commit_projection(_card("agent-1"), mutation_id="m1", ttl_seconds=3600)
    await world.heard()
    assert await world.cards.claim_transition(
        "agent-1", mutation_id="m2", expected_revision=1, ttl_seconds=30, card_kind=CARD_KIND_CONNECTOR, renewed=True)
    assert await world.cards.commit_projection(_card("agent-1", 2), mutation_id="m2", ttl_seconds=3600, renewed=True)
    assert (await world.written())[1:] == [{**_change("agent-1"), "renewed": "1"}] * 2
    assert await world.heard() == []
    reader = await _reader(world)
    await world.cards.commit_projection(_card("agent-1", 3), mutation_id="m3", ttl_seconds=3600, renewed=True)
    assert [change.card for change in (await reader.read(block_ms=50)).changes] == ["agent-1"]  # a connection asks again


async def test_a_control_card_s_change_is_written_and_announced_as_a_control_s_and_never_ends_by_itself(world):
    # Ingress renews the pass of every socket of the scope for a Control entry; a Card entry named after the
    # Control Card concerns no socket, so a Control that withdrew a grant would not refuse the next command.
    control = _card("ctl_project_1", kind=CARD_KIND_CONTROL)
    assert await world.cards.commit_projection(control, mutation_id="m1", ttl_seconds=3600)
    assert await world.cards.commit_projection(replace(control, card_revision=2), mutation_id="m2", ttl_seconds=3600)
    assert await world.cards.commit_tombstone(
        "ctl_project_1", card_revision=3, mutation_id="m3", ttl_seconds=60, card_kind=CARD_KIND_CONTROL)
    assert await world.cards.reconcile_projection(
        "ctl_project_1", durable_revision=4, authority=replace(control, card_revision=4), ttl_seconds=3600)
    assert await world.written() == [_change(control="ctl_project_1")] * 4
    assert await world.heard() == [{}] * 4


async def test_a_change_of_a_card_of_unknown_kind_names_it_as_a_card_and_as_a_control(world):
    await world.cards.commit_projection(_card("ctl_x"), mutation_id="m0", ttl_seconds=3600)
    await world.written()
    assert await world.cards.commit_tombstone("ctl_x", card_revision=2, mutation_id="m1", ttl_seconds=60)
    assert (await world.written())[-2:] == [_change("ctl_x", ended="1"), _change(control="ctl_x")]


async def test_a_changed_control_card_is_read_by_the_reader_as_a_control(world):
    """What a connection's process reads: an entry that names no Card, so every connection of the scope asks again."""
    reader = AuthorityChangeReader(world.redis, **world.scope)
    await reader.read(block_ms=1)
    await world.cards.commit_projection(
        replace(_card("control-1"), card_kind=CARD_KIND_CONTROL), mutation_id="m1", ttl_seconds=3600)
    batch = await reader.read(block_ms=1000)
    assert batch.changes == (AuthorityChange(card="", control="control-1", ended=False),)


async def test_a_change_that_stops_before_its_last_step_is_still_in_the_stream(world):
    """The entry is written with the marker: a change whose marker ran out, and whose new Card a read put in the cache,
    leaves its last step and the repair nothing to write, yet the connections were told when it began."""
    card = _card("agent-1")
    await world.cards.commit_projection(card, mutation_id="m0", ttl_seconds=3600)
    before = len(await world.written())
    assert await world.cards.claim_transition(
        "agent-1", mutation_id="m1", expected_revision=1, ttl_seconds=30, card_kind=CARD_KIND_CONNECTOR)
    assert (await world.written())[before:] == [_change("agent-1")]
    await world.redis.delete(world.cards.card_key("agent-1"))  # the marker ran out
    newer = replace(card, card_revision=2)
    assert await world.cards.restore_projection(newer, ttl_seconds=3600)  # a read filled the cache
    assert not await world.cards.commit_projection(newer, mutation_id="m1", ttl_seconds=3600)
    assert not await world.cards.reconcile_projection("agent-1", durable_revision=2, authority=newer, ttl_seconds=3600)
    assert (await world.written())[before:] == [_change("agent-1")]


async def test_a_claim_names_a_control_card_as_the_control_and_an_unsaid_kind_both_ways(world):
    for access_id in ("control-1", "unsaid-1"):
        await world.cards.commit_projection(_card(access_id), mutation_id="m0", ttl_seconds=3600)
    before = len(await world.written())
    assert await world.cards.claim_transition(
        "control-1", mutation_id="m1", expected_revision=1, ttl_seconds=30, card_kind=CARD_KIND_CONTROL)
    assert await world.cards.claim_transition("unsaid-1", mutation_id="m2", expected_revision=1, ttl_seconds=30)
    assert not await world.cards.claim_transition("unsaid-1", mutation_id="m3", expected_revision=1, ttl_seconds=30)
    assert (await world.written())[before:] == [
        _change(control="control-1"), _change("unsaid-1"), _change(control="unsaid-1")]


async def test_two_cards_ended_together_both_end_in_the_stream(world):
    pair = (_card("control-1"), _card("agent-1"))
    for card in pair:
        await world.cards.commit_projection(card, mutation_id="m0", ttl_seconds=3600)
    await world.redis.set(world.cards.projection_epoch_key(), "run")
    if not await world.cards.claim_lifecycle(pair, mutation_id="m1"):
        pytest.skip("this Redis does not admit the paired transition")
    assert await world.cards.finish_lifecycle(pair, mutation_id="m1")
    assert (await world.written())[-2:] == [_change("control-1", ended="1"), _change("agent-1", ended="1")]


async def test_a_control_card_ended_with_its_card_is_named_as_a_control(world):
    pair = (_card("control-1", kind=CARD_KIND_CONTROL), _card("agent-1"))
    for card in pair:
        await world.cards.commit_projection(card, mutation_id="m0", ttl_seconds=3600)
    await world.redis.set(world.cards.projection_epoch_key(), "run")
    if not await world.cards.claim_lifecycle(pair, mutation_id="m1"):
        pytest.skip("this Redis does not admit the paired transition")
    await world.heard()
    assert await world.cards.finish_lifecycle(pair, mutation_id="m1")
    assert (await world.written())[-2:] == [_change(control="control-1"), _change("agent-1", ended="1")]
    assert await world.heard() == [{}, {"access_id": "agent-1"}]


async def test_the_stream_keeps_changes_by_age_never_by_count(world):
    stream = authority_changes_stream(**world.scope)
    old = int(time.time() * 1000) - (CHANGES_KEPT_SECONDS + 120) * 1000
    await world.redis.xadd(stream, _change("old"), id=f"{old}-0")
    for n in range(300):
        await _entry(world, f"agent-{n}")
    left = await world.written()
    assert len(left) >= 300 and left[-300:] == [_change(f"agent-{n}") for n in range(300)]
    # Redis trims whole nodes of the stream, so the old entry goes once a node holds only older ones.
    await world.redis.xtrim(stream, minid=f"{old + 1}-0", approximate=False)
    assert _change("old") not in await world.written()


class _Clock:
    def __init__(self):
        self.now = 1000.0

    def __call__(self):
        return self.now


async def _reader(world, clock=None):
    reader = AuthorityChangeReader(world.redis, **world.scope, clock=clock or _Clock())
    assert (await reader.read(block_ms=1)).changes == ()
    return reader


async def test_a_reader_reads_on_from_where_it_stopped_and_only_what_came_after_its_start(world):
    await _entry(world, "before")
    reader = await _reader(world)
    assert reader.takes_commands()
    await _entry(world, "agent-1", ended=True)
    await _entry(world, control="control-1")
    batch = await reader.read(block_ms=1)
    assert batch.changes == (AuthorityChange(card="agent-1", ended=True), AuthorityChange(control="control-1"))
    assert not batch.close_all
    assert (await reader.read(block_ms=1)).changes == ()


async def test_a_reader_that_has_not_read_for_a_while_lets_no_command_act(world):
    clock = _Clock()
    reader = await _reader(world, clock)
    clock.now += CHANGES_STALE_SECONDS + 0.5
    assert not reader.takes_commands()
    assert not (await reader.read(block_ms=1)).close_all
    assert reader.takes_commands()


async def test_a_reader_that_may_have_missed_a_trimmed_change_closes_every_connection(world):
    clock = _Clock()
    reader = await _reader(world, clock)
    clock.now += CHANGES_GAP_SECONDS + 1
    await _entry(world, "agent-1")
    batch = await reader.read(block_ms=1)
    assert batch.close_all and batch.changes == ()
    assert not (await reader.read(block_ms=1)).close_all


async def _restarted(world, monkeypatch):
    """From now on Redis answers as another run, with no error on the way: the client reconnected by itself."""
    info = world.redis.info

    async def another_run(section=None):
        found = dict(await info(section))
        found["run_id"] = "another-run"
        return found

    monkeypatch.setattr(world.redis, "info", another_run)


async def test_a_reader_closes_every_connection_after_redis_was_restarted_without_an_error(world, monkeypatch):
    reader = await _reader(world)
    assert not (await reader.read(block_ms=1)).close_all
    await _restarted(world, monkeypatch)
    await _entry(world, "agent-1")
    batch = await reader.read(block_ms=1)
    assert batch.close_all
    assert reader.takes_commands()
    assert not (await reader.read(block_ms=1)).close_all


async def test_a_reader_lets_no_command_act_after_a_redis_error_until_it_read_again(world, monkeypatch):
    reader = await _reader(world)

    async def broken(*_, **__):
        raise ConnectionError("private detail")

    with monkeypatch.context() as patch:
        patch.setattr(world.redis, "xread", broken)
        with pytest.raises(ConnectionError):
            await reader.read(block_ms=1)
    assert not reader.takes_commands()
    await _restarted(world, monkeypatch)
    assert (await reader.read(block_ms=1)).close_all
    assert reader.takes_commands()


async def test_a_reader_that_lost_redis_but_found_the_same_run_closes_nothing(world, monkeypatch):
    reader = await _reader(world)
    async def broken(*_, **__):
        raise ConnectionError("private detail")
    with monkeypatch.context() as patch:
        patch.setattr(world.redis, "xread", broken)
        with pytest.raises(ConnectionError):
            await reader.read(block_ms=1)
    await _entry(world, "agent-1")
    batch = await reader.read(block_ms=1)
    assert not batch.close_all and batch.changes == (AuthorityChange(card="agent-1"),)


async def test_a_close_found_before_a_failed_read_is_still_given(world, monkeypatch):
    clock = _Clock()
    reader = await _reader(world, clock)
    clock.now += CHANGES_GAP_SECONDS + 1
    async def broken(*_, **__):
        raise ConnectionError("private detail")
    with monkeypatch.context() as patch:
        patch.setattr(world.redis, "xread", broken)
        with pytest.raises(ConnectionError):
            await reader.read(block_ms=1)
    assert not reader.takes_commands()
    assert (await reader.read(block_ms=1)).close_all


async def test_a_change_exists_only_with_its_entry(world):
    stream = authority_changes_stream(**world.scope)
    await world.redis.set(stream, "not a stream")  # a damaged key cannot make the entry fail after the change
    assert await world.cards.commit_projection(_card("agent-1"), mutation_id="m1", ttl_seconds=3600)
    assert (await world.cards.read("agent-1")).authority is not None
    assert await world.written() == [_change("agent-1")]
    # A transition that changes nothing writes nothing.
    assert not await world.cards.commit_projection(_card("agent-1"), mutation_id="m2", ttl_seconds=3600)
    assert await world.written() == [_change("agent-1")]


async def test_a_failed_change_leaves_no_entry_and_no_change(world, monkeypatch):
    await world.cards.commit_projection(_card("agent-1"), mutation_id="m1", ttl_seconds=3600)
    before = await world.redis.get(world.cards.card_key("agent-1"))
    eval_ = world.redis.eval

    async def cut(script, *args):
        # The script would run whole or not at all; here it does not run, as a lost connection before it ran.
        raise ConnectionError("private detail")

    monkeypatch.setattr(world.redis, "eval", cut)
    with pytest.raises(ConnectionError):
        await world.cards.commit_tombstone("agent-1", card_revision=2, mutation_id="m2", ttl_seconds=60)
    monkeypatch.setattr(world.redis, "eval", eval_)
    assert await world.redis.get(world.cards.card_key("agent-1")) == before
    assert await world.written() == [_change("agent-1")]


async def test_the_entry_is_in_the_same_script_as_the_change(world, monkeypatch):
    sent = []
    eval_ = world.redis.eval

    async def seen(script, numkeys, *args):
        sent.append((script, numkeys, args))
        return await eval_(script, numkeys, *args)

    monkeypatch.setattr(world.redis, "eval", seen)
    monkeypatch.setattr(world.redis, "xadd", None)  # nothing writes the stream outside a script
    assert await world.cards.commit_tombstone(
        "agent-1", card_revision=2, mutation_id="m2", ttl_seconds=60, card_kind=CARD_KIND_CONNECTOR)
    control = SimpleNamespace(control_id="control-1", revision=1, to_dict=lambda: {"control_id": "control-1"})
    assert await world.controls.commit_projection(control, mutation_id="m3")
    assert [args[numkeys - 1] for _, numkeys, args in sent] == [authority_changes_stream(**world.scope)] * 2
    assert all("XADD" in script for script, _, _ in sent)
    assert await world.written() == [_change("agent-1", ended="1"), _change(control="control-1")]


async def test_a_redis_that_cannot_publish_does_not_fail_the_change_and_keeps_its_entry(world, caplog, monkeypatch):
    async def refuse(*_):
        raise ConnectionError("private detail")

    monkeypatch.setattr(world.redis, "publish", refuse)
    assert await world.cards.commit_projection(_card("agent-1"), mutation_id="m1", ttl_seconds=3600)
    assert await world.written() == [_change("agent-1")]
    assert "private detail" not in caplog.text and "change not announced" in caplog.text
