# SPDX-License-Identifier: MIT
# Copyright (c) 2026 Elena Viter

"""An account that reached its limit of an hour: whose it is sees until when, on the page and without being notified."""

import asyncio
import os
import time
import uuid
from datetime import datetime
from types import SimpleNamespace

import pytest

from hub_services import hub_service
from test_project_servers import LIBRARY, World, go
from test_project_servers_entrypoint import module

reached = hub_service("hour_reached")
UNTIL = "2026-12-28T16:20:00Z"
NOTES = [{"limit": "account", "most": 600, "until": UNTIL}, {"limit": "agent", "most": 200, "until": UNTIL, "agent": "acc-reader"}]


class Seen(World):
    """``notes``: what the page is told; an exception: it can't be read."""

    def __init__(self, folder):
        super().__init__(folder)
        self.notes, self.asked_for = NOTES, []

    async def reached(self, accounts):
        self.asked_for.append(accounts)
        if isinstance(self.notes, Exception):
            raise self.notes
        return [list(self.notes) for _ in accounts]

    @property
    def people(self):
        made = super().people
        made._reached = self.reached
        return made


@pytest.fixture
def world(tmp_path):
    return Seen(tmp_path)


def test_the_owner_sees_it_with_the_agent_and_everybody_else_without(world):
    async def body():
        await world.lend()
        [mine] = (await world.people.mine(owner="ana", project_ref=LIBRARY))["loans"]
        assert mine["hour_reached"] == NOTES
        assert world.asked_for == [[("ana", world.connector.connector_id, LIBRARY)]]
        without = [{name: value for name, value in one.items() if name != "agent"} for one in NOTES]
        [admin] = (await world.people.read(owner="ben", project_ref=LIBRARY))["loans"]
        [member] = (await world.people.shared(member="carl", project_ref=LIBRARY))["loans"]
        assert admin["hour_reached"] == member["hour_reached"] == without
        assert len(world.asked_for) == 3   # once for each list
    go(body())


@pytest.mark.parametrize("notes", [[], ConnectionError("redis.example")])
def test_without_a_note_or_when_it_cannot_be_read_the_row_stays_as_it_was(world, notes):
    async def body():
        await world.lend()
        world.notes = notes
        [mine] = (await world.people.mine(owner="ana", project_ref=LIBRARY))["loans"]
        assert mine["state"] == "active" and "hour_reached" not in mine
    go(body())


@pytest.mark.skipif(not os.environ.get("REDIS_URL"), reason="REDIS_URL names no Redis")
@pytest.mark.parametrize("decode", [False, True])
def test_the_count_that_refuses_leaves_the_note_and_it_ends_by_itself(monkeypatch, decode):
    async def body():
        from redis.asyncio import Redis

        redis, name = Redis.from_url(os.environ["REDIS_URL"], decode_responses=decode), f"test-{uuid.uuid4().hex}"
        monkeypatch.setattr(module, "_runtime_tenant_project", lambda _app: (name, "p"))
        app, now = SimpleNamespace(redis=redis), time.time()
        read = module._hour_reached(app).read
        box, other = ("ana", "box", LIBRARY), ("ana", "box", "choir")
        try:
            assert await module._count_mail(app, "ana", "box", project=LIBRARY, most=1) == 0
            assert await read([box, other]) == [[], []]   # a call that goes leaves nothing
            wait = await module._count_mail(app, "ana", "box", project=LIBRARY, most=1, only_look=True)
            assert 3590 < wait <= 3600
            for _ in range(2):   # the agent's own number, refused twice: one note
                await module._count_mail(app, "ana", "box", project=LIBRARY, most=1, agent="acc-reader")
                await module._count_mail(app, "ana", "box", project=LIBRARY, most=1, agent="acc-reader")
            assert await read([]) == []
            [[account, agent], none] = await read([box, other])
            assert none == [] and account.keys() == {"limit", "most", "until"}
            assert (account["limit"], account["most"]) == ("account", 1) and (agent["limit"], agent["agent"]) == ("agent", "acc-reader")
            assert abs(datetime.fromisoformat(account["until"]).timestamp() - (now + wait)) < 5
            later = reached.HourReached(redis, f"connection-hub:{name}:p:hour-reached", clock=lambda: now + 3700)
            assert await later.read([box]) == [[]]
            await later.note(*box, agent="", most=5, wait=60)   # what is over goes with the next note
            assert [one["most"] for one in (await later.read([box]))[0]] == [5]
            for number in range(reached.MOST_SHOWN + 5):   # many agents over their number never hide the account's own line
                await later.note(*box, agent=f"acc-{number}", most=2, wait=900)
            [many] = await later.read([box])
            assert len(many) == reached.MOST_SHOWN and many[0]["limit"] == "account"
            [key] = [one async for one in redis.scan_iter(f"connection-hub:{name}:p:hour-reached:*")]
            assert await redis.zcard(key) == reached.MOST_SHOWN + 6 and 0 < await redis.ttl(key) <= 3600
        finally:
            for key in [one async for one in redis.scan_iter(f"connection-hub:{name}:*")]:
                await redis.delete(key)
            await redis.aclose()
    asyncio.run(body())


@pytest.mark.parametrize("wait", [0, 900])
def test_a_note_that_cannot_be_kept_changes_nothing_of_the_answer(monkeypatch, wait):
    class Broken:
        async def eval(self, script, *_):
            if script == reached._NOTE:
                raise ConnectionError("redis.example")
            return wait

    monkeypatch.setattr(module, "_runtime_tenant_project", lambda _app: ("t", "p"))
    assert asyncio.run(module._count_mail(SimpleNamespace(redis=Broken()), "ana", "box", project=LIBRARY, most=1)) == wait
