# SPDX-License-Identifier: MIT
# Copyright (c) 2026 Elena Viter

"""How much one person's outside services take: the four numbers, two at once, and a place that is free again."""

from __future__ import annotations

import asyncio
import os
import uuid
from types import SimpleNamespace

import pytest
from hub_services import hub_service

limits = hub_service("outside_limits")
NEEDS_REDIS = pytest.mark.skipif(not os.environ.get("REDIS_URL"), reason="REDIS_URL names no Redis")


def with_limits(body, *, waits=0.3, every=0.02, name="", **numbers):
    async def go():
        from redis.asyncio import Redis
        redis = Redis.from_url(os.environ["REDIS_URL"], decode_responses=True)
        try:
            await body(limits.OutsideLimits(redis, name or f"limits-test:{uuid.uuid4().hex}", limits.Numbers(**numbers), waits=waits, every=every))
        finally:
            await redis.aclose()
    asyncio.run(go())


@pytest.mark.parametrize("said", [None, {}, {"limits": None}, {"limits": []}, {"limits": {
    "services": 0, "tries_an_hour": -1, "calls_at_once": "all", "calls_at_once_in_a_project": True}}])
def test_a_slip_in_the_settings_opens_nothing(said):
    assert limits.Numbers.read({"remote_mcp": said}) == limits.Numbers(20, 30, 15, 5)
    assert limits.Numbers.read(None) == limits.Numbers()


def test_whoever_runs_the_server_sets_all_four():
    said = {"services": 3, "tries_an_hour": 4, "calls_at_once": 6, "calls_at_once_in_a_project": 2}
    assert limits.Numbers.read({"remote_mcp": {"limits": said, "read_timeout_seconds": 90}}) == limits.Numbers(3, 4, 6, 2, 90.0)
    assert limits.Numbers.read({"remote_mcp": {"limits": said}, "remote_a2a": {"read_timeout_seconds": "120"}}) == (
        limits.Numbers(3, 4, 6, 2, 120.0))


@NEEDS_REDIS
def test_tries_are_counted_for_each_person_and_the_refusal_names_the_minutes():
    async def body(held):
        for _ in range(3):
            await held.tried("ana")
        with pytest.raises(limits.LimitReached) as refused:
            await held.tried("ana")
        assert refused.value.message == "Too many tries in this hour. Try again in 60 minutes."
        await held.tried("ben")
    with_limits(body, tries_an_hour=3)


def test_oauth_description_budget_is_separate_from_sign_in_tries(monkeypatch):
    seen = []

    def limit(_redis, key, most):
        async def hit(owner, _account):
            seen.append((key, most, owner))
            return 60 if key.endswith("oauth-descriptions") else 0
        return hit

    monkeypatch.setattr(limits, "AccountHourlyLimit", limit)

    async def body():
        held = limits.OutsideLimits(redis=None, namespace="test", numbers=limits.Numbers())
        with pytest.raises(limits.LimitReached, match="oauth_description_limit_reached"):
            await held.described("ana")
        await held.tried("ana")

    asyncio.run(body())
    assert seen == [("test:oauth-descriptions", 60, "ana"), ("test:tries", 30, "ana")]


class Kept:
    """The services one person has, with a store that takes a moment."""

    def __init__(self, number):
        self.number = number

    async def count(self):
        await asyncio.sleep(0.01)
        return self.number

    async def keep(self):
        await asyncio.sleep(0.05)
        self.number += 1
        return "kept"


@NEEDS_REDIS
def test_of_many_at_once_only_as_many_are_kept_as_there_is_room_for():
    async def body(held):
        kept = Kept(18)
        found = await asyncio.gather(*(held.add("ana", kept.count, kept.keep) for _ in range(8)), return_exceptions=True)
        assert found.count("kept") == 2 and kept.number == 20
        assert {type(one) for one in found if one != "kept"} == {limits.LimitReached}
        with pytest.raises(limits.LimitReached) as refused:
            await held.add("ana", kept.count, kept.keep)
        assert refused.value.message == "You have added 20 services, that's the most for one person. Remove one, then add this one."
        kept.number = 19   # one was removed
        assert await held.add("ana", kept.count, kept.keep) == "kept"
        assert await held.add("ben", Kept(0).count, kept.keep) == "kept"
    with_limits(body)


@NEEDS_REDIS
def test_whoever_has_more_keeps_them_and_a_failed_one_gives_its_room_back():
    async def body(held):
        many = Kept(25)
        with pytest.raises(limits.LimitReached):
            await held.has_room(many.count)
        assert many.number == 25
        almost = Kept(19)

        async def breaks():
            raise OSError("away")
        for _ in range(2):
            with pytest.raises(OSError):
                await held.add("ana", almost.count, breaks)
        await held.has_room(almost.count)
        assert await held.add("ana", almost.count, almost.keep) == "kept"
    with_limits(body)


@NEEDS_REDIS
def test_five_for_a_project_and_fifteen_for_the_owner_in_all():
    async def body(held):
        one = [await held.place("ana", project="p1", service="s") for _ in range(5)]
        with pytest.raises(limits.ServiceBusy):
            await held.place("ana", project="p1", service="s")
        rest = [await held.place("ana", project=project, service="s") for project in ("p2", "p3") for _ in range(4)]
        rest += [await held.place("ana") for _ in range(2)]   # outside a project
        for project in ("", "p4"):
            with pytest.raises(limits.ServiceBusy):
                await held.place("ana", project=project, service="s" if project else "")
        await held.place("ben", project="p1", service="s")
        await one[0].leave()
        again = await held.place("ana", project="p1", service="s")
        assert not again.waited
        assert len(rest) == 10
    with_limits(body, waits=0.05)


@NEEDS_REDIS
def test_two_at_once_never_both_take_the_last_place_and_a_refused_one_takes_none():
    async def body(held):
        first = await held.place("ana", project="p", service="s")
        found = await asyncio.gather(*(held.place("ana", project="p", service="s") for _ in range(6)), return_exceptions=True)
        [taken] = [one for one in found if isinstance(one, limits.Place)]
        await first.leave()
        await taken.leave()
        assert [await held.place("ana", project="p", service="s") for _ in range(2)]
    with_limits(body, waits=0.05, calls_at_once_in_a_project=2)


@NEEDS_REDIS
def test_a_call_waits_for_a_place_and_says_that_it_waited():
    async def body(held):
        first = await held.place("ana")
        waiting = asyncio.create_task(held.place("ana"))
        await asyncio.sleep(0.06)
        assert not waiting.done()
        await first.leave()
        assert (await waiting).waited
    with_limits(body, waits=2, calls_at_once=1)


@NEEDS_REDIS
def test_a_place_is_free_by_itself_when_its_server_stopped(monkeypatch):
    monkeypatch.setattr(limits, "AFTER_THE_CALL", -59.8)

    async def body(held):
        await held.place("ana", project="p", service="s")   # nobody ever leaves it
        assert (await held.place("ana", project="p", service="s")).waited
    with_limits(body, waits=2, calls_at_once=1)


class Service:
    """An outside service that answers when it is told to."""

    def __init__(self):
        self.seen, self.goes_on, self.has, self.open, self.most = [], asyncio.Event(), [], 0, 0
        self.goes_on.set()

    async def list(self, *, owner_subject):
        return self.has

    async def create(self, **said):
        self.has = [*self.has, said]
        return said

    async def _answer(self, what):
        self.seen.append(what)
        self.open += 1
        self.most = max(self.most, self.open)
        try:
            await self.goes_on.wait()
        finally:
            self.open -= 1
        return what

    async def observe(self, _connector):
        return await self._answer("look")

    async def call_tool(self, *, connector, tool_name, arguments):
        return await self._answer(tool_name)


MINE = SimpleNamespace(owner_subject="ana", connector_id="s", tools=("kept",), server_name="", server_version="", protocol_version="",
                       descriptor_digest="d")


class Busy(Exception):
    """The refusal a door makes."""


def agent_calls(held, service, decided=None, uses=None):
    """As the gateway does it: decide, look at the service, use up the yes, look again and call."""
    within = limits.WithinLimits(service, lambda: held)

    async def work():
        if decided is not None:
            decided.append(1)
        try:
            await within.observe(MINE)
        except Exception:
            raise PermissionError("resource_provider_unavailable") from None   # the gateway tells no reason
        if uses is not None:
            uses.append(1)
        await within.observe(MINE)
        return await within.call_tool(connector=MINE, tool_name="go", arguments={})
    return within.one_call(work, Busy)


@NEEDS_REDIS
def test_a_whole_call_has_one_place_and_a_full_house_uses_nothing_up():
    async def body(held):
        service, uses = Service(), []
        assert await agent_calls(held, service, uses=uses) == "go" and service.seen == ["look", "look", "go"]
        service.goes_on.clear()
        first = asyncio.create_task(agent_calls(held, service))
        await asyncio.sleep(0.05)
        with pytest.raises(Busy) as refused:   # the first only looks as yet, and that counts
            await agent_calls(held, service, uses=uses)
        assert refused.value.args == ("outside_service_busy", limits.BUSY_SAYS)
        assert len(uses) == 1 and service.most == 1 and service.seen[3:] == ["look"]
        service.goes_on.set()
        assert await first == "go" and await agent_calls(held, service) == "go"
    with_limits(body, calls_at_once=1)


@NEEDS_REDIS
def test_after_a_wait_everything_is_decided_again_before_anything_goes_out():
    async def body(held):
        service, decided, uses = Service(), [], []
        taken = await held.place("ana")
        waits = asyncio.create_task(agent_calls(held, service, decided, uses))
        await asyncio.sleep(0.05)
        assert len(decided) == 1 and not service.seen
        await taken.leave()
        assert await waits == "go" and len(decided) == 2 and len(uses) == 1 and service.seen == ["look", "look", "go"]
        await held.place("ana")
    with_limits(body, waits=2, calls_at_once=1)


@NEEDS_REDIS
def test_no_call_outlasts_its_place(monkeypatch):
    monkeypatch.setattr(limits, "BEFORE_THE_PLACE_ENDS", -59.9)

    async def body(held):
        service = Service()
        service.goes_on.clear()
        for ask in (lambda: agent_calls(held, service), lambda: limits.WithinLimits(service, lambda: held).observe(MINE)):
            with pytest.raises((TimeoutError, PermissionError)):
                await ask()
            assert service.open == 0
            await (await held.place("ana", waits=0)).leave()
    with_limits(body, calls_at_once=1)
    monkeypatch.undo()
    assert limits.BEFORE_THE_PLACE_ENDS < limits.AFTER_THE_CALL


@NEEDS_REDIS
def test_a_call_nobody_waits_for_keeps_its_place_until_it_is_over(monkeypatch):
    """The gateway lets a call that has begun go on when its agent is gone."""
    monkeypatch.setattr(limits, "QUIET", 0.03)

    async def body(held):
        service = Service()
        within = limits.WithinLimits(service, lambda: held)
        effects = []

        async def work():
            await within.observe(MINE)
            service.goes_on.clear()
            effects.append(asyncio.create_task(within.call_tool(connector=MINE, tool_name="go", arguments={})))
            return await asyncio.shield(effects[0])
        asked = asyncio.create_task(within.one_call(work, Busy))
        await asyncio.sleep(0.1)
        asked.cancel()
        with pytest.raises(asyncio.CancelledError):
            await asked
        await asyncio.sleep(0.15)
        with pytest.raises(limits.ServiceBusy):
            await held.place("ana", waits=0)
        service.goes_on.set()
        assert await effects[0] == "go"
        await held.place("ana", waits=1)
    with_limits(body, waits=2, calls_at_once=1)


@NEEDS_REDIS
def test_a_list_takes_a_place_and_shows_a_busy_service_as_it_was_accepted():
    async def body(held):
        service = Service()
        within = limits.WithinLimits(service, lambda: held)
        assert await within.observe(MINE) == "look"
        taken = await held.place("ana")
        shown = await within.observe(MINE)
        assert (shown.tools, shown.descriptor_digest) == (("kept",), "d") and service.seen == ["look"]
        await taken.leave()
        assert await within.observe(MINE) == "look"
        with pytest.raises(RuntimeError):
            await within.call_tool(connector=MINE, tool_name="go", arguments={})

        async def elsewhere():
            return "not outside"
        full = await held.place("ana")
        assert await within.one_call(elsewhere, Busy) == "not outside", "what goes nowhere needs no place"
        await full.leave()
    with_limits(body, waits=0.05, calls_at_once=1)


@NEEDS_REDIS
def test_a_service_kept_after_a_sign_in_counts_too():
    async def body(held):
        within = limits.WithinLimits(Service(), lambda: held)
        assert (await within.create(owner_subject="ana", label="x"))["label"] == "x"
        with pytest.raises(limits.LimitReached) as refused:
            await within.create(owner_subject="ana", label="y")
        assert refused.value.message.startswith("You have added 1 service, that's the most")
        assert await within.count("ana") == 1
    with_limits(body, services=1)
