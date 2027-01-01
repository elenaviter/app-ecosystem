"""The list and the ceiling (``platform_servers``) with the loan's own Card (``platform_loans``): nothing between them is made up."""

from __future__ import annotations

from types import SimpleNamespace

import pytest

from connection_hub.mcp_tool_access import tool_access_meta
import test_platform_servers as listing
from test_platform_loans import SCHEMA, Refused, World, call_name, go, outside

servers = listing.servers
KITES, PAPER = "Kites", "Paper"


def live(*names):
    return tuple({"name": name, "description": name, "inputSchema": SCHEMA} for name in names)


class Joined(World):
    def __init__(self, folder):
        super().__init__(folder)
        self.accounts = [listing.account("one"), listing.account("two"), listing.account("cloud", "sky", ("wind:use",))]
        self.live, self.settings = live("read", "fold", "fly", "post", "accounts"), listing.settings()
        self.grants = {listing.BOX: ["paper:read", "paper:write", "kite:fly"]}
        self.operations = {listing.BOX: ["read", "fold", "fly", "post", "accounts"]}

    def allows_here(self):   # what these servers say of their tools isn't known beforehand: the project allows them all
        names = {"read", "fold", "fly", "post", "accounts"}
        return {"allowed_tools": sorted(names), "without_asking": {**dict.fromkeys(names - {"fly", "post"}, "all"), **self.ticks}}

    @property
    def source(self):
        async def ask(_resource):
            if isinstance(self.live, Exception):
                raise self.live
            return self.live

        async def accounts(owner):
            return self.accounts if owner == "ana" else []
        return servers.PlatformServers(connections=self.settings, secret="s", accounts=accounts, say=servers.ServersSay(ask),
                                       address=lambda resource: listing.URL if resource == listing.BOX else "")

    async def one(self, owner, connector_id, tools):
        return await self.source.one(owner, connector_id, tools)

    async def list_tools(self, url, access):
        # a server that says its tools itself is asked without a Card
        assert url == listing.URL and access in ({card["access_token"] for card in self.cards.cards.values()} | {""})
        return await self.source.tools_at(url)

    async def composition(self, access_id, client_id):
        found = await super().composition(access_id, client_id)
        found.control_card.resource_grants, found.control_card.resource_operations = self.grants, self.operations
        return found

    def allows(self, control, entry, name):
        assert control is self.now
        return servers.allowed(control, entry, name)

    async def lend(self, service, label, own_agents=False):   # as the page does it: from the list, everything ticked
        item = next(one for one in await self.source.offered("ana") if (one["service_label"], one["label"]) == (service, label))
        await self.people.open(owner="ana", session="s", project_ref=outside.LIBRARY, connector_id=item["connector_id"],
                               tools={tool["name"]: tool["descriptor_digest"] for tool in item["tools"]}, own_agents=own_agents)
        return self.records.rows[(await self.yes())["loans"][0]]


@pytest.fixture
def world(tmp_path):
    return Joined(tmp_path)


def test_from_the_list_to_the_answer(world):
    async def body():
        loan = await world.lend(PAPER, "one@example.test")
        [(_, asked)] = world.cards.made
        assert asked["resource_operations"] == {listing.BOX: ["fold", "read"]}
        assert asked["resource_grants"] == {listing.BOX: ["paper:read", "paper:write"]}
        assert asked["account_scope"] == {"shop": {"one": ["sheet:read", "sheet:write"]}}
        assert set((await world.listed())[1]) == {"read", "fold"}
        world.reply = {"ok": True, "account_id": "one"}
        done = await world.try_it("fold")
        assert done.structured_content["account_id"] == call_name(loan["loan_id"])
        assert world.sent[-1][3]["account_id"] == "one"
    go(body())


@pytest.mark.parametrize("change,left", [
    (lambda w: w.grants.update({listing.BOX: ["paper:read"]}), {"read"}),
    (lambda w: w.operations.update({listing.BOX: ["fold"]}), {"fold"}),
    (lambda w: w.operations.update({listing.BOX: ["*"]}), set()),
    (lambda w: w.operations.clear(), set()),
    (lambda w: w.grants.clear(), set()),
    (lambda w: setattr(w, "mode", "union"), {"read", "fold"}),   # "either one" opens nothing more and nothing less here
    (lambda w: w.accounts.pop(0), set()),
    (lambda w: w.accounts.__setitem__(0, listing.account("one", claims=("sheet:read",))), {"read"}),
    (lambda w: w.accounts.__setitem__(0, listing.account("one", incarnation="in-other")), set())])
def test_the_projects_card_and_the_account_decide_at_each_call(world, change, left):
    async def body():
        loan = await world.lend(PAPER, "one@example.test")
        change(world)
        assert set((await world.listed())[1]) == left
        for name in {"read", "fold"} - left:
            with pytest.raises(Refused):
                await world.door().call(access_id="a", client_id="c", loan_id=loan["loan_id"], tool=name,
                                        digest=loan["tools"][name], arguments={})
        assert world.sent == []
    go(body())


def test_two_kinds_and_two_accounts_have_a_card_each(world):
    async def body():
        await world.lend(PAPER, "two@example.test")
        await world.lend(KITES, "cloud@example.test")
        assert [asked["account_scope"] for _, asked in world.cards.made] == [
            {"shop": {"two": ["sheet:read", "sheet:write"]}}, {"sky": {"cloud": ["wind:use"]}}]
        assert set((await world.listed())[1]) == {"read", "fold", "fly"}
    go(body())


# A server whose tools stand nowhere in the settings.
def said(name, group, grants, accounts, **more):
    return {"name": name, "description": name, "inputSchema": SCHEMA, "_meta": tool_access_meta(
        service_id=group, service_label=group.title(), grants=grants, accounts=accounts, **more)}


SHOP, SKY = {"provider_id": "shop", "claims": ["sheet:read"]}, {"provider_id": "sky", "claims": ["wind:use"]}
BY_ITSELF = (said("read", "paper", ["paper:read"], [SHOP]),
             said("fold", "paper", ["paper:write"], [{**SHOP, "claims": ["sheet:read", "sheet:write"]}]),
             said("fly", "kites", ["kite:fly"], [SKY]))


@pytest.fixture
def alone(world):
    world.settings = {"delegated_credentials": {"oauth": {"resources": [
        {"resource": listing.BOX, "label": "Toolbox", "project_decides": True, "tools_from_server": True}]}}}
    world.live = BY_ITSELF
    return world


def test_a_server_the_settings_only_name_is_used_from_the_list_to_the_answer(alone):
    async def body():
        loan = await alone.lend(PAPER, "one@example.test")
        [(_, asked)] = alone.cards.made
        assert asked["resource_operations"] == {listing.BOX: ["fold", "read"]}
        assert asked["resource_grants"] == {listing.BOX: ["paper:read", "paper:write"]}
        assert asked["account_scope"] == {"shop": {"one": ["sheet:read", "sheet:write"]}}
        assert set((await alone.listed())[1]) == {"read", "fold"}
        alone.reply = {"ok": True, "account_id": "one"}
        assert (await alone.try_it("fold")).structured_content["account_id"] == call_name(loan["loan_id"])
        assert alone.sent[-1][3]["account_id"] == "one"
    go(body())


@pytest.mark.parametrize("change, left", [
    (lambda w: w.operations.update({listing.BOX: ["fold"]}), {"fold"}),            # the project's tick is gone
    (lambda w: setattr(w, "live", BY_ITSELF[1:]), {"fold"}),                       # the server has the tool no longer
    (lambda w: setattr(w, "live", (*BY_ITSELF, said("new", "paper", ["paper:read"], [SHOP]))), {"read", "fold"}),
    (lambda w: setattr(w, "live", (said("read", "paper", ["paper:write"], [SHOP]), *BY_ITSELF[1:])), {"read", "fold"}),
])
def test_an_agent_sees_and_calls_only_what_the_project_and_the_person_allowed(alone, change, left):
    async def body():
        loan = await alone.lend(PAPER, "one@example.test")
        change(alone)
        listed = set((await alone.listed())[1])
        assert listed <= left and "new" not in listed
        with pytest.raises(Refused):
            await alone.door().call(access_id="a", client_id="c", loan_id=loan["loan_id"], tool="new", digest="0" * 64, arguments={})
        for name in {"read", "fold"} - listed:
            with pytest.raises(Refused):
                await alone.door().call(access_id="a", client_id="c", loan_id=loan["loan_id"], tool=name,
                                        digest=loan["tools"][name], arguments={})
        assert alone.sent == []
    go(body())


def test_a_server_that_does_not_answer_is_said_to_the_agent_and_no_list_takes_its_place(alone, monkeypatch):
    async def body():
        loan = await alone.lend(PAPER, "one@example.test")
        alone.live = RuntimeError("away")
        provider = outside.tools.ProjectServerTools(door=alone.door())
        card = SimpleNamespace(access_id="a", client_id="c", identity_scope="person", control_card=None)
        monkeypatch.setattr(outside.tools, "project_of", lambda _card: outside.LIBRARY)
        assert await provider.entries_for(card, room=100) and (await alone.listed())[1] == {}
        [heard] = await provider.services()
        assert (heard["state"], heard["tools"]) == ("unavailable", []), "not a service without tools"
        with pytest.raises(Refused, match="project_server_unavailable") as refusal:
            await alone.door().call(access_id="a", client_id="c", loan_id=loan["loan_id"], tool="read",
                                    digest=loan["tools"]["read"], arguments={})
        assert refusal.value.retryable and alone.sent == [] and not loan["ended_at"]
        alone.live = BY_ITSELF
        assert set((await alone.listed())[1]) == {"read", "fold"}, "and it is back by itself"
    go(body())


@pytest.mark.parametrize("now, goes", [
    ({}, True), ({"mailbox": "read"}, True), ({"mailbox": "search"}, True), ({"not_given": ["text"]}, False),
    ({"recipients": ["text"]}, False), ({"recipients": ["text"], "sends": True}, False)])
def test_an_earlier_yes_goes_over_to_what_the_server_says_itself(world, now, goes):
    """The settings listed the tool when its person said yes; then the server does."""
    async def body():
        loan = dict(await world.lend(PAPER, "one@example.test"))

        async def rights(*, client_id, **_):
            return next({name: asked[name] for name in ("resource_grants", "resource_operations", "account_scope")}
                        for _user, asked in world.cards.made if asked["client_id"] == client_id)

        async def goes_over(row, over):
            world.records.rows[row["loan_id"]] = {**world.records.rows[row["loan_id"]], "access_allowed": dict(over)}
            return world.records.rows[row["loan_id"]]
        world.cards.agent_card_rights, world.records.goes_over = rights, goes_over
        words = {tool["name"]: tool for tool in world.live}
        by_itself = {name: said(name, "paper", grants, [{"provider_id": "shop", "claims": claims}], **more) for name, grants, claims, more in (
            ("read", ["paper:read"], ["sheet:read"], now), ("fold", ["paper:write"], ["sheet:read", "sheet:write"], {}))}
        world.live = tuple({**words[name], "_meta": tool["_meta"]} for name, tool in by_itself.items())
        world.settings = {"delegated_credentials": {"oauth": {"resources": [
            {"resource": listing.BOX, "label": "Toolbox", "project_decides": True, "tools_from_server": True,
             "operation_groups": world.settings["delegated_credentials"]["oauth"]["resources"][0].get("operation_groups", {})}]}}}
        entry = await world.source.one("ana", loan["connector_id"], None)
        # what only sending needs is given to no tool that doesn't say it sends: here the sending one needs what folding needs too
        kept = {"read"} if now.get("sends") else {"read", "fold"}
        assert entry is not None and set(entry.said) == set(entry.needs) == kept, "the same kind and account as before"
        assert set((await world.listed())[1]) == (kept if goes else kept - {"read"})
        assert len(world.cards.made) == 1
    go(body())
