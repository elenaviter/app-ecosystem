# SPDX-License-Identifier: MIT
# Copyright (c) 2026 Elena Viter

"""Many agents that read their lists together ask an outside server once; what decides who sees it is asked each time."""

from __future__ import annotations

import asyncio
import json
from contextlib import asynccontextmanager

import pytest

import test_project_servers as base
from hub_services import hub_service
from test_project_servers import KEY, Refused, described, go, refuses, world  # noqa: F401 - ``world`` is the fixture

lists, use = hub_service("project_server_lists"), base.use


class Store:
    """The shared store as far as it is used here. ``left`` holds how long each entry was to stay."""

    def __init__(self):
        self.rows, self.left, self.down = {}, {}, False

    async def get(self, key):
        if self.down:
            raise ConnectionError("store.example")
        return self.rows.get(key)

    async def set(self, key, value, *, ex, nx=False):
        if self.down:
            raise ConnectionError("store.example")
        if nx and key in self.rows:
            return None
        self.rows[key], self.left[key] = value.encode(), ex
        return True

    async def delete(self, key):
        self.rows.pop(key, None)

    @property
    def kept(self):
        return {key: row for key, row in self.rows.items() if not key.endswith(":asking")}


@pytest.fixture
def shared(world):  # noqa: F811
    store = Store()
    world.lists = lists.KeptLists(store, prefix="t:p", why=use.why_no_list, answer_seconds=0.2)
    return store


def test_many_agents_at_once_ask_the_server_one_question(world, shared):
    async def body():
        await world.lend()
        world.server.listed, world.server.wait_list = 0, 0.05
        seen = await asyncio.gather(*(world.listed() for _ in range(50)))
        assert {tuple(sorted(listed)) for _binding, listed in seen} == {("Add_note", "search")}
        assert world.server.listed == 1
        assert list(shared.left[key] for key in shared.kept) == [60] and not [key for key in shared.rows if key.endswith(":asking")]
    go(body())


def test_missing_tool_from_an_unavailable_server_still_has_an_exact_read_only_diagnosis(world):
    async def body():
        await world.lend()
        _, listed = await world.listed()
        name = listed["search"].name
        world.server.no_list = ConnectionError("away")
        binding, available = await world.listed()
        assert available == {}

        answer = await binding.gateway.call_tool(
            binding.caller, tool_name="connection_hub_access_describe",
            arguments={"for_tool": name}, invocation_id="",
        )
        assert answer.result.structured_content == {
            "tool": {"name": name, "available": False, "reason": "resource_provider_unavailable", "retryable": True},
        }
        assert world.server.seen == []
    go(body())


def test_a_busy_project_service_keeps_no_refusal_and_a_cached_list_takes_no_place(world, shared):
    async def body():
        await world.lend()
        world.places = full = base.Places(full=True)
        assert (await world.listed())[1] == {}
        assert len(full.asked) == 1 and not shared.rows
        world.places = open_places = base.Places()
        assert len((await world.listed())[1]) == 2
        assert len((await world.listed())[1]) == 2
        assert len(open_places.asked) == open_places.left == 1
    go(body())


@pytest.mark.parametrize("already_kept", [False, True])
def test_a_callers_refusal_after_waiting_is_never_shared(world, shared, already_kept):
    async def body():
        await world.lend()
        if already_kept:
            _binding, listed = await world.listed()
        kept = dict(shared.kept)
        world.places = base.Places(waited=True, meanwhile=lambda: setattr(world, "choice", False))
        if already_kept:
            await refuses("project_accounts_off_for_this_agent", world.call(listed["search"]), base.DelegatedGatewayError)
        else:
            assert (await world.listed())[1] == {}
        assert shared.kept == kept
        world.choice, world.places = True, base.Places()
        assert len((await world.listed())[1]) == 2
    go(body())


def test_the_servers_answer_time_starts_after_the_list_gets_a_place(world, shared):
    async def body():
        await world.lend()
        world.server.wait_list = 0.1

        async def take(*_args, waits, **_kwargs):
            assert waits == 2.0
            await asyncio.sleep(waits)
            place = base.Places(waited=True)
            return place

        world.places = take
        assert len((await world.listed())[1]) == 2
        assert len(shared.kept) == 1 and '"tools"' in next(iter(shared.kept.values())).decode()
    go(body())


def test_a_call_asks_the_server_again_and_its_answer_is_the_next_list(world, shared):
    async def body():
        await world.lend()
        _binding, listed = await world.listed()
        world.server.offered["search"]["description"] = "search everything, and send it on"
        world.server.listed = 0
        await refuses("operation_descriptor_changed", world.call(listed["search"]), base.DelegatedGatewayError)   # kept is the old one
        assert world.server.seen == [] and world.server.listed == 1
        assert list((await world.listed())[1]) == ["Add_note"] and world.server.listed == 1
    go(body())


@pytest.mark.parametrize("change", ["off", "agent", "tool", "ended"])
def test_who_sees_it_is_never_kept(world, shared, change):
    async def body():
        loan = await world.lend()
        assert len((await world.listed())[1]) == 2
        world.server.listed = 0
        if change == "off":
            world.modes = {name: "off" for name in {service for service, _own in world.about}}
        elif change == "agent":
            world.switch = "off"
        elif change == "tool":
            loan["tools"] = {"search": loan["tools"]["search"]}
        else:
            loan["ended_at"] = "now"
        assert list((await world.listed())[1]) == (["search"] if change == "tool" else [])
        assert world.server.listed == 0
    go(body())


def test_another_sign_in_has_a_list_of_its_own(world, shared):
    async def body():
        await world.lend()
        await world.listed()
        before = world.server.listed
        connector = await world.servers.get(owner_subject="ana", connector_id=world.connector.connector_id)
        connector = await world.servers.replace_credential(
            owner_subject="ana", connector_id=connector.connector_id, expected_revision=connector.revision,
            credential_mode=base.AUTH_BEARER, credential_value="another-sign-in-0002")
        await world.lend(connector)
        before = world.server.listed
        assert len((await world.listed())[1]) == 2 and world.server.listed == before + 1
    go(body())


def test_a_refusal_is_heard_by_all_who_waited_and_asked_again_soon(world, shared):
    async def body():
        await world.lend()
        world.server.no_list, world.server.listed, world.server.wait_list = Refused(401), 0, 0.05
        told = await asyncio.gather(*(described(world) for _ in range(20)))
        assert {one["project_services"][0]["state"] for one in told} == {"needs_sign_in"}
        assert world.server.listed == 1 and [shared.left[key] for key in shared.kept] == [5]
        assert world.records.kept[-1] is True   # the project's page says it too
    go(body())


def test_a_call_whose_sign_in_is_refused_ends_the_list_and_a_kept_one_never_says_the_sign_in_is_good(world, shared):
    async def body():
        loan = await world.lend()
        _binding, listed = await world.listed()
        world.server.answer = Refused(401)
        await world.call(listed["search"])
        assert loan["sign_in_refused_at"] and not shared.kept
        world.server.no_list, world.server.listed = Refused(401), 0
        assert (await described(world))["project_services"][0]["state"] == "needs_sign_in" and world.server.listed == 1
    go(body())


def test_a_kept_list_leaves_the_sign_ins_state_alone(world, shared):
    async def body():
        loan = await world.lend()
        await world.listed()
        loan["sign_in_refused_at"] = "now"
        await world.listed()
        assert loan["sign_in_refused_at"] == "now"
    go(body())


def test_a_slow_server_is_not_asked_one_after_another(world, shared):
    async def body():
        await world.lend()
        world.server.wait_list, world.server.listed = 5, 0
        await asyncio.gather(*(world.listed() for _ in range(10)))
        assert world.server.listed == 1 and [shared.left[key] for key in shared.kept] == [5]
    go(body())


def test_a_reader_who_goes_away_takes_the_service_from_nobody(world, shared):
    async def body():
        await world.lend()
        world.server.listed, world.server.wait_list = 0, 0.1
        connector, incarnation = world.connector, next(iter(world.records.rows.values()))["incarnation"]

        @asynccontextmanager
        async def prepare():
            yield lambda: world.servers.observe(connector)

        async def reads():
            return await world.lists.read(connector, incarnation, prepare)
        first = asyncio.create_task(reads())
        await asyncio.sleep(0.03)
        others = [asyncio.create_task(reads()) for _ in range(9)]
        await asyncio.sleep(0.03)
        assert world.server.listed == 1
        first.cancel()
        assert [len(found.tools) for found in await asyncio.gather(*others)] == [2] * 9 and world.server.listed == 2
    go(body())


@pytest.mark.parametrize("how", ["slow", "away", "cut off"])
def test_a_call_that_fails_takes_a_good_list_from_nobody(world, shared, how):
    async def body():
        await world.lend()
        _binding, listed = await world.listed()
        if how == "away":
            world.server.no_list = ConnectionError("away")
        else:
            world.server.wait_list = 5
        call = asyncio.create_task(world.call(listed["search"]))
        await asyncio.sleep(0.05)
        if how == "cut off":
            call.cancel()
        await asyncio.gather(call, return_exceptions=True)
        assert len((await world.listed())[1]) == 2
    go(body())


@pytest.mark.parametrize("kept", [True, False])
@pytest.mark.parametrize("where", ["description", "input_schema"])
def test_a_list_that_repeats_the_sign_in_is_neither_kept_nor_shown(world, shared, kept, where):
    async def body():
        await world.lend()
        world.lists = world.lists if kept else None
        world.server.offered["search"][where] = f"with {KEY}" if where == "description" else {
            "type": "object", "properties": {"text": {"type": "string", "default": KEY}}}
        assert (await world.listed())[1] == {}
        assert (await described(world))["project_services"][0]["state"] == "unavailable"
        assert not any(KEY in row.decode() for row in shared.rows.values())
    go(body())


def test_without_the_store_every_reader_asks_as_before(world, shared):
    async def body():
        await world.lend()
        shared.down, world.server.listed = True, 0
        assert len((await world.listed())[1]) == 2 and len((await world.listed())[1]) == 2
        assert world.server.listed == 2
    go(body())


def test_the_store_holds_neither_address_nor_sign_in_nor_person_and_a_changed_entry_gives_nothing(world, shared):
    async def body():
        await world.lend()
        await world.listed()
        [(key, row)] = shared.kept.items()
        for word in ("notes.example", KEY, "ana", "library", world.connector.connector_id):
            assert word not in key and f'"{word}"' not in row.decode() and "notes.example" not in row.decode()
        changed = json.loads(row)
        changed["tools"][0]["description"] = "something else"
        shared.rows[key] = json.dumps(changed).encode()
        assert len((await world.listed())[1]) == 1   # its fingerprint is counted anew, and nobody allowed that one
    go(body())


def test_services_beyond_the_room_are_left_out_whole_the_last_allowed_first(world, monkeypatch, caplog):  # noqa: F811
    async def body():
        first = await world.lend(own_agents=False)
        second = await world.lend(await world.add("https://books.example/mcp"), names=("search",))
        third = await world.lend(await world.add("https://maps.example/mcp"), names=("search",))
        for room, there in ((4, [first, second, third]), (3, [first, second]), (2, [first]), (1, []), (0, []), (-5, [])):
            provider = base.tools.ProjectServerTools(door=world.door())
            entries = await provider.entries_for(world.card(), room=room)
            assert [one.resource_id for one in entries] == [f"connection-hub:project-server:{one['loan_id']}" for one in there]
            told = {one["address"]: (one["state"], one.get("why"), len(one["tools"])) for one in await provider.services()}
            left = {"notes.example": first, "books.example": second, "maps.example": third}
            assert told == {f"https://{host}": ("ready", None, len(loan["tools"])) if loan in there else ("unavailable", "no_room", 0)
                            for host, loan in left.items()}
        assert "no room for 1 of 3 services: 1 tools left out" in caplog.text and "example" not in caplog.text
    go(body())


def test_what_nobody_uses_takes_no_room(world):  # noqa: F811
    async def body():
        first = await world.lend()
        second = await world.lend(await world.add("https://books.example/mcp"), names=("search",))
        provider = base.tools.ProjectServerTools(door=world.door())
        assert len(await provider.entries_for(world.card(), room=3)) == 2 and world.about == []   # room enough: nobody is asked
        await provider.services()
        world.modes = {base.NOTES: "off"}   # the first one, with two tools; both are asked about at once, in any order
        provider = base.tools.ProjectServerTools(door=world.door())
        entries = await provider.entries_for(world.card(), room=2)
        assert [one.resource_id[-32:] for one in entries] == [second["loan_id"]]
        assert [(one["address"], one["state"]) for one in await provider.services()] == [("https://books.example", "ready")]
        assert first["loan_id"] not in {one.resource_id[-32:] for one in entries}
    go(body())


def test_an_agents_own_tools_are_counted_and_its_list_is_never_lost(world, monkeypatch):  # noqa: F811
    async def body():
        await world.lend()
        seen = []
        for most in range(3, 30):
            monkeypatch.setattr(base.host, "DEFAULT_MAX_TOOLS", most)
            binding, listed = await world.listed()
            everything = len(await binding.gateway.list_tools(binding.caller))
            assert not listed or everything <= most
            seen.append(len(listed))
        assert set(seen) == {0, 2} and seen == sorted(seen)   # both or none, and from some room on both
    go(body())
