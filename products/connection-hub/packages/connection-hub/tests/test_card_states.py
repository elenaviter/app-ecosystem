# SPDX-License-Identifier: MIT
"""Many Cards, one question: who has news. What Redis cannot say is never left out, and never called ended."""

from __future__ import annotations

import asyncio
import dataclasses
import json

import pytest

from connection_hub.delegated_credentials import card_states as module
from connection_hub.delegated_credentials.card_states import CardNews, card_states
from connection_hub.delegated_credentials.cards.store import CardStorageError
from connection_hub.delegated_credentials.controls.hierarchy import MAX_CONTROL_DEPTH

from test_control_hierarchy import binding, control
from test_packed_card_records import PERSON, _older, _packed, pytestmark, world  # noqa: F401

UNKNOWN, ENDED = CardNews("unknown"), CardNews("ended")
LINKS = pytest.mark.parametrize("link", [0, 1, 2], ids=["card", "control", "control-above"])


async def _ask(world, marks):
    states = await card_states(world.redis, **world.scope, marks=marks)
    assert states.ready
    return dict(states.news)


@pytest.fixture
async def known(world):  # noqa: F811
    """The world after the first answer: every record is there, and the caller holds the mark."""
    for card in world.chain:
        await world.put(card)
    world.marks = {PERSON: (await _ask(world, {PERSON: ""}))[PERSON].mark}
    return world


async def test_the_first_answer_gives_the_mark_and_the_next_one_is_silent(known):
    assert len(known.marks[PERSON]) == module.MARK_LENGTH
    assert await _ask(known, known.marks) == {}
    assert await _ask(known, {PERSON: ""}) == {PERSON: CardNews("changed", known.marks[PERSON])}


@LINKS
async def test_an_edit_anywhere_in_the_chain_is_news_once(known, link):
    card = known.chain[link]
    newer = dataclasses.replace(card, card_revision=card.card_revision + 1)
    assert await known.cache.commit_projection(newer, mutation_id="m", ttl_seconds=3600)
    (news,) = (await _ask(known, known.marks)).values()
    assert news.state == "changed" and news.mark not in ("", known.marks[PERSON])
    assert await _ask(known, {PERSON: news.mark}) == {}


@LINKS
async def test_a_withdrawal_anywhere_in_the_chain_is_ended_and_unknown_after_its_mark_is_gone(known, link):
    card = known.chain[link]
    assert await known.cache.commit_tombstone(
        card.access_id, card_revision=card.card_revision + 1, mutation_id="m", ttl_seconds=1)
    assert await _ask(known, known.marks) == {PERSON: ENDED}
    await asyncio.sleep(1.2)
    assert await _ask(known, known.marks) == {PERSON: UNKNOWN}


@LINKS
async def test_an_expired_or_lost_record_is_unknown_never_ended_and_never_silent(known, link):
    await known.put(known.chain[link], px=40)
    assert await _ask(known, known.marks) == {}
    await asyncio.sleep(0.1)
    assert await _ask(known, known.marks) == {PERSON: UNKNOWN}
    await known.put(known.chain[link])  # what the caller's own check does for a Card that is still valid
    assert await _ask(known, known.marks) == {}


@LINKS
@pytest.mark.parametrize("raw", [
    _older, _packed,
    lambda card: json.dumps({"kind": "updating", "card_revision": card.card_revision, "mutation_id": "m"}),
    lambda card: "not json", lambda card: "[]", lambda card: "{}", lambda card: json.dumps({"kind": "card"}),
], ids=["plain", "one-part", "being-saved", "not-json", "list", "empty", "no-parts"])
async def test_a_record_that_is_no_card_of_today_is_unknown(known, link, raw):
    await known.put(known.chain[link], raw(known.chain[link]))
    assert await _ask(known, known.marks) == {PERSON: UNKNOWN}


@pytest.mark.parametrize("missing", ["check", "rest", "control_id", "card_revision"])
async def test_a_record_without_a_field_is_unknown(known, missing):
    record = await known.raw(known.person)
    del record[missing]
    await known.put(known.person, json.dumps(record))
    assert await _ask(known, known.marks) == {PERSON: UNKNOWN}


async def test_controls_in_a_circle_are_unknown_and_the_longest_chain_is_not(known):
    circle = dataclasses.replace(known.parent, control_card=binding(known.child))
    await known.put(circle)
    assert await _ask(known, known.marks) == {PERSON: UNKNOWN}
    for length, expected in ((MAX_CONTROL_DEPTH, "changed"), (MAX_CONTROL_DEPTH + 1, "unknown")):
        above = None
        for n in range(length):
            above = control(f"ctl_level_{n:010d}", [], "and") if above is None else dataclasses.replace(
                control(f"ctl_level_{n:010d}", [], "and"), control_card=binding(above))
            await known.put(above)
        await known.put(dataclasses.replace(known.person, control_card=binding(above)))
        assert (await _ask(known, known.marks))[PERSON].state == expected


async def test_more_cards_than_one_script_takes_each_get_their_own_answer(known, monkeypatch):
    monkeypatch.setattr(module, "MAX_CARDS_PER_SCRIPT", 3)
    cards = [dataclasses.replace(known.person, access_id=f"aut_{n:016x}") for n in range(8)]
    for card in cards:
        await known.put(card)
    first = await _ask(known, {card.access_id: "" for card in cards})
    marks = {access_id: news.mark for access_id, news in first.items()}
    assert len(set(marks.values())) == 8 and await _ask(known, marks) == {}
    await known.redis.delete(known.cache.card_key(cards[4].access_id))
    await known.cache.commit_tombstone(cards[7].access_id, card_revision=9, mutation_id="m", ttl_seconds=60)
    assert await _ask(known, marks) == {cards[4].access_id: UNKNOWN, cards[7].access_id: ENDED}
    # Another Card's mark is never "unchanged" for this one.
    swapped = {cards[0].access_id: marks[cards[1].access_id]}
    assert (await _ask(known, swapped))[cards[0].access_id].state == "changed"


async def test_a_first_question_names_a_missing_and_a_withdrawn_card_too(known):
    gone, missing = "aut_00000000000000aa", "aut_00000000000000bb"
    await known.cache.commit_tombstone(gone, card_revision=2, mutation_id="m", ttl_seconds=60)
    assert await _ask(known, {gone: "", missing: "", **known.marks}) == {gone: ENDED, missing: UNKNOWN}


@pytest.mark.parametrize("mark", [None, 7, "x", "\ud800", "A" * 40, "0" * 41, "0" * 40, "0" * 100_000])
async def test_a_mark_that_is_none_counts_as_no_mark_and_spoils_no_other_answer(known, mark):
    other = dataclasses.replace(known.person, access_id="aut_00000000000000ff")
    await known.put(other)
    news = await _ask(known, {**known.marks, other.access_id: mark})
    assert list(news) == [other.access_id] and news[other.access_id].state == "changed"
    assert await _ask(known, {**known.marks, other.access_id: news[other.access_id].mark}) == {}


@pytest.mark.parametrize("epoch", [None, "another-run"])
async def test_before_the_records_of_this_redis_run_are_checked_there_is_no_answer(known, epoch):
    key = known.cache.projection_epoch_key()
    await (known.redis.set(key, epoch) if epoch else known.redis.delete(key))
    states = await card_states(known.redis, **known.scope, marks=known.marks)
    assert (states.ready, dict(states.news)) == (False, {})


async def test_a_redis_that_does_not_answer_is_not_ready(known, monkeypatch):
    async def broken(_pipe):
        raise ConnectionError("gone")

    monkeypatch.setattr(module, "execute_epoch_transaction", broken)
    assert (await card_states(known.redis, **known.scope, marks=known.marks)).ready is False


async def test_only_access_ids_are_asked_about(known):
    assert await _ask(known, {}) == {}
    for access_id in ("x:y", "", f"{PERSON} ", f"\n{PERSON}"):
        with pytest.raises(CardStorageError):
            await card_states(known.redis, **known.scope, marks={**known.marks, access_id: ""})


async def test_a_key_of_another_redis_type_spoils_only_its_own_answer(known):
    odd = "aut_00000000000000cc"
    await known.redis.rpush(known.cache.card_key(odd), "x")
    assert await _ask(known, {odd: "", **known.marks}) == {odd: UNKNOWN}


async def test_the_answer_holds_nothing_of_a_card(known):
    news = (await _ask(known, {PERSON: ""}))[PERSON]
    assert {field.name for field in dataclasses.fields(news)} == {"state", "mark"}
    assert known.person.grantor_subject not in repr(news) and known.child.access_id not in repr(news)
