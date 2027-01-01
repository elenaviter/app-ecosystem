"""An account lent at one of this platform's own servers: the whole way, with a made-up server and made-up tools."""

from __future__ import annotations

import asyncio
import json
import os
from dataclasses import replace
from types import SimpleNamespace

import pytest

import test_project_servers as outside
from connection_hub.delegated_gateway import DelegatedGatewayError
from connection_hub.delegated_credentials.cards.identity import stable_resident_access_id
from connection_hub.remote_mcp.models import RemoteMCPTool
from hub_services import hub_service

platform = hub_service("platform_loans")
call_name = hub_service("project_account_loan").call_name
use, people, tools = outside.use, outside.people, outside.tools
Refused = outside.accounts_use.ProjectAccountRefused
go, refuses = outside.go, outside.refuses

SERVER = "*/kites@1-0/public/mcp/kites*"
SERVICE = "https://hub.example/hidden/" + "a" * 24
KITE = "platform:kites:fly:acc-1"
SCHEMA = {"type": "object", "properties": {"text": {"type": "string"}, "account_id": {"type": "string"}},
          "required": ["text", "account_id"]}
ACCESS = "access-of-the-loan-0001"


def tool(name, description="", more=()):
    """``more``: further fields a call may name, of any kind."""
    return RemoteMCPTool.build(connector_id=platform.TOOLS_OF, name=name, description=description or f"{name} it",
                               input_schema={**SCHEMA, "properties": {**SCHEMA["properties"], **{one: {} for one in more}}})


def entry(**changes):
    return replace(platform.PlatformEntry(
        connector_id=KITE, label="Ana's kites", service=SERVICE, provider_id="kites", account_id="acc-1", incarnation="one",
        connected=True, resource=SERVER, url="https://hub.example/kites@1-0/public/mcp/kites",
        tools=(tool("look"), tool("fly")), private=("ana@kites.example",),
        needs={"look": platform.ToolNeeds(("kites:read",), ("sky:read",)),
               "fly": platform.ToolNeeds(("kites:write",), ("sky:read", "sky:write"))}), **changes)


class Cards:
    """The service for Cards, as far as a loan uses it."""

    def __init__(self):
        self.made, self.ended, self.cards, self.now, self.answer = [], [], {}, 1000.0, None

    async def create_access(self, user, **asked):
        if self.answer is not None:
            return self.answer
        self.made.append((user, asked))
        access = f"{ACCESS}{len(self.made)}"
        self.cards[asked["client_id"]] = {"access_token": access, "expires_at": self.now + asked["ttl_seconds"],
                                          "resource_operations": asked["resource_operations"]}
        return {"ok": True, "access_token": access}

    async def agent_access_token(self, *, client_id, **_):
        return self.cards.get(client_id)

    async def revoke_access(self, user, *, access_id):
        self.ended.append((user, access_id))
        self.cards.clear()
        return {"ok": True}


class World(outside.World):
    def __init__(self, folder):
        super().__init__(folder)
        self.records.set_tools = self.set_tools
        self.entry, self.cards, self.sent, self.ceiling, self.each = entry(), Cards(), [], {"look", "fly"}, False
        self.files = True     # the project's yes was given when the tool already took files
        self.control = True   # False: the project's Card is gone; None: the agent's own is
        self.reply, self.roles = {"ok": True, "ret": {"account_id": "acc-1", "height": 7}}, ["registered"]

    async def set_tools(self, *, loan_id, tools, changed_by, **_):
        """As the store does it: the lender's own change is the new limit, an admin's isn't."""
        row = self.records.rows[loan_id]
        self.records.rows[loan_id] = {**row, "tools": tools, "tools_allowed": tools if changed_by == "ana" else row["tools_allowed"]}
        return self.records.rows[loan_id]

    async def composition(self, access_id, client_id):
        found = await super().composition(access_id, client_id)
        self.now = found.control_card
        return None if self.control is None else found if self.control else SimpleNamespace(
            caller_card=found.caller_card, control_card=None)

    def allows(self, control, entry, name):
        assert control is self.now   # the project's Card as it is at this moment, and no other
        return entry.resource == SERVER and name in self.ceiling

    async def one(self, owner, connector_id, tools):
        if not self.entry or (owner, connector_id) != ("ana", self.entry.connector_id):
            return None
        return self.entry if tools is None else replace(self.entry, tools=tuple(await tools(self.entry.url)))

    async def list_tools(self, url, access):
        assert url == self.entry.url and access in {card["access_token"] for card in self.cards.cards.values()}
        return self.entry.tools

    async def present(self, subject):
        return {"user_id": subject, "roles": self.roles}

    async def asks_platform(self, _found, _resource):
        return self.each

    async def send(self, url, access, name, arguments):
        self.sent.append((url, access, name, arguments))
        if isinstance(self.reply, Exception):
            raise self.reply
        return self.reply

    def platform(self):
        async def access():
            return self.cards
        return platform.PlatformLoans(
            one=self.one, list_tools=self.list_tools, allowed=self.allows, files_too=lambda *_: self.files,
            asks_each_time=self.asks_platform, send=self.send,
            cards=platform.LoanCards(access=access, person=self.present, clock=lambda: self.cards.now))

    @property
    def people(self):
        found = super().people
        found._platform = self.platform()
        return found

    def door(self):
        found = super().door()
        found._platform = self.platform()
        return found

    async def lend_kite(self, names=("look", "fly"), own_agents=False, project=outside.LIBRARY):
        chosen = {one.name: one.descriptor_digest for one in self.entry.tools if one.name in names}
        await self.people.open(owner="ana", session="s", project_ref=project, connector_id=self.entry.connector_id, tools=chosen,
                               own_agents=own_agents)
        [loan_id] = (await self.yes())["loans"]
        return self.records.rows[loan_id]

    async def call(self, listed, **arguments):
        """An agent names the account the tool names; ``account_id=None`` leaves it out."""
        named = listed.input_schema["properties"].get("account_id")
        if named and "account_id" not in arguments:
            arguments["account_id"] = named["enum"][0]
        return await super().call(listed, **{name: one for name, one in arguments.items() if one is not None})

    async def try_it(self, name="fly", **arguments):
        found = (await self.listed())[1].get(name)
        return None if found is None else await self.call(found, **(arguments or {"text": "up"}))


@pytest.fixture
def world(tmp_path):
    return World(tmp_path)


def test_the_loans_card_holds_the_ticked_tools_one_account_and_the_rights_they_need(world):
    async def body():
        world.switch = "off"   # the switch for outside servers says nothing about this platform's own
        loan = await world.lend_kite(("fly",))
        [(user, asked)] = world.cards.made
        assert user == {"user_id": "ana", "roles": ["registered"]}
        assert asked["client_id"] == f"connection-hub-loan:{loan['loan_id']}" and asked["merge_existing"] is False
        assert asked["resource_operations"] == {SERVER: ["fly"]} and asked["resource_grants"] == {SERVER: ["kites:write"]}
        assert asked["account_scope"] == {"kites": {"acc-1": ["sky:read", "sky:write"]}} and asked["ttl_seconds"] == 3600
        _, listed = await world.listed()
        assert list(listed) == ["fly"]
        assert listed["fly"].input_schema["properties"].keys() == {"text"} and listed["fly"].input_schema["required"] == ["text"]
        done = await world.try_it()
        assert not done.is_error and done.structured_content["ret"] == {"account_id": call_name(loan["loan_id"]), "height": 7}
        [(url, access, name, arguments)] = world.sent
        assert (name, arguments) == ("fly", {"text": "up", "account_id": "acc-1"})
        assert access not in repr((listed, done, world.rows, world.told, loan)) and access == f"{ACCESS}1"
        assert world.rows == [("fly", "")] and len(world.cards.made) == 1
    go(body())


def test_outside_servers_and_this_platforms_own_stand_in_one_list(world):
    async def body():
        await world.lend(names=("search",))
        await world.lend_kite(("look",))
        assert set((await world.listed())[1]) == {"search", "look"}
        world.switch = "off"
        assert set((await world.listed())[1]) == {"look"}
        world.switch, world.ceiling = "on", set()
        assert set((await world.listed())[1]) == {"search"}
    go(body())


def test_each_of_these_takes_the_tool_out_of_the_list_and_stops_a_call(tmp_path):
    changes = {
        "ceiling": lambda w, loan: w.ceiling.discard("fly"),
        "the project's Card is gone": lambda w, loan: setattr(w, "control", False),
        "the agent's Card is gone": lambda w, loan: setattr(w, "control", None),
        "a tool the platform no longer has": lambda w, loan: setattr(w, "entry", entry(tools=(tool("look"),), needs={
            "look": w.entry.needs["look"]})),
        "asked each time": lambda w, loan: setattr(w, "each", True),
        "off for this agent": lambda w, loan: setattr(w, "choice", False),
        "loan ended": lambda w, loan: loan.update(ended_at="now"),
        "tool taken out": lambda w, loan: loan.update(tools={"look": loan["tools"]["look"]}),
        "another project's agent": lambda w, loan: setattr(w, "project", outside.CHOIR),
        "account gone": lambda w, loan: setattr(w, "entry", None),
        "signed in anew": lambda w, loan: setattr(w, "entry", entry(incarnation="two")),
        "signed out": lambda w, loan: setattr(w, "entry", entry(connected=False)),
        "tool changed": lambda w, loan: setattr(w, "entry", entry(tools=(tool("look"), tool("fly", "Fly away")))),
    }

    async def one(name, folder, change):
        world = World(folder)
        loan = await world.lend_kite()
        digest = loan["tools"]["fly"]
        change(world, loan)
        try:
            assert "fly" not in (await world.listed())[1], name
        except Refused:
            pass
        now = world.entry and next((one.descriptor_digest for one in world.entry.tools if one.name == "fly"), "")
        with pytest.raises(Refused):   # the door by itself, whatever the list said
            await world.door().call(access_id="a", client_id="c", loan_id=loan["loan_id"], tool="fly", digest=now or digest,
                                    arguments={"text": "up"})
        assert world.sent == [], name
    for number, (name, change) in enumerate(changes.items()):
        (tmp_path / str(number)).mkdir()
        go(one(name, tmp_path / str(number), change))


def test_a_loan_for_ones_own_agents_opens_for_nobody_elses(world):
    async def body():
        world.modes[SERVICE] = "own"
        loan = await world.lend_kite(own_agents=True)
        assert (await world.listed())[1] == {}   # owner-1's agent
        await refuses("project_account_loan_not_found", world.door().call(
            access_id="a", client_id="c", loan_id=loan["loan_id"], tool="fly", digest=loan["tools"]["fly"], arguments={}))
        assert world.sent == []
        world.person = "ana"
        assert not (await world.try_it()).is_error and len(world.sent) == 1
    go(body())


def test_an_account_an_agent_names_is_refused(world):
    async def body():
        await world.lend_kite()
        found = (await world.listed())[1]["fly"]
        for account in ("acc-1", "acc-2", ""):
            try:
                assert (await world.call(found, text="up", account_id=account)).is_error
            except DelegatedGatewayError:
                pass
        assert world.sent == []
    go(body())


def test_every_end_ends_the_card_too(tmp_path):
    async def ends(world, loan, how):
        await how(world, loan)
        card = stable_resident_access_id("ana", f"connection-hub-loan:{loan['loan_id']}")
        assert loan["ended_at"] and ({"user_id": "ana"}, card) in world.cards.ended
        assert (await world.listed())[1] == {}

    async def lender(world, loan):
        await world.people.end(owner="ana", project_ref=outside.LIBRARY, loan_id=loan["loan_id"])

    async def admin(world, loan):
        await world.people.end(owner="ben", project_ref=outside.LIBRARY, loan_id=loan["loan_id"])

    async def role(world, loan):
        world.role = outside.accounts_use.LenderRole(False)
        assert (await world.try_it()).is_error

    async def right(world, loan):   # the platform no longer lets the lender lend this: found when the access is renewed
        world.cards.now += 2000
        world.cards.answer = {"ok": False, "error": "delegated_access_grants_not_delegable"}
        await refuses("lender_may_not_lend_this", world.door().call(
            access_id="a", client_id="c", loan_id=loan["loan_id"], tool="fly", digest=loan["tools"]["fly"], arguments={}))

    async def replaced(world, loan):
        world.entry = entry(connector_id="platform:kites:fly:acc-2", account_id="acc-2")
        await world.lend_kite()
        world.ceiling = set()

    for number, how in enumerate((lender, admin, role, right, replaced)):
        (tmp_path / str(number)).mkdir()
        world = World(tmp_path / str(number))
        go(ends(world, go(world.lend_kite()), how))


def test_the_access_is_renewed_at_a_call_with_the_roles_of_now(world):
    async def body():
        await world.lend_kite(("look",))
        world.cards.now += 1700
        await world.try_it("look")
        assert len(world.cards.made) == 1
        world.cards.now += 200   # less than half is left
        world.roles = ["registered", "later"]
        await world.try_it("look")
        await world.try_it("look")
        assert len(world.cards.made) == 2 and world.cards.made[1][0]["roles"] == ["registered", "later"]
        assert world.cards.made[1][1] == world.cards.made[0][1] and world.sent[-1][1] == f"{ACCESS}2"
    go(body())


@pytest.mark.parametrize("needs", [
    platform.ToolNeeds((), ("sky:read",)), platform.ToolNeeds(("kites:read",), ()), platform.ToolNeeds(("kites:read",), ("*",)),
    platform.ToolNeeds(("kites:read",), ("",)), None])
def test_no_card_and_no_loan_where_a_right_is_missing_or_every_one(world, needs):
    async def body():
        world.entry = entry(needs={"look": needs} if needs else {})
        with pytest.raises(Refused, match="project_server_rights_unclear"):
            await world.lend_kite(("look",))
        assert world.cards.made == [] and all(loan["ended_at"] for loan in world.records.rows.values())
    go(body())


@pytest.mark.parametrize("reply,said", [
    ({"ok": False, "error": {"code": "reconnect_required", "message": "x"}}, "lender_must_sign_in_again"),
    ({"ok": False, "error": {"code": "account_required", "candidates": [{"account_id": "acc-2"}]}}, "lender_must_sign_in_again"),
    ({"ok": False, "error": "needs_connected_account_consent", "connection_hub_url": "https://hub.example/x"},
     "lender_must_sign_in_again"),
    ({"ok": False, "error": "failed", "message": "see https://hub.example/x"}, "project_server_refused_it"),
    ({"ok": False, "error": "failed", "message": "ana@kites.example may not"}, "project_server_refused_it"),
    ({"is_error": True, "content": [{"type": "text", "text": "acc-1 may not"}]}, "project_server_refused_it"),
    ({"ok": True, "ret": f"you sent {ACCESS}1"}, "project_server_answer_holds_the_sign_in"),
])
def test_what_is_for_the_lender_never_reaches_the_agent(world, reply, said):
    async def body():
        await world.lend_kite()
        world.reply = reply
        done = await world.try_it()
        assert done.is_error and done.structured_content["error"] == said
        assert not any(word in repr(done) for word in ("http", "ana@", "acc-", ACCESS))
    go(body())


def test_an_ordinary_refusal_arrives_as_the_server_said_it(world):
    async def body():
        await world.lend_kite()
        for word in ("no_wind", "title_required"):
            world.reply = {"ok": False, "error": word, "message": "Not today."}
            assert (await world.try_it()).structured_content == world.reply
    go(body())


def test_a_failure_of_the_call_says_nothing_of_the_access(world, caplog):
    async def body():
        await world.lend_kite()
        world.reply = RuntimeError(f"Bearer {ACCESS}1 at https://hub.example")
        done = await world.try_it()
        assert done.is_error and ACCESS not in repr(done) and ACCESS not in caplog.text and "hub.example" not in repr(done)
    go(body())


def test_a_persons_list_of_cards_leaves_out_those_of_loans():
    listing = {"ok": True, "items": [{"client_id": "connection-hub-loan:look"}, {"client_id": "mine"}]}
    assert platform.without_loan_cards(listing) == {"ok": True, "items": [{"client_id": "mine"}]}


# With the real service for Cards, its records in files, Redis and PostgreSQL, and the transactions of Cards switched on as on a board.

REDIS, DSN = os.environ.get("REDIS_URL") or "", os.environ.get("CONNECTION_HUB_TEST_POSTGRES_DSN") or ""


@pytest.mark.skipif(not REDIS or not DSN, reason="REDIS_URL and CONNECTION_HUB_TEST_POSTGRES_DSN are not both set")
def test_a_real_card_is_made_found_replaced_ended_and_made_again(tmp_path, monkeypatch):
    import uuid
    import asyncpg
    import redis.asyncio as redis_asyncio
    from connection_hub.delegated_credentials.automation_access import AutomationAccessService
    from connection_hub.delegated_credentials.cards.composition import bind_card_transactions, postgres_decision_store
    from connection_hub.delegated_credentials.oauth.config import oauth_delegated_config_from_connections
    from kdcube_ai_app.apps.chat.sdk.integrations.connection_hub.delegated_credentials.tests import (
        test_automation_access as real,
    )

    async def body():
        client = redis_asyncio.from_url(REDIS)
        names = {"tenant": f"t-{uuid.uuid4().hex[:8]}", "project": f"p-{uuid.uuid4().hex[:8]}"}
        connections = {"delegated_credentials": {"oauth": {
            "enabled": True,
            "capabilities": [{"grant": one, "label": one, "delegable_roles": ["registered"]} for one in ("kites:read", "kites:write")],
            "resources": [{"resource": SERVER, "label": "Kites", "grants": ["kites:read", "kites:write"], "tools": {
                "look": {"label": "look", "grants": ["kites:read"]}, "fly": {"label": "fly", "grants": ["kites:write"]}}}]}}}
        persistence, grants = real.DurableCardPersistence(
            redis=client, card_store=real.BundleStorageDelegatedCardStore(tmp_path), **names), real._Store()
        service = AutomationAccessService(
            catalog_resolver=real._CatalogResolver(connections=connections), redis=real._Redis(), **names,
            card_persistence=persistence,
            config=oauth_delegated_config_from_connections(connections), grant_store=grants,
            authority=real._Authority(), minter=real._minter)
        pool = await asyncpg.create_pool(DSN, min_size=1, max_size=4)
        bind_card_transactions(service, persistence=persistence, decisions=await postgres_decision_store(pool, **names),
                               grant_store=grants, policies=None)
        roles = ["registered"]

        async def access():
            return service

        async def person(subject):
            return {"user_id": subject, "roles": roles, "permissions": []}
        cards = platform.LoanCards(access=access, person=person)
        kite = entry()
        digests = {one.name: one.descriptor_digest for one in kite.tools}
        loan = {"loan_id": "a" * 32, "lender_subject": "ana", "tools_allowed": digests}
        name = platform.client_of(loan["loan_id"])
        card = stable_resident_access_id("ana", name)
        assert await cards.make(loan, kite)
        held = await service._load_record(card, grantor_subject="ana")
        assert (held.resource_operations, held.account_scope) == (
            {SERVER: ("fly", "look")}, {"kites": {"acc-1": ("sky:read", "sky:write")}})
        assert await cards.access(loan, kite) == held.access_token
        fewer = {**loan, "tools_allowed": {"look": digests["look"]}}
        await cards.access(fewer, kite)   # fewer tools: replaced, nothing of before stays
        held = await service._load_record(card, grantor_subject="ana")
        assert (held.resource_operations, held.resource_grants, held.account_scope) == (
            {SERVER: ("look",)}, {SERVER: ("kites:read",)}, {"kites": {"acc-1": ("sky:read",)}})
        listed = await service.list_access({"user_id": "ana", "roles": roles})
        assert [one["client_id"] for one in listed["items"]] == [name]
        assert platform.without_loan_cards(listed)["items"] == []
        await cards.end(loan)
        assert await service._load_record(card, grantor_subject="ana") is None
        assert await service.agent_access_token(grantor_subject="ana", client_id=name, resources=[SERVER]) is None
        assert await cards.access(loan, kite)   # an open loan whose lender changed it: the same card again
        assert (await service._load_record(card, grantor_subject="ana")).resource_operations == {SERVER: ("fly", "look")}
        await cards.end(loan)
        roles.clear()
        with pytest.raises(platform.LenderMayNot):
            await cards.make(loan, kite)
        await client.aclose()
        await pool.close()
    asyncio.run(body())


def test_a_call_and_a_disconnect_meet_and_no_card_stays(world):
    """The lender ends the loan while its access is being renewed: the Card that is made then ends as well."""
    async def body():
        loan = await world.lend_kite()
        world.cards.now += 2000
        create, listed = world.cards.create_access, (await world.listed())[1]["fly"]
        world.cards.cards.clear()

        async def meanwhile(user, **asked):
            made = await create(user, **asked)
            loan["ended_at"] = "now"
            return made
        world.cards.create_access = meanwhile
        with pytest.raises(DelegatedGatewayError, match="project_account_loan_ended"):
            await world.call(listed, text="up")
        assert world.sent == [] and world.cards.cards == {} and len(world.cards.ended) == 1
    go(body())


def test_what_the_lender_or_an_admin_lowers(world):
    async def body():
        loan = await world.lend_kite()
        await world.people.lower(owner="ben", project_ref=outside.LIBRARY, loan_id=loan["loan_id"], tools=["look"])
        assert set((await world.listed())[1]) == {"look"} and len(world.cards.made) == 1   # the record alone, the admin's to undo
        await world.people.lower(owner="ana", project_ref=outside.LIBRARY, loan_id=loan["loan_id"], tools=["look"])
        assert set((await world.listed())[1]) == {"look"}
        assert world.cards.made[-1][1]["resource_operations"] == {SERVER: ["look"]} and len(world.cards.made) == 2
    go(body())


def test_the_card_hears_of_a_new_yes_and_of_nothing_the_lender_has_not_seen(world):
    def told():
        return world.cards.made[-1][1]["_accepted_operations"]

    async def body():
        world.entry = entry(said={"look": "1" * 64, "fly": "2" * 64})
        await world.lend_kite()
        assert told() == {SERVER: ["fly", "look"]}
        loan = await world.lend_kite()
        await world.platform().cards.make(loan, entry(said={"look": "1" * 64, "fly": "3" * 64}))
        assert told() == {SERVER: ["look"]}, "a renewal after the server changed the other one"
        await world.platform().cards.make(loan, entry())
        assert told() == {SERVER: []}, "a server that doesn't say its tools itself"
    go(body())


def test_nobody_else_learns_the_name_of_the_account_from_an_agents_list(world):
    async def body():
        await world.lend_kite()
        assert "Ana's kites" not in repr((await world.listed())[1])
    go(body())


def test_a_member_reads_a_shared_kind_in_the_words_told_to_themselves(world):
    async def body():
        loan = await world.lend_kite()
        sent, cards, looked = len(world.sent), len(world.cards.made), []

        async def seen_by(person, resource):
            looked.append((person, resource))
            if world.away:
                raise ConnectionError("own.example")
            return world.entry.tools

        async def read():
            people = world.people
            people._seen_by = seen_by
            return (await people.shared(member="carl", project_ref=outside.LIBRARY))["loans"]
        world.away = False
        [row] = await read()
        assert looked == [("carl", SERVER)] and row["service_label"] == world.entry.service_label
        assert row["tools"] == [{"name": one.name, "description": one.description} for one in sorted(world.entry.tools, key=lambda one: one.name)]
        assert (len(world.sent), len(world.cards.made)) == (sent, cards), "no card of the loan and no call"
        assert not any(one in repr(row) for one in (world.entry.account_id, world.entry.label, *world.entry.private, loan["connector_id"]))
        world.away = True
        assert [one["description"] for one in (await read())[0]["tools"]] == ["", ""]
    go(body())


@pytest.mark.parametrize(
    "allowed, expected",
    [
        ({"draft"}, {"draft_slot"}),
        ({"send"}, {"send_slot"}),
        ({"draft", "send"}, {"send_slot"}),
        (set(), set()),
    ],
)
def test_upload_places_follow_each_file_tools_own_grants_and_claims(world, allowed, expected):
    target = entry(needs={
        "draft": platform.ToolNeeds(("mail:draft",), ("draft",), shown_files=("files",)),
        "send": platform.ToolNeeds(("mail:send",), ("send",), shown_files=("files",), sends=True),
        "draft_slot": platform.ToolNeeds(("mail:draft",), ("draft",), place=True),
        "send_slot": platform.ToolNeeds(("mail:send",), ("send",), place=True),
        "wrong_grant": platform.ToolNeeds(("mail:write",), ("draft",), place=True),
        "wrong_claim": platform.ToolNeeds(("mail:draft",), ("send",), place=True),
    })
    connector = SimpleNamespace(entry=target)
    counting = hub_service("said_yeses").counting
    platform_loans = world.platform()
    world.ceiling = allowed.copy()
    world.now = object()
    loan = {"tools_allowed": dict.fromkeys(allowed, "approved")}
    assert set(platform_loans.places(world.now, connector, loan, allowed)) == expected
    assert set(counting(loan, target)) == allowed | expected

    if "send" in allowed:
        world.ceiling.remove("send")
        expected_after = {"draft_slot"} if "draft" in allowed else set()
        assert set(platform_loans.places(world.now, connector, loan, allowed)) == expected_after
        loan["tools_allowed"].pop("send")
        assert set(counting(loan, target)) == (allowed - {"send"}) | expected_after


def test_of_several_places_that_fit_the_one_with_the_tools_own_rights_is_taken(world, caplog):
    file_places = hub_service("said_yeses").file_places
    needs = {
        "send": platform.ToolNeeds(("mail:draft", "mail:send"), ("draft", "send"), shown_files=("files",), sends=True),
        "draft_slot": platform.ToolNeeds(("mail:draft",), ("draft",), place=True),
        "send_slot": platform.ToolNeeds(("mail:draft", "mail:send"), ("draft", "send"), place=True),
    }
    assert file_places(entry(needs=needs), ["send"]) == ["send_slot"] and not caplog.records
    needs["send_slot"] = platform.ToolNeeds(("mail:send",), ("send",), place=True)
    assert file_places(entry(needs=needs), ["send"]) == [], "none is its own: nobody guesses"
    assert "2 fit equally well" in caplog.text
