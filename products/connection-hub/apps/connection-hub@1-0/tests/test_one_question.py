"""For a list the application is asked once, and an agent sees what it saw when each service was asked for alone."""
from __future__ import annotations

import asyncio

import pytest

from test_project_servers import LIBRARY, NAMES, accounts_use, go, use, world  # noqa: F401 - the fixture

ADDRESSES = [f"https://{name}.example/mcp" for name in ("notes", "plans", "maps")]


def _joint(world, asked, fail=None):
    async def uses(project_ref, caller, questions):
        asked.append((project_ref, caller, questions))
        if fail is not None:
            await fail()
        before = len(world.about)
        found = [await world.lender_role(project_ref, one["subject"], caller, service=one["service"], own_agents=one["own_agents"])
                 for one in questions]
        del world.about[before:]   # these weren't asked alone
        return found
    return uses


async def _shown(world):
    """By the whole name: two services may have a tool of one name."""
    binding = await world.binding()
    return binding, {tool.name: tool for tool in await binding.gateway.list_tools(binding.caller)
                     if tool.route is not None and tool.route.resource_kind == "project_servers"}


async def _three(world):
    loans = [await world.lend(await world.add(address), names=("search",)) for address in ADDRESSES]
    world.modes[NAMES.at(ADDRESSES[1])] = "off"
    world.about.clear()
    return loans


def test_a_list_asks_once_and_shows_the_same(world):
    async def body():
        await _three(world)
        _, alone = await _shown(world)
        assert len(world.about) >= 3
        asked = []
        world.joint = _joint(world, asked)
        world.about.clear()
        _, together = await _shown(world)
        assert sorted(together) == sorted(alone) and len(together) == 2, "the one the project switched off is not there"
        assert world.about == [] and len(asked) == 1
        [(project, caller, questions)] = asked
        assert (project, caller) == (LIBRARY, "owner-1") and len(questions) == 3
        assert all(set(one) == {"subject", "service", "own_agents"} for one in questions)
    go(body())


@pytest.mark.parametrize("failure", [ConnectionError("board.example"), accounts_use.ProjectAccountRefused("unknown"), ValueError("x")])
def test_an_application_that_does_not_know_the_question_is_asked_for_each(world, failure):
    async def fail():
        raise failure

    async def body():
        await _three(world)
        world.joint = _joint(world, [], fail)
        _, shown = await _shown(world)
        assert len(shown) == 2 and len(world.about) == 3
    go(body())


def test_one_that_is_too_late_hides_nothing_and_is_not_asked_again_for_each(world, monkeypatch):
    monkeypatch.setattr(use, "CHOICE_SECONDS", 0.05)

    async def body():
        loans = await _three(world)
        world.joint = _joint(world, [], lambda: asyncio.sleep(5))
        door = world.door()
        door.ask_together(loans)
        assert await asyncio.wait_for(asyncio.gather(*map(door.not_used, loans)), 2) == ["", "", ""]
        assert world.about == [], "the call itself asks again"
    go(body())


def test_a_service_whose_name_can_not_be_read_leaves_the_others_their_answer(world, monkeypatch):
    async def body():
        loans = await _three(world)
        read, asked = world.servers.get, []

        async def get(*, owner_subject, connector_id):
            if connector_id == loans[2]["connector_id"]:
                raise ConnectionError("db.example")
            return await read(owner_subject=owner_subject, connector_id=connector_id)
        monkeypatch.setattr(world.servers, "get", get)
        world.joint = _joint(world, asked)
        door = world.door()
        door.ask_together(loans)
        assert await asyncio.gather(*map(door.not_used, loans)) == ["", "project_does_not_allow_this", ""]
        assert len(asked) == 1 and len(asked[0][2]) == 2
    go(body())


def test_a_call_asks_alone_and_a_yes_for_the_list_counts_for_nothing_there(world):
    async def body():
        await _three(world)

        async def always(_project_ref, _caller, questions):
            return [accounts_use.LenderRole(True, "term-1", allowed_tools=frozenset({"search", "Add_note"})) for _ in questions]
        world.joint = always
        _, shown = await _shown(world)
        assert len(shown) == 3, "for the list this answer counts"
        world.modes.update({NAMES.at(address): "off" for address in ADDRESSES})
        world.about.clear()
        for tool in shown.values():
            assert (await world.call(tool, text="hello")).is_error
        assert world.server.seen == [] and {service for service, _ in world.about} == {NAMES.at(address) for address in ADDRESSES}
    go(body())
