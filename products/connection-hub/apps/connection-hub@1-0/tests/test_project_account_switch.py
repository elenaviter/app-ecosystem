"""An agent's switch for the project's accounts outlives its Card and goes over to the agent that takes over."""

from __future__ import annotations

import asyncio
import os
import uuid
from types import SimpleNamespace

import pytest

from connection_hub.delegated_credentials.card_succession import PostgresCardSuccession, SucceedingCard
from connection_hub.delegated_credentials.cards.model import ControlCardBinding
from hub_services import hub_service

PostgresProjectAccountSwitch = hub_service("project_account_switch").PostgresProjectAccountSwitch


@pytest.fixture
def run():
    dsn = os.environ.get("CONNECTION_HUB_TEST_POSTGRES_DSN")
    if not dsn:
        pytest.skip("CONNECTION_HUB_TEST_POSTGRES_DSN is not set")
    asyncpg = pytest.importorskip("asyncpg")

    def go(test):
        async def inside():
            place = {"tenant": f"t{uuid.uuid4().hex[:8]}", "project": "p"}
            async with asyncpg.create_pool(dsn, min_size=1, max_size=4) as pool:
                switch = PostgresProjectAccountSwitch(pool=pool, **place)
                succession = PostgresCardSuccession(pool=pool, **place)
                await switch.ensure_schema()
                await switch.ensure_schema()   # a second start changes nothing
                await succession.ensure_schema()
                try:
                    await test(switch, succession)
                finally:
                    async with pool.acquire() as connection:
                        await connection.execute(f"DROP SCHEMA {switch._schema} CASCADE")
        asyncio.run(inside())
    return go


def of(name, *, owner="ben", access_id="", project="library"):
    return SimpleNamespace(grantor_subject=owner, client_id=f"agent-{name}", access_id=access_id or f"card-{name}",
                           control_card=ControlCardBinding(control_id="c", issuer_ref=project, issuer_kind="application"))


async def succeeds(succession, old, new):
    assert await succession.claim(
        predecessor_access_id=f"card-{old}", proof_access_id="card-proof", receipt=f"receipt-{new}",
        succeeding=SucceedingCard(access_id=f"card-{new}", project_ref="library", owner_subject="ben", machine="m",
                                  runtime="r", account_fingerprint="f"))


def test_the_choice_is_the_owners_and_stands_for_one_agent(run):
    async def test(switch, _succession):
        assert await switch.chosen(of("one")) is None
        await switch.choose(owner="ben", client_id="agent-one", on=False)
        assert await switch.chosen(of("one")) is False
        assert await switch.chosen(of("one", access_id="a-new-card")) is False   # a renewed Card
        assert await switch.chosen(of("two")) is None
        assert await switch.chosen(of("one", owner="ana")) is None
        await switch.choose(owner="ben", client_id="agent-one", on=True)
        assert await switch.chosen_of(owner="ben", cards=[("agent-one", "card-one", ""), ("agent-two", "card-two", "")]) == {
            "card-one": True}
    run(test)


def test_off_stays_off_through_every_change_of_agent(run):
    async def test(switch, succession):
        await switch.choose(owner="ben", client_id="agent-one", on=False)
        for old, new in (("one", "two"), ("two", "three")):
            await switch.keep_for_successor(of(old))
            await succeeds(succession, old, new)
            # The approval's own confirmation may be lost, so the switch doesn't wait for it.
            assert await switch.chosen(of(new)) is False
        await switch.choose(owner="ben", client_id="agent-one", on=True)   # later, for the old agent alone
        assert await switch.chosen(of("two")) is False
        await switch.choose(owner="ben", client_id="agent-three", on=True)
        assert await switch.chosen(of("three")) is True
    run(test)


def test_an_agent_nobody_ever_switched_stays_without_a_choice(run):
    async def test(switch, succession):
        await switch.choose(owner="ben", client_id="agent-other", on=False)
        await switch.keep_for_successor(of("one"))
        await succeeds(succession, "one", "two")
        assert await switch.chosen(of("two")) is None
    run(test)


def test_taking_all_out_of_one_project_counts_for_later_agents_until_the_next_word(run):
    async def test(switch, succession):
        await switch.choose(owner="ben", client_id="agent-one", on=True)
        await switch.choose_for_project(owner="ben", project_ref="library", on=False)
        assert [await switch.chosen(of(name)) for name in ("one", "a-later-one")] == [False, False]
        assert await switch.chosen(of("a-later-one", project="choir")) is None
        assert await switch.chosen(of("a-later-one", owner="ana")) is None
        assert (await switch.of_project(owner="ben", project_ref="library"), await switch.took_agents_out(owner="ben")) == (
            False, True)
        await switch.keep_for_successor(of("one"))
        await succeeds(succession, "one", "two")
        await switch.choose(owner="ben", client_id="agent-one", on=True)   # one agent back in
        assert [await switch.chosen(of(name)) for name in ("one", "two")] == [True, False]
        await switch.choose_for_project(owner="ben", project_ref="library", on=True)
        assert await switch.chosen(of("two")) is True and not await switch.took_agents_out(owner="ben")
    run(test)
