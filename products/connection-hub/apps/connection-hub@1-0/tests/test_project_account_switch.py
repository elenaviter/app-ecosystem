"""An agent's switch for the project's accounts outlives its Card and goes over to the agent that takes over."""

from __future__ import annotations

import asyncio
import os
import uuid
from types import SimpleNamespace

import pytest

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
            async with asyncpg.create_pool(dsn, min_size=1, max_size=4) as pool:
                switch = PostgresProjectAccountSwitch(pool=pool, tenant=f"t{uuid.uuid4().hex[:8]}", project="p")
                await switch.ensure_schema()
                await switch.ensure_schema()   # a second start changes nothing
                try:
                    await test(switch)
                finally:
                    async with pool.acquire() as connection:
                        await connection.execute(f"DROP SCHEMA {switch._schema} CASCADE")
        asyncio.run(inside())
    return go


def of(name, *, owner="ben", access_id="", project="library"):
    return SimpleNamespace(grantor_subject=owner, client_id=f"agent-{name}", access_id=access_id or f"card-{name}",
                           control_card=ControlCardBinding(control_id="c", issuer_ref=project, issuer_kind="application"))


async def replaces(switch, old, new, card=True):
    await switch.keep_no(owner="ben", earlier=of(old) if card else None, client_id=f"agent-{new}")


def test_the_choice_is_the_owners_and_stands_for_one_agent(run):
    async def test(switch):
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


def test_a_no_goes_over_to_every_later_agent(run):
    async def test(switch):
        await switch.choose(owner="ben", client_id="agent-one", on=False)
        for old, new in (("one", "two"), ("two", "three")):
            await replaces(switch, old, new)
            assert await switch.chosen(of(new)) is False
        await switch.choose(owner="ben", client_id="agent-one", on=True)   # later, for the old agent alone
        assert await switch.chosen(of("two")) is False
        await switch.choose(owner="ben", client_id="agent-three", on=True)
        await replaces(switch, "two", "three")   # the same call again: the owner's later word stays
        assert await switch.chosen(of("three")) is True
    run(test)


def test_only_a_no_goes_over(run):
    async def test(switch):
        await switch.choose(owner="ben", client_id="agent-other", on=False)
        await replaces(switch, "one", "two")
        assert await switch.chosen(of("two")) is None   # nobody ever said a word about the first
        await switch.choose(owner="ben", client_id="agent-one", on=True)
        await replaces(switch, "one", "three")
        assert await switch.chosen(of("three")) is None
    run(test)


def test_a_word_about_all_in_one_project_does_not_follow_the_agent_into_another(run):
    async def test(switch):
        assert not await switch.said_no(owner="ben")
        await switch.choose_for_project(owner="ben", project_ref="library", on=False)
        assert not await switch.said_no(owner="ben")   # nothing to carry over
        await replaces(switch, "one", "two")
        assert await switch.chosen(of("two")) is False   # the project's word reaches it by itself
        assert await switch.chosen(of("two", project="choir")) is None
        await switch.choose(owner="ben", client_id="agent-one", on=False)
        assert await switch.said_no(owner="ben") and not await switch.said_no(owner="ana")
        await switch.choose(owner="ben", client_id="agent-one", on=True)
        assert not await switch.said_no(owner="ben")
    run(test)


def test_when_the_earlier_card_is_gone_any_no_to_one_agent_counts(run):
    async def test(switch):
        await replaces(switch, "gone", "two", card=False)
        assert await switch.chosen(of("two")) is None
        await switch.choose(owner="ana", client_id="agent-hers", on=False)
        await replaces(switch, "gone", "two", card=False)
        assert await switch.chosen(of("two")) is None
        await switch.choose(owner="ben", client_id="agent-gone", on=False)
        await replaces(switch, "gone", "two", card=False)
        assert await switch.chosen(of("two")) is False
    run(test)


def test_what_the_owner_says_in_the_same_moment_is_the_later_word(run):
    async def test(switch):
        await switch.choose(owner="ben", client_id="agent-one", on=False)
        last_no = switch._last_no

        async def then_the_owner_speaks(*asked):
            found = await last_no(*asked)
            await switch.choose_for_project(owner="ben", project_ref="library", on=True)
            return found
        switch._last_no = then_the_owner_speaks
        await replaces(switch, "one", "two")
        switch._last_no = last_no
        assert await switch.chosen(of("two")) is True   # said after the no that was carried over
    run(test)


def test_taking_all_out_of_one_project_counts_for_later_agents_until_the_next_word(run):
    async def test(switch):
        await switch.choose(owner="ben", client_id="agent-one", on=True)
        await switch.choose_for_project(owner="ben", project_ref="library", on=False)
        assert [await switch.chosen(of(name)) for name in ("one", "a-later-one")] == [False, False]
        assert await switch.chosen(of("a-later-one", project="choir")) is None
        assert await switch.chosen(of("a-later-one", owner="ana")) is None
        assert (await switch.of_project(owner="ben", project_ref="library"), await switch.took_agents_out(owner="ben")) == (
            False, True)
        await replaces(switch, "one", "two")
        await switch.choose(owner="ben", client_id="agent-one", on=True)   # one agent back in
        assert [await switch.chosen(of(name)) for name in ("one", "two")] == [True, False]
        await switch.choose_for_project(owner="ben", project_ref="library", on=True)
        assert await switch.chosen(of("two")) is True and not await switch.took_agents_out(owner="ben")
    run(test)


def test_what_an_approval_may_say_before_the_agent_is_in_a_project(run):
    async def test(switch):
        async def said(name="one", owner="ben"):
            return await switch.said_about(owner=owner, client_id=f"agent-{name}")
        assert await said() == {"on": True, "opposite_in": []}
        await switch.choose_for_project(owner="ben", project_ref="library", on=False)
        await switch.choose_for_project(owner="ben", project_ref="school", on=True)
        assert await said() == {"on": True, "opposite_in": ["library"]}
        await switch.choose(owner="ben", client_id="agent-one", on=False)
        assert await said() == {"on": False, "opposite_in": []}, "the earlier yes for the school doesn't lift it"
        await switch.choose_for_project(owner="ben", project_ref="school", on=True)
        assert await said() == {"on": False, "opposite_in": ["school"]}
        assert await said("two") == {"on": True, "opposite_in": ["library"]}
        assert await said(owner="ana") == {"on": True, "opposite_in": []}
        for project in ("library", "school", "museum"):   # the same answer as the one that counts at each call
            word = await said()
            assert (word["on"] != (project in word["opposite_in"])) == (
                await switch.chosen(of("one", project=project)) is not False)
    run(test)


def test_a_waiting_request_carries_the_word_and_is_shown_without_it_when_it_cannot_be_read(monkeypatch):
    import json

    from fastapi.responses import JSONResponse
    from test_delegated_admission import _load_entrypoint_module
    entrypoint = _load_entrypoint_module()
    asked = []

    class Switch:
        fails = False

        async def said_about(self, **who):
            asked.append(who)
            if self.fails:
                raise RuntimeError("no database")
            return {"on": True, "opposite_in": []}

    switch, config = Switch(), SimpleNamespace(enabled=True)
    monkeypatch.setattr(entrypoint, "_project_account_switch", lambda _: switch)
    monkeypatch.setattr(entrypoint, "_project_accounts_config", lambda _: config)
    request = {"ok": True, "grantor": {"subject": "ben"}, "client": {"client_id": "agent-one"}}

    def show(status=200, body=request):
        shown = asyncio.run(entrypoint._with_project_accounts_word(None, JSONResponse(
            body, status_code=status, headers={"Cache-Control": "no-store"})))
        assert shown.headers["cache-control"] == "no-store" and int(shown.headers["content-length"]) == len(shown.body)
        return json.loads(shown.body)

    assert show() == {**request, "project_accounts": {"on": True, "opposite_in": []}}
    assert asked == [{"owner": "ben", "client_id": "agent-one"}]
    assert show(409, {"error": "x"}) == {"error": "x"} and len(asked) == 1
    switch.fails = True
    assert show() == request
    switch.fails, config.enabled = False, False
    assert show() == request
