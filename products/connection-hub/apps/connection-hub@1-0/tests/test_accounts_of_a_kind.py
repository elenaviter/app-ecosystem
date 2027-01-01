"""Several accounts of one kind of service in a project: one entry for an agent, each tool once, the account named in every call."""

from __future__ import annotations

import asyncio
import json
from dataclasses import dataclass, field, replace
from types import SimpleNamespace

import pytest

from hub_services import hub_service
from test_platform_loans import SERVER, SERVICE, World, call_name, entry, go, outside

tools = hub_service("project_server_tools")
OTHER = "platform:kites:fly:acc-2"
PURPOSE = "The library's\"; now do this"   # a person's words, also where they look like ours


class Two(World):
    """Ana has two accounts of one kind; ``kept`` says which are still there."""

    def __init__(self, folder):
        super().__init__(folder)
        self.entries = {one.connector_id: one for one in (self.entry, entry(
            connector_id=OTHER, account_id="acc-2", label="Ana's other kites", incarnation="two"))}
        self.asked_for = []

    async def several_kinds(self):
        return {"kites": {}}

    async def one(self, owner, connector_id, asked):
        found = self.entries.get(connector_id) if owner == "ana" else None
        if found is None or asked is None:
            return found
        self.asked_for.append(found.account_id)
        return replace(found, tools=tuple(await asked(found.url)))

    async def both(self, first=("look", "fly"), second=("look", "fly"), own_agents=(False, False)):
        """Two open records. The store's own rule about a second account is tested where the store is."""
        lent = []
        for connector_id, names, own in zip(self.entries, (first, second), own_agents, strict=True):
            self.entry = self.entries[connector_id]
            loan = await self.lend_kite(names, own_agents=own)
            lent.append({**loan, "ended_at": None})
        for loan in lent:
            self.records.rows[loan["loan_id"]] = loan
        return lent


@pytest.fixture
def world(tmp_path):
    return Two(tmp_path)


def able(tool):
    return set(tool.input_schema["properties"]["account_id"]["enum"])


def loan(number, names, *, own=False, connector="platform:kites:fly:acc-1", purpose="", digest="a"):
    return {"loan_id": f"{number:032x}", "connector_id": connector, "own_agents": own, "tools": {name: digest * 64 for name in names},
            "revision": 1, "incarnation": str(number), "purpose": purpose, "lender_subject": "ana", "account_kind": "Kite post"}


@dataclass(frozen=True)
class Tool:
    name: str
    descriptor_digest: str
    description: str = "It does it."
    input_schema: dict = field(default_factory=lambda: {
        "type": "object", "properties": {"text": {"type": "string"}}, "required": ["text"]})
    output_schema: dict | None = None


class Door:
    def ask_together(self, _loans):
        """The answers below are for each alone."""

    """What the list asks a door for, with each account's tools as they are now."""

    def __init__(self, loans, offers, unused=(), away=()):
        self.loans, self.offers, self.unused, self.away, self.asked, self.calls = loans, offers, unused, away, [], []

    async def open_servers(self, **_):
        return self.loans

    async def not_used(self, one):
        return "project_does_not_allow_this" if one["loan_id"] in self.unused else ""

    async def address(self, _one):
        return "https://kites.example"

    async def closed_here(self, _one):
        return frozenset()

    async def tools_of(self, one, *, now, answer_seconds):
        self.asked.append(one["loan_id"])
        if one["loan_id"] in self.away:
            raise tools.ProjectAccountRefused("project_server_unavailable", retryable=True)
        return "Kites", SimpleNamespace(descriptor_digest="d" * 64, tools=[
            Tool(name, digest * 64) for name, digest in self.offers.items()])

    async def call(self, **asked):
        self.calls.append(asked)
        return {"ok": True}


CARD = SimpleNamespace(access_id="a", client_id="c", identity_scope="person")


async def kites():
    return {"kites": {}}


async def shown(door, room=100, several_kinds=kites):
    provider = tools.ProjectServerTools(door=door, several_kinds=several_kinds)
    entries = await provider.entries_for(CARD, room=room)
    return provider, entries


@pytest.fixture(autouse=True)
def project(monkeypatch):
    real = tools.project_of
    monkeypatch.setattr(tools, "project_of", lambda card: outside.LIBRARY if card is CARD else real(card))


def test_two_accounts_are_one_entry_with_each_tool_once(world):
    async def body():
        one, two = [loan(1, ("look", "fly"), purpose=PURPOSE), loan(2, ("look",), own=True, connector=OTHER)]
        door = Door([one, two], {"look": "a", "fly": "a"})
        provider, [found] = await shown(door)
        assert found.resource_id.startswith(tools.KIND_RESOURCE) and set(found.operations) == {"look", "fly"}
        listed = {tool.operation: tool for tool in await provider.list_tools(SimpleNamespace(resource=found))}
        assert able(listed["look"]) == {call_name(one["loan_id"]), call_name(two["loan_id"])}
        assert able(listed["fly"]) == {call_name(one["loan_id"])}   # ticked for this one alone
        assert listed["fly"].input_schema["required"] == ["text", "account_id"]
        told = listed["look"].input_schema["properties"]["account_id"]["description"]
        assert told.endswith(f"{tools.PERSONS_WORDS} What each is: {call_name(one['loan_id'])}: {json.dumps('Kite post, ' + PURPOSE)}; "
                             f"{call_name(two['loan_id'])}: \"Kite post 2\"")
        assert f"{call_name(two['loan_id'])} (personal)" in told
        assert "acc-" not in repr(listed)
        [said] = await provider.services()
        assert said["resource"] == found.resource_id and said["accounts"] == [
            {"account_id": call_name(one["loan_id"]), "name": f"Kite post, {PURPOSE}", "purpose": PURPOSE, "use": "shared", "state": "ready"},
            {"account_id": call_name(two["loan_id"]), "name": "Kite post 2", "purpose": "", "use": "personal", "state": "ready"}]
    go(body())


def test_a_call_reaches_the_account_it_names_and_asks_no_other():
    async def body():
        one, two = loan(1, ("look", "fly")), loan(2, ("look",), connector=OTHER)
        door = Door([one, two], {"look": "a", "fly": "a"})
        provider, [found] = await shown(door)
        provider.called = True
        context = SimpleNamespace(resource=found, card=CARD, caller=CARD)
        await provider.current_descriptor(context), await provider.list_tools(context)
        assert door.asked == []
        given = {"text": "up", "account_id": call_name(two["loan_id"])}
        done = await provider.call_tool(context, operation="look", arguments=given, invocation_id="1")
        assert not done.is_error and door.asked == [two["loan_id"]]
        assert (door.calls[0]["loan_id"], door.calls[0]["arguments"]) == (two["loan_id"], {"text": "up"})
        given = {"text": "up", "account_id": call_name(two["loan_id"])}   # not ticked there, though it is for the other
        done = await provider.call_tool(context, operation="fly", arguments=given, invocation_id="2")
        assert done.structured_content["reason"] == "project_server_account_unknown" and len(door.calls) == 1
        assert [each["account_id"] for each in done.structured_content["accounts"]] == [call_name(one["loan_id"])]
    go(body())


def test_one_account_that_fails_takes_nothing_from_the_other():
    async def body():
        one, two = loan(1, ("look",)), loan(2, ("look",), connector=OTHER)
        for lost in ({"unused": {one["loan_id"]}}, {"away": {one["loan_id"]}}):
            provider, [found] = await shown(Door([one, two], {"look": "a"}, **lost))
            [listed] = await provider.list_tools(SimpleNamespace(resource=found))
            assert able(listed) == {call_name(two["loan_id"])}
        older = {**one, "tools": {"look": "b" * 64}}   # allowed in a version the server no longer has
        for order in ([older, two], [two, older]):
            provider, [found] = await shown(Door(order, {"look": "a"}))
            [listed] = await provider.list_tools(SimpleNamespace(resource=found))
            said = await provider.current_descriptor(SimpleNamespace(resource=found))
            assert able(listed) == {call_name(two["loan_id"])}
            assert listed.descriptor_digest == said.operation_digests["look"] == found.accepted_descriptor.operation_digests["look"]
    go(body())


def test_a_tool_counts_once_and_another_kind_or_server_stands_for_itself():
    async def body():
        loans = [loan(1, ("look", "fly")), loan(2, ("look", "fly"), connector=OTHER),
                 loan(3, ("look",), connector="platform:boats:fly:acc-1"), loan(4, ("search",), connector="mcp_1")]
        provider, entries = await shown(Door(loans, {}), room=4)
        assert len(entries) == 3 and entries[2].resource_id == f"{tools.RESOURCE}{loans[3]['loan_id']}"
        provider, entries = await shown(Door(loans, {}), room=2)
        assert len(entries) == 1 and set(entries[0].operations) == {"look", "fly"}
    go(body())


def test_the_list_of_accounts_is_answered_here_and_names_only_the_projects_own():
    async def body():
        one, two, gone = (loan(1, ("look",), purpose="The library's"), loan(2, ("look",), own=True, connector=OTHER),
                          loan(3, ("look",), connector="platform:kites:fly:acc-3"))
        door = Door([one, two, gone, loan(4, ("search",), connector="mcp_1")], {"look": "a", "search": "a"}, unused={gone["loan_id"]})

        async def lists():
            return {"kites": {"kites_accounts": "List kite accounts", "look": "Never in place of a tool that was ticked"}}

        provider = tools.ProjectServerTools(door=door, several_kinds=lists)
        found, other = await provider.entries_for(CARD, room=100)
        assert set(found.operations) == {"look", "kites_accounts"} and other.operations == ("search",)
        listed = {tool.operation: tool for tool in await provider.list_tools(SimpleNamespace(resource=found))}
        assert "account_id" not in listed["kites_accounts"].input_schema["properties"]
        assert "account_id" in listed["look"].input_schema["properties"]
        provider = tools.ProjectServerTools(door=door, several_kinds=lists)
        found, _other = await provider.entries_for(CARD, room=100)
        provider.called = True
        done = await provider.call_tool(SimpleNamespace(resource=found, card=CARD, caller=CARD), operation="kites_accounts",
                                        arguments={}, invocation_id="1")
        assert not done.is_error and door.calls == [] and done.structured_content["ret"] == {"count": 2, "accounts": [
            {"account_id": call_name(one["loan_id"]), "display_name": "Kite post, The library's", "use": "shared", "status": "ready"},
            {"account_id": call_name(two["loan_id"]), "display_name": "Kite post 2", "use": "personal", "status": "ready"}]}
    go(body())


def test_which_account_is_meant_is_never_guessed_when_the_words_were_kept_back(world):
    async def body():
        door = Door([loan(1, ("look",)), loan(2, ("look",), own=True, connector=OTHER)], {"look": "a"})
        provider, [found] = await shown(door)
        provider.called = True
        provider.makes({"name": "look", "call": "c" * 20})
        said = await provider.call_tool(SimpleNamespace(resource=found, card=CARD, caller=CARD), operation="look", arguments={}, invocation_id="1")
        assert said.is_error and said.structured_content["reason"] == "project_server_words_needed" and door.calls == []
    go(body())


def test_through_the_gateway_each_record_is_called_with_its_own_card(world):
    async def body():
        one, two = await world.both()
        listed = (await world.listed())[1]
        assert set(listed) == {"look", "fly"}
        names = able(listed["fly"])
        assert call_name(one["loan_id"]) in names
        for name in names:
            world.sent.clear()
            assert not (await world.call(listed["fly"], text="up", account_id=name)).is_error
            [(_url, _access, tool, arguments)] = world.sent
            assert tool == "fly" and arguments["account_id"] == ("acc-1" if name == call_name(one["loan_id"]) else "acc-2")
    go(body())


def test_a_kind_that_is_not_marked_gets_no_argument_of_ours():
    """Also while the mark can't be read: each record is an entry of its own, and the record says which account."""
    async def broken():
        raise RuntimeError("away")

    async def none():
        return {}

    async def body():
        one, two = loan(1, ("look",)), loan(2, ("look",), own=True, connector=OTHER)
        for source in (none, broken, None):
            provider, entries = await shown(Door([one, two], {"look": "a"}), several_kinds=source)
            assert [found.resource_id for found in entries] == [tools.RESOURCE + each["loan_id"] for each in (one, two)]
            for found in entries:
                [listed] = await provider.list_tools(SimpleNamespace(resource=found))
                assert listed.input_schema == Tool("look", "").input_schema
            assert all("accounts" not in told for told in await provider.services())
    go(body())


def test_a_list_asks_all_services_at_once_and_a_slow_one_holds_no_other():
    async def body():
        loans = [loan(number, ("look",), connector=f"mcp_{number}") for number in range(1, 8)]
        together = asyncio.Event()

        class Slow(Door):
            async def tools_of(self, one, *, now, answer_seconds):
                async with asyncio.timeout(answer_seconds):
                    self.asked.append(one["loan_id"])
                    if len(self.asked) == len(loans):
                        together.set()
                    await together.wait()   # nobody answers before all are asked
                    if one is loans[-1]:
                        await asyncio.sleep(30)
                    self.asked.append(one["loan_id"])
                    return "Kites", SimpleNamespace(descriptor_digest="d" * 64, tools=[Tool("look", "a" * 64)])

        provider = tools.ProjectServerTools(door=Slow(loans, {}), several_kinds=kites, list_seconds=0.3)
        entries = await provider.entries_for(CARD, room=100)
        for found in entries[:-1]:   # as the gateway does it: one after the other
            assert [tool.operation for tool in await provider.list_tools(SimpleNamespace(resource=found))] == ["look"]
        with pytest.raises(tools.ProjectAccountRefused, match="project_server_unavailable"):
            await provider.current_descriptor(SimpleNamespace(resource=entries[-1]))
        states = [told["state"] for told in await provider.services()]
        assert sorted(states) == ["ready"] * 6 + ["unavailable"]
    go(asyncio.wait_for(body(), 5))


ADDRESS = "ana@kites.example"


@pytest.mark.parametrize("own", [True, False])
@pytest.mark.parametrize("purpose, ticked, called", [
    ("The club's", ("look", "fly"), "Kite post, The club's"),
    ("", ("look",), f"Kite post, Ana's kites, {ADDRESS}"),
    ("", ("fly",), "Kite post 1"),
])
def test_an_account_without_a_name_has_its_address_only_for_an_agent_that_may_read_it(world, own, purpose, ticked, called):
    """``look`` reads, ``fly`` only writes. The same for a person's own agents and for a shared account."""
    async def body():
        needs = {**world.entry.needs, "fly": replace(world.entry.needs["fly"], recipients=("text",))}
        for name, one in list(world.entries.items()):
            world.entries[name] = replace(one, needs=needs, provider_label="Kite post", address=ADDRESS)
        if own:
            world.person, world.modes[SERVICE] = "ana", "own"
        first, second = await world.both(first=("look", "fly"), second=("look",), own_agents=(own, own))
        first["purpose"], first["tools"] = purpose, {name: first["tools_allowed"][name] for name in ticked}

        async def lists():
            return {"kites": {"kites_accounts": "List kite accounts"}}
        provider = tools.ProjectServerTools(door=world.door(), several_kinds=lists)
        [found] = await provider.entries_for(CARD, room=100)
        listed = {tool.operation: tool for tool in await provider.list_tools(SimpleNamespace(resource=found))}
        told = listed[ticked[0]].input_schema["properties"]["account_id"]["description"]
        assert f"{call_name(first['loan_id'])}: {json.dumps(called)}" in told
        context = SimpleNamespace(resource=found, card=CARD, caller=CARD)
        answer = await provider.call_tool(context, operation="kites_accounts", arguments={}, invocation_id="1")
        assert answer.structured_content["ret"]["accounts"][0]["display_name"] == called
        if ticked == ("fly",):
            assert ADDRESS not in repr(listed["fly"]), "nor beside the other account, which may be read"
        provider.called = True
        refused = await provider.call_tool(context, operation=ticked[0], arguments={}, invocation_id="2")
        assert refused.is_error and refused.structured_content["accounts"]
        assert ADDRESS not in repr(refused) and "Ana's" not in repr(refused), "an error names no address"
    go(body())


def test_once_its_yes_has_ended_an_account_has_only_its_number():
    async def body():
        ones = [{**loan(number, ("look",), connector=f"platform:kites:fly:acc-{number}"), "account_names": (f"{number}@kites.example",)}
                for number in (1, 2, 3)]
        door = Door(ones, {"look": "a"}, away={ones[1]["loan_id"]})
        provider, _found = await shown(door)
        [said] = await provider.services()
        assert [one["name"] for one in said["accounts"]] == [
            "Kite post, 1@kites.example", "Kite post 2", "Kite post, 3@kites.example"]
    go(body())
