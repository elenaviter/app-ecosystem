# SPDX-License-Identifier: MIT
"""A check that names its operations: Redis sends only those, and the answer is the one of the whole list."""

from __future__ import annotations

import dataclasses
import json
import random

import pytest

from connection_hub.delegated_credentials.agent_capability_policy import AGENT_CAPABILITY_METADATA_PROPERTY
from connection_hub.delegated_credentials.application_operation_policy import (
    ADMIN_ROLE, APPLICATION_API_RESOURCE, APPLICATION_OPERATIONS_PROPERTY, PAID_ROLE, REGISTERED_ROLE,
)
from connection_hub.delegated_credentials.cache_io import unpack_cache_value
from connection_hub.delegated_credentials.cards import cache as cache_module
from connection_hub.delegated_credentials.cards.model import CardAuthority, CheckedCard, NamedServiceSelection
from connection_hub.delegated_credentials.live_grant import (
    LiveGrantCardError, OperationNotAsked, resolve_live_grant_composition, resolve_live_grant_for,
)
from connection_hub.delegated_credentials.resource_operations import operations_for_resource

from test_control_hierarchy import OTHER, RESOURCE, binding, caller, control
from test_w918_project_mcp_family import CONNECTOR_A, agent, policy, project_control
from test_packed_card_records import OPERATIONS, PERSON, pytestmark, world  # noqa: F401

SERVICES = {"namespaces": {"space": {"tools": {"call": {"operations": {"get": {}, "put": {}}}}}}}
NAMES = ("read", "read.all", "ead", "write", "a.b", "a%.b", "ends[", "ä-name")
ROLES = (REGISTERED_ROLE, PAID_ROLE, ADMIN_ROLE)


async def _ask(world, *operations):
    return await resolve_live_grant_for(world.redis, **world.scope, access_id=PERSON, operations=operations)


async def _sent(world, *, asked):
    """What Redis sends for one check, by Card."""
    seen = []
    decode = cache_module.DelegatedCardRuntimeCache._decode_for_check

    async def spy(self, access_id, raw, **options):
        seen.append(raw)
        return await decode(self, access_id, raw, **options)

    with pytest.MonkeyPatch.context() as patch:
        patch.setattr(cache_module.DelegatedCardRuntimeCache, "_decode_for_check", spy)
        in_run, _ = await world.cache.read_chain_in_current_run(PERSON, max_cards=9, asked=asked)
    assert in_run
    return [json.loads(raw) for raw in seen], sum(map(len, seen))


async def test_only_the_named_operations_leave_redis_from_the_second_check_on(world):
    person = dataclasses.replace(world.person, label="a label", provenance={"made": "by hand"},
                                 named_services=SERVICES,
                                 named_service_operations=NamedServiceSelection.exact({RESOURCE: {"space": ("get",)}}))
    for card in (person, world.child, world.parent):
        await world.put(card)
    whole, size = await _sent(world, asked=None)
    first, _ = await _sent(world, asked=["*", OPERATIONS[3]])
    assert first == whole
    second, smaller = await _sent(world, asked=["*", OPERATIONS[3], "not.held"])
    assert [set(record) for record in second] == [{"kind", "card_revision", "control_id", "rest", "who", "ops"}] * 3
    assert second[0]["ops"] == {RESOURCE: OPERATIONS[3]} and all(record["rest"] is True for record in second)
    assert not set(unpack_cache_value(second[0]["who"])) & {
        "label", "provenance", "named_services", "named_service_operations", "operations", "resource_operations", "resource_acceptance"}
    assert smaller < size * 0.7
    # Every other reader still gets what it got, and the stored Card is the same Card.
    assert (await _sent(world, asked=None))[0][0]["check"] == whole[0]["check"]
    assert (await world.cache.read(PERSON)).authority == person


async def test_nobody_who_asks_for_the_whole_list_changes_a_record(world):
    for card in world.chain:
        await world.put(card)
    before = [await world.raw(card) for card in world.chain]
    await world.check()
    assert [await world.raw(card) for card in world.chain] == before
    assert all("who" not in record and "ops" not in record for record in before)


async def test_preparing_a_record_keeps_its_end_and_never_undoes_a_change(world, monkeypatch):
    for card in world.chain:
        await world.put(card, ex=100)
    newer = dataclasses.replace(world.person, card_revision=world.person.card_revision + 1, resource_operations={})
    repack = cache_module.DelegatedCardRuntimeCache._repack

    async def changed_meanwhile(self, authority, raw, **options):
        if authority.access_id == PERSON:
            await world.put(newer, ex=100)
        await repack(self, authority, raw, **options)

    with monkeypatch.context() as patch:
        patch.setattr(cache_module.DelegatedCardRuntimeCache, "_repack", changed_meanwhile)
        await _ask(world, "inspect")
    assert "who" not in await world.raw(world.person)
    assert (await world.cache.read(PERSON)).authority == newer
    await _ask(world, "inspect")
    for card in world.chain:
        assert "who" in await world.raw(card)
        assert 0 < await world.redis.ttl(world.cache.card_key(card.access_id)) <= 100


def _random_card(rng, card, *, is_control):
    """The same Card with operations, grants, modes and roles nobody chose on purpose."""
    resources = [name for name in (RESOURCE, OTHER, "https://*.example.test/mcp", APPLICATION_API_RESOURCE)
                 if rng.random() < 0.7]
    operations = {resource: tuple(sorted(rng.sample((*NAMES, *(["*"] if rng.random() < (0.03 if is_control else 0.3) else [])),
                                                    rng.randint(0, len(NAMES))))) for resource in resources}
    properties = dict(card.properties)  # a Control's mark that it is an exact snapshot
    if APPLICATION_API_RESOURCE in resources and rng.random() < 0.8:
        properties[APPLICATION_OPERATIONS_PROPERTY] = {
            "schema": "kdcube.application_operations.v2", "mode": "selected", "default_role": rng.choice(ROLES),
            "operation_roles": {name: rng.choice(ROLES) for name in operations[APPLICATION_API_RESOURCE]
                                if rng.random() < 0.4}}
    if is_control and rng.random() < 0.5:
        properties["service_composition_modes"] = {name: rng.choice(("and", "or")) for name in resources}
    selection = NamedServiceSelection.exact({RESOURCE: {"space": ("get",)}})
    if rng.random() < 0.1:
        selection = rng.choice((NamedServiceSelection.unknown(), NamedServiceSelection.from_stored(
            {RESOURCE: {"space": ["*"]}}, present=True), NamedServiceSelection.exact({RESOURCE: {"space": ("gone",)}})))
    grants = {resource: (rng.choice(ROLES),) if resource == APPLICATION_API_RESOURCE
              else tuple(rng.sample(("read", "admin"), rng.randint(1, 2))) for resource in resources}
    return dataclasses.replace(
        card, resource_operations=operations, resource_grants=grants, properties=properties,
        named_service_operations=selection, named_services=SERVICES,
        **({"composition_mode": rng.choice(("and", "or"))} if is_control else {}))


async def test_the_answer_is_always_the_one_of_the_whole_list(world):
    rng, refused, allowed, seen_star = random.Random(1219), 0, 0, 0
    for _ in range(250):
        parent = _random_card(rng, world.parent, is_control=True)
        child = _random_card(rng, dataclasses.replace(world.child, control_card=binding(parent)), is_control=True)
        person = _random_card(rng, dataclasses.replace(world.person, control_card=binding(child)), is_control=False)
        for card in (person, child, parent):
            await world.put(card, for_asked_card(card) if rng.random() < 0.7 else None)
        asked = rng.sample(NAMES, rng.randint(0, 3))
        try:
            whole = (await world.check()).effective_card
        except LiveGrantCardError as exc:
            refused += 1
            for _ in range(2):
                with pytest.raises(LiveGrantCardError, match=f"^{exc.reason}$"):
                    await _ask(world, *asked)
            continue
        for _ in range(2):
            answer = await _ask(world, *asked)
            assert answer.resource_grants == whole.resource_grants
            for resource in (RESOURCE, OTHER, "*"):
                expected = tuple(name for name in operations_for_resource(whole.resource_operations, resource)
                                 if name in asked or name == "*")
                assert answer.operations_among(asked, resource=resource) == expected
                allowed += len(expected)
                seen_star += "*" in expected
            assert answer.resource_operations_among(asked) == {
                resource: tuple(name for name in names if name in asked or name == "*")
                for resource, names in whole.resource_operations.items()}
            policy = whole.properties.get(APPLICATION_OPERATIONS_PROPERTY)
            for name in asked:
                mine = answer.application_policy_for(name)
                assert (mine is None) == (policy is None)
                if policy is not None and name in operations_for_resource({"*": whole.resource_operations["*"]}, "*"):
                    assert (mine["default_role"], mine["operation_roles"].get(name)) == (
                        policy["default_role"], policy["operation_roles"].get(name))
    assert 0 < refused < 200 and allowed > 200 and seen_star > 20  # the Cards above were of all kinds


def for_asked_card(card):
    return cache_module._encode_card(card, for_asked=True)


async def test_what_was_not_asked_is_an_error_and_never_a_no(world):
    for card in world.chain:
        await world.put(card, for_asked_card(card))
    answer = await _ask(world, "inspect")
    assert answer.operations_among(["inspect"], resource=RESOURCE) == ("inspect",)
    for question in (lambda: answer.operations_among([OPERATIONS[0]], resource=RESOURCE),
                     lambda: answer.operations_among(["inspect", "other"], resource=RESOURCE),
                     lambda: answer.resource_operations_among(["inspect", "other"]),
                     lambda: answer.application_policy_for(OPERATIONS[0])):
        with pytest.raises(OperationNotAsked):
            question()
    for name in ("operations", "resource_operations", "named_services", "named_service_operations", "account_scope",
                 "label", "provenance"):
        assert not hasattr(answer, name)
    with pytest.raises(ValueError):
        await _ask(world, " ")


async def test_the_next_check_after_a_change_is_decided_by_it(world):
    for card in world.chain:
        await world.put(card, for_asked_card(card))
    assert (await _ask(world, "inspect")).operations_among(["inspect"], resource=RESOURCE) == ("inspect",)
    await world.put(dataclasses.replace(world.parent, resource_operations={RESOURCE: ()}))
    assert (await _ask(world, "inspect")).operations_among(["inspect"], resource=RESOURCE) == ()
    assert await world.cache.commit_tombstone(
        world.child.access_id, card_revision=world.child.card_revision + 1, mutation_id="m1", ttl_seconds=60)
    with pytest.raises(LiveGrantCardError):
        await _ask(world, "inspect")



WRITERS = {
    "commit": lambda cache, card: cache.commit_projection(card, mutation_id="m1", ttl_seconds=3600),
    "restore": lambda cache, card: cache.restore_projection(card, ttl_seconds=3600),
    "reconcile": lambda cache, card: cache.reconcile_projection(
        card.access_id, durable_revision=card.card_revision, authority=card, ttl_seconds=3600),
}


@pytest.mark.parametrize("writer", sorted(WRITERS))
async def test_every_writer_writes_the_short_form_so_the_first_check_after_a_change_gets_it(world, writer):
    for card in world.chain:
        await world.put(card, for_asked_card(card))
    before = (await _ask(world, "inspect")).operations_among(["inspect"], resource=RESOURCE)
    narrowed = dataclasses.replace(world.parent, card_revision=world.parent.card_revision + 1,
                                   resource_operations={RESOURCE: ()})
    assert await WRITERS[writer](world.cache, narrowed)
    sent, _ = await _sent(world, asked=["inspect"])
    assert not any("check" in record for record in sent)
    assert before == ("inspect",)
    assert (await _ask(world, "inspect")).operations_among(["inspect"], resource=RESOURCE) == ()


async def test_a_short_form_of_another_revision_is_decided_from_the_whole_card_never_from_it(world):
    for card in world.chain:
        await world.put(card, for_asked_card(card))
    wider = dataclasses.replace(world.parent, resource_operations={RESOURCE: ("inspect", "write")})
    current = dataclasses.replace(world.parent, card_revision=world.parent.card_revision + 1)
    stale = json.loads(for_asked_card(wider))
    await world.put(current, json.dumps({**json.loads(for_asked_card(current)), "who": stale["who"], "ops": stale["ops"]}))
    answer = await _ask(world, "inspect", "write")
    assert answer.operations_among(["inspect", "write"], resource=RESOURCE) == ("inspect",)

@pytest.mark.parametrize("damage", [
    {"ops": {}}, {"ops": []}, {"ops": {RESOURCE: 7}}, {"ops": {RESOURCE: None}}, {"who": "x"}, {"who": ""}, {"who": 7},
], ids=repr)
async def test_a_damaged_short_form_is_answered_from_the_whole_list(world, damage):
    for card in world.chain:
        await world.put(card, for_asked_card(card))
    await world.put(world.person, json.dumps({**await world.raw(world.person), **damage}))
    await world.put(world.parent, json.dumps({**await world.raw(world.parent), **damage}))
    assert (await _ask(world, "inspect")).operations_among(["inspect"], resource=RESOURCE) == ("inspect",)


@pytest.mark.parametrize("damage", [
    {"control_id": "ctl_other_0123456789"}, {"card_revision": 99}, {"rest": ""},
], ids=repr)
async def test_a_damaged_record_allows_nothing(world, damage):
    for card in world.chain:
        await world.put(card, for_asked_card(card))
    record = {**await world.raw(world.person), **damage}
    await world.put(world.person, json.dumps(record))
    with pytest.raises(LiveGrantCardError):
        await _ask(world, "inspect")


async def test_an_operation_that_cannot_be_searched_is_read_from_the_whole_list(world):
    odd = dataclasses.replace(world.parent, resource_operations={RESOURCE: ("inspect", "two\nlines")})
    for card in (world.person, world.child, odd):
        await world.put(card)
    for _ in range(2):
        assert (await _ask(world, "two\nlines", "inspect")).operations_among(
            ["two\nlines", "inspect"], resource=RESOURCE) == ("inspect", "two\nlines")
    assert "who" not in await world.raw(odd)


async def test_a_card_that_is_always_read_whole_is_looked_at_once(world, monkeypatch):
    odd = dataclasses.replace(world.person, named_service_operations=NamedServiceSelection.unknown())
    for card in (odd, world.child, world.parent):
        await world.put(card)
    prepared = []
    prepare = cache_module.DelegatedCardRuntimeCache._prepare_for_asked

    async def counted(self, access_id):
        prepared.append(access_id)
        await prepare(self, access_id)

    monkeypatch.setattr(cache_module.DelegatedCardRuntimeCache, "_prepare_for_asked", counted)
    for _ in range(3):
        await _ask(world, "inspect")
    assert sorted(prepared) == sorted(card.access_id for card in world.chain)


async def test_a_descriptor_control_is_decided_on_the_whole_list(world, monkeypatch):
    parent = dataclasses.replace(world.parent, properties={
        **world.parent.properties, AGENT_CAPABILITY_METADATA_PROPERTY: {"entries": {}}})
    for card in (world.person, world.child, parent):
        await world.put(card, for_asked_card(card))
    reads = []
    read = cache_module.DelegatedCardRuntimeCache.read_chain_in_current_run

    async def counted(self, access_id, **options):
        reads.append(options.get("asked"))
        return await read(self, access_id, **options)

    monkeypatch.setattr(cache_module.DelegatedCardRuntimeCache, "read_chain_in_current_run", counted)
    assert (await _ask(world, "inspect")).operations_among(["inspect"], resource=RESOURCE) == ("inspect",)
    assert len(reads) == 2 and reads[0] and reads[1] is None


async def test_an_open_ended_selection_is_never_put_aside(world):
    every = {"namespaces": {"space": {"tools": {"call": {"operations": {"*": {}}}}}}}
    control = dataclasses.replace(world.parent, named_services=every,
                                  named_service_operations=NamedServiceSelection.exact({RESOURCE: {"space": ("*",)}}))
    for card in (world.person, world.child, control):
        await world.put(card, for_asked_card(card))
    with pytest.raises(LiveGrantCardError, match="control_card_exact_snapshot_required"):
        await _ask(world, "inspect")


async def test_a_limit_on_the_number_of_tools_counts_all_of_them(world):
    parent = project_control("on")
    card = dataclasses.replace(agent(parent, tools=("search", "fetch", "send")), access_id=PERSON)
    for record in (card, parent):
        await world.put(record, for_asked_card(record))

    async def ask(limit):
        return await resolve_live_grant_for(world.redis, **world.scope, access_id=PERSON, operations=["search"],
                                            project_families=policy(max_tools_per_resource=limit))

    assert (await ask(3)).operations_among(["search"], resource=CONNECTOR_A) == ("search",)
    with pytest.raises(LiveGrantCardError, match="project_resource_family_tool_limit"):
        await ask(2)
