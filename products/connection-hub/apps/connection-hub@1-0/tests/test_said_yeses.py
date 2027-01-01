"""A yes to a tool the server says itself: bound to its access too, and an earlier one goes over only where nothing grew."""

from __future__ import annotations

import os
import uuid
from dataclasses import replace

import pytest
from types import SimpleNamespace

from connection_hub.delegated_gateway import DelegatedGatewayError

import test_platform_loans as one_account
import test_old_yeses as before_services
from hub_services import hub_service
from test_platform_loans import KITE, SERVER, SERVICE, Refused, World, entry, go, platform, refuses

said_yeses = hub_service("said_yeses")
loans = hub_service("project_server_loan")
LOOK, FLY = platform.ToolNeeds(("kites:read",), ("sky:read",)), platform.ToolNeeds(("kites:write",), ("sky:read", "sky:write"))
SAID = {"look": "1" * 64, "fly": "2" * 64}


async def rights(cards, client_id):
    """As the service answers for a Card, also when its access has run out."""
    asked = next((asked for _user, asked in reversed(cards.made) if asked["client_id"] == client_id), None)
    return asked and {name: asked[name] for name in ("resource_grants", "resource_operations", "account_scope")}


class Said(World):
    """The settings listed the tools; from ``says`` on the server does, each with the access it needs."""

    def __init__(self, folder):
        super().__init__(folder)
        self.no_card, self.wrote, self.broken = False, 0, None

        async def agent_card_rights(*, grantor_subject, client_id):
            if self.broken:
                raise self.broken
            assert grantor_subject == "ana"
            return None if self.no_card else await rights(self.cards, client_id)
        self.cards.agent_card_rights = agent_card_rights

        async def goes_over(loan, over):
            row = self.records.rows[loan["loan_id"]]
            self.wrote += 1
            self.records.rows[loan["loan_id"]] = {**row, "access_allowed": {**over, **(row.get("access_allowed") or {})}}
            return self.records.rows[loan["loan_id"]]
        self.records.goes_over = goes_over

    async def list_tools(self, url, access):
        if not self.entry.said:
            return await super().list_tools(url, access)
        assert access == ""   # no Card is made to look
        return self.entry.tools

    def says(self, look=LOOK, fly=FLY, *, said=None):
        self.entry = replace(self.entry, needs={"look": look, "fly": fly}, said=said or SAID)

    def of(self, loan):
        return self.records.rows[loan["loan_id"]]

    def plain(self):
        return {one.name: one.descriptor_digest for one in self.entry.tools}

    async def lend_said(self, names=("look", "fly")):
        chosen = {name: digest for name, digest in self.plain().items() if name in names}
        await self.people.open(owner="ana", session="s", project_ref=one_account.outside.LIBRARY, connector_id=KITE, tools=chosen)
        [loan_id] = (await self.yes())["loans"]
        return self.records.rows[loan_id]

    async def stopped(self, name):
        """Not in the list, and a call that names it all the same is refused and written down."""
        listed = (await self.listed())[1]
        loan = self.new()
        with pytest.raises(Refused) as refusal:
            await self.door().call(access_id="a", client_id="c", loan_id=loan["loan_id"], tool=name, digest=self.plain()[name], arguments={})
        assert refusal.value.reason == "project_server_tool_changed" and self.rows[-1] == (name, "project_server_tool_changed")
        return name not in listed

    def new(self):
        return next(row for row in self.records.rows.values() if not row["ended_at"])


@pytest.fixture
def world(tmp_path, monkeypatch):
    monkeypatch.setattr(hub_service("each_time"), "A_SHARED_ACCOUNT_SENDS", True)
    return Said(tmp_path)


def test_a_yes_is_bound_to_what_the_tool_is_and_to_its_access():
    assert said_yeses.yes_digest("a" * 64, "") == "a" * 64   # a tool of the settings: as it always was
    both = said_yeses.yes_digest("a" * 64, "b" * 64)
    assert loans.checked_tools({"look": both}) == {"look": both}
    assert len({both, "a" * 64, "b" * 64, said_yeses.yes_digest("b" * 64, "a" * 64), said_yeses.yes_digest("a" * 64, "c" * 64)}) == 5


@pytest.mark.parametrize("ran_out", [False, True])
def test_the_same_rights_go_over_once_and_nobody_is_asked(world, ran_out):
    async def body():
        loan = dict(await world.lend_kite())
        names = {name: one.name for name, one in (await world.listed())[1].items()}
        world.says()
        world.cards.now += 5000 if ran_out else 0
        _, listed = await world.listed()
        assert set(listed) == {"look", "fly"} and world.of(loan) == {**loan, "access_allowed": SAID}   # no other yes
        assert {name: one.name for name, one in listed.items()} == names   # an agent that has the list goes on with it
        assert len(world.cards.made) == 1   # looking made no Card
        assert not (await world.try_it("look")).is_error and not (await world.try_it("fly")).is_error
        assert world.wrote == 1 and len(world.cards.made) == (2 if ran_out else 1)
        first, *renewed = [{**asked} for _user, asked in world.cards.made]
        assert first.pop("_accepted_operations") == {SERVER: []}   # the server said nothing yet
        assert [one.pop("_accepted_operations") for one in renewed] == [{SERVER: ["fly", "look"]}] * len(renewed)
        assert all(one == first for one in renewed)
    go(body())


def test_a_call_that_comes_before_any_list_goes_over_too(world):
    async def body():
        await world.lend_kite()
        _, listed = await world.listed()
        world.says()
        assert not (await world.call(listed["fly"], text="up")).is_error and world.wrote == 1
    go(body())


@pytest.mark.parametrize("more", [
    {"fly": replace(FLY, grants=("kites:sell", "kites:write"))}, {"fly": replace(FLY, claims=("sky:read", "sky:sell", "sky:write"))},
    {"fly": replace(FLY, claims=("space:write",))}, {"fly": replace(FLY, grants=())}, {"fly": replace(FLY, claims=())},
    {"fly": replace(FLY, recipients=("to",))}, {"fly": replace(FLY, recipients=("to",), sends=True)},
    {"fly": replace(FLY, not_given=("text",))}, {"fly": replace(FLY, our_reader="read")},   # the Card is no such mailbox's
])
def test_a_tool_that_asks_for_more_or_says_a_mark_stops_alone_until_a_new_yes(world, more):
    async def body():
        loan = dict(await world.lend_kite())
        world.says(**more)
        for ran_out in (False, True):
            world.cards.now += 5000 if ran_out else 0
            assert set((await world.listed())[1]) == {"look"}
            assert await world.stopped("fly") and not (await world.try_it("look")).is_error
        assert [sent[2] for sent in world.sent] == ["look", "look"]
        assert world.of(loan) == {**loan, "access_allowed": {"look": SAID["look"]}}
        # the Card was renewed for the other tool, and took none of what the server now asks for
        asked = world.cards.made[-1][1]
        assert asked["resource_operations"] == {SERVER: ["look"]} and asked["resource_grants"] == {SERVER: ["kites:read"]}
        assert asked["account_scope"] == {"kites": {"acc-1": ["sky:read"]}}
    go(body())


def test_a_new_yes_is_bound_to_both_and_stops_with_the_next_change_of_either(world):
    async def body():
        world.says()
        loan = await world.lend_said()
        assert loan["access_allowed"] == SAID and set((await world.listed())[1]) == {"look", "fly"} and world.wrote == 0
        world.says(said={**SAID, "fly": "3" * 64})   # another access, in the same words
        assert set((await world.listed())[1]) == {"look"} and await world.stopped("fly")
        world.says()
        assert set((await world.listed())[1]) == {"look", "fly"}   # as it was agreed to
        world.entry = replace(world.entry, tools=(one_account.tool("look", "says something else"), world.entry.tools[1]))
        assert set((await world.listed())[1]) == {"fly"} and world.wrote == 0
    go(body())


def test_the_page_takes_a_yes_only_with_the_access_and_calls_what_went_over_unchanged(world):
    async def body():
        await world.lend_kite()
        plain, more = world.plain(), replace(FLY, claims=("sky:read", "sky:sell", "sky:write"))
        world.says(fly=more)
        about = {"owner": "ana", "session": "s", "project_ref": one_account.outside.LIBRARY, "connector_id": KITE}
        name = (await world.people.open(**about, tools=plain))["question"]
        world.says(fly=more, said={**SAID, "fly": "9" * 64})   # another access than when the page was made: nobody saw it
        await refuses("project_server_tool_changed", world.people.question(owner="ana", session="s", name=name))
        world.says(fly=more)
        asked = await world.people.question(owner="ana", session="s", name=name)
        assert set(asked["server"]["changed"]) == {"fly"}
        assert world.cards.made[-1][1]["account_scope"] == {"kites": {"acc-1": ["sky:read", "sky:write"]}}
        await world.people.answer(owner="ana", session="s", name=name, allow=True, ends=())
        assert set((await world.listed())[1]) == {"look", "fly"}
        assert world.cards.made[-1][1]["account_scope"] == {"kites": {"acc-1": ["sky:read", "sky:sell", "sky:write"]}}
    go(body())


def test_the_list_and_the_question_call_the_same_tools_changed(world):
    """The page asks only for what the list calls changed: else its first Allow would save nothing."""
    async def body():
        async def listed():
            [row] = (await world.people.mine(owner="ana", project_ref=one_account.outside.LIBRARY))["loans"]
            return row["changed"]
        await world.lend_kite()
        world.says(fly=replace(FLY, claims=("sky:read", "sky:sell", "sky:write")))
        assert await listed() == []   # nothing is known of this yes's access: the question first lets it go over
        world.says()
        await world.lend_said()
        assert await listed() == []
        world.says(fly=replace(FLY, grants=(*FLY.grants, "kites:sell")), said={**SAID, "fly": "9" * 64})   # its rights alone are others
        assert await listed() == ["fly"]
        about = {"owner": "ana", "session": "s", "project_ref": one_account.outside.LIBRARY, "connector_id": KITE}
        name = (await world.people.open(**about, tools=world.plain()))["question"]
        assert set((await world.people.question(owner="ana", session="s", name=name))["server"]["changed"]) == {"fly"}
        await world.people.answer(owner="ana", session="s", name=name, allow=True, ends=())
        assert await listed() == [] and set((await world.listed())[1]) == {"look", "fly"}
    go(body())


def test_a_card_that_is_gone_or_for_something_else_says_nothing(world):
    async def body():
        await world.lend_kite()
        world.says()
        whole = world.cards.agent_card_rights

        async def other(**who):
            return {**await whole(**who), **changed}
        for changed in ({"account_scope": {}}, {"account_scope": {"kites": {"acc-2": ["sky:read", "sky:write"]}}},
                        {"account_scope": {"kites": {"acc-1": ["sky:read", "sky:write"], "acc-2": ["sky:read"]}}},
                        {"resource_grants": {}}, {"resource_grants": {"other": ["kites:read", "kites:write"]}},
                        {"resource_operations": {SERVER: []}}):
            world.cards.agent_card_rights = other
            assert (await world.listed())[1] == {} and await world.stopped("look"), changed
        world.cards.agent_card_rights, world.no_card = whole, True
        assert (await world.listed())[1] == {} and world.wrote == 0 and not world.sent
    go(body())


def test_while_the_card_cant_be_read_nobody_is_told_to_say_yes_again(world):
    async def body():
        loan = dict(await world.lend_kite())
        world.says()
        world.broken = ConnectionError("db.example")
        with pytest.raises(Refused) as refusal:
            await world.door().call(access_id="a", client_id="c", loan_id=loan["loan_id"], tool="look", digest=world.plain()["look"], arguments={})
        assert refusal.value.reason == "project_server_unavailable" and refusal.value.retryable and "db.example" not in repr(refusal.value)
        assert world.of(loan) == loan and not world.sent
        world.broken = None
        assert not (await world.try_it("look")).is_error
    go(body())


def test_what_an_admin_set_lower_stays_lower(world):
    async def body():
        loan = await world.lend_kite()
        await world.records.set_tools(loan_id=loan["loan_id"], tools={"look": loan["tools"]["look"]}, changed_by="ben")
        world.says()
        assert set((await world.listed())[1]) == {"look"}
        assert set(world.of(loan)["tools"]) == {"look"} and world.of(loan)["access_allowed"] == SAID   # all that was allowed
    go(body())


def test_the_tools_of_the_settings_stay_as_they_were(world):
    async def body():
        loan = dict(await world.lend_kite())
        world.entry = replace(world.entry, needs={"look": LOOK, "fly": replace(FLY, claims=("sky:write",))})
        assert set((await world.listed())[1]) == {"look", "fly"} and not (await world.try_it("fly")).is_error
        assert world.of(loan) == loan and world.wrote == 0
    go(body())


@pytest.mark.parametrize("needs", [replace(LOOK, claims=("sky:read", "sky:sell")), replace(LOOK, grants=("kites:all",))])
def test_a_card_that_is_renewed_never_gets_what_the_server_asks_for_since(world, needs):
    async def body():
        world.says()
        loan = await world.lend_said()
        first = world.cards.made[-1][1]
        world.says(needs, said={**SAID, "look": "4" * 64})
        await world.platform().cards.make(loan, world.entry)
        made = world.cards.made[-1][1]
        assert made["resource_operations"] == {SERVER: ["fly"]} and made["resource_grants"] == {SERVER: ["kites:write"]}
        assert set(made["account_scope"]["kites"]["acc-1"]) <= set(first["account_scope"]["kites"]["acc-1"])
        world.says(needs, replace(FLY, grants=("kites:all",)), said={"look": "4" * 64, "fly": "5" * 64})
        count = len(world.cards.made)
        await refuses("project_server_rights_unclear", world.platform().cards.make(loan, world.entry))
        assert len(world.cards.made) == count
    go(body())


def test_a_server_that_is_silent_takes_no_yes_and_calls_nothing_changed(world):
    async def body():
        world.says()
        people = world.people

        async def silent(*, owner_subject, connector_id):
            return platform.PlatformConnector(owner_subject=owner_subject, entry=replace(world.entry, tools=()), asked=False)
        people._platform.get = silent
        with pytest.raises(Refused) as refusal:
            await people.open(owner="ana", session="s", project_ref=one_account.outside.LIBRARY, connector_id=KITE, tools=world.plain())
        assert isinstance(refusal.value, platform.ServerSilent) and refusal.value.retryable
    go(body())


@pytest.mark.parametrize("needs, goes", [
    (replace(LOOK, claims=("mail:read",)), True), (replace(LOOK, claims=("mail:read", "mail:send")), False),
    (replace(LOOK, claims=("mail:send",)), False), (replace(LOOK, claims=("mail:read",), not_given=("text",)), False)])
def test_what_was_allowed_before_the_services_goes_over_only_for_the_same_right(tmp_path, needs, goes):
    world = before_services.Before(tmp_path)

    async def list_tools(_url, _access):
        return world.entry.tools
    world.list_tools = list_tools

    async def body():
        world.entry = replace(entry(), needs={"look": needs, "fly": FLY}, said=SAID)
        loan = world.old.add()
        world.on("personal")
        after = await world.yeses().settled(loan)
        assert (after["ended_at"] is not None) is goes
        assert [row["access_allowed"] for row in world.new()] == ([{"look": SAID["look"]}] if goes else [])
        assert len(world.cards.made) == (1 if goes else 0)
    go(body())


@pytest.mark.skipif(not os.environ.get("CONNECTION_HUB_TEST_POSTGRES_DSN"), reason="CONNECTION_HUB_TEST_POSTGRES_DSN is not set")
def test_the_store_changes_the_binding_and_nothing_else():
    async def body():
        import asyncpg

        pool = await asyncpg.create_pool(os.environ["CONNECTION_HUB_TEST_POSTGRES_DSN"], min_size=1, max_size=2)
        store = loans.PostgresProjectServerLoans(pool=pool, tenant="t" + uuid.uuid4().hex[:8], project="p", application="board")
        try:
            await store.ensure_schema()
            about = {"project_ref": "library", "lender_subject": "ana", "connector_id": KITE, "incarnation": "one",
                     "lender_term": "term", "endpoint": SERVICE, "marks": loans.ServerMarks(secret="s", project_ref="library")}
            loan = await store.allow(**about, tools={"look": "a" * 64, "fly": "b" * 64})
            lower = await store.set_tools(project_ref="library", loan_id=loan["loan_id"], tools={"look": "a" * 64}, changed_by="ben",
                                          expected_revision=loan["revision"])
            assert loan["access_allowed"] == {}   # as every record from before
            over = await store.goes_over(loan, {"look": "c" * 64, "fly": "d" * 64})   # read before ben lowered it
            assert over == {**lower, "access_allowed": {"look": "c" * 64, "fly": "d" * 64}}
            assert await store.goes_over(loan, {"look": "e" * 64}) == over   # it is bound already
            assert await store.goes_over({**loan, "incarnation": "two"}, {"look": "e" * 64}) is None
            again = await store.allow(**about, tools={"look": "a" * 64}, access={"look": "f" * 64}, expected_revision=over["revision"])
            assert again["access_allowed"] == {"look": "f" * 64}   # the new yes alone counts
            assert (await store.allow(**about, tools={"look": "b" * 64}, expected_revision=again["revision"]))["access_allowed"] == {}
            assert (await store.goes_over(again, {"look": "e" * 64}))["access_allowed"] == {}   # another yes than the one read
            with pytest.raises(Exception, match="project_server_tools_invalid"):
                await store.allow(**about, tools={"look": "a" * 64}, access={"fly": "f" * 64}, expected_revision=again["revision"] + 1)
            await store.end(project_ref="library", loan_id=loan["loan_id"], ended_by="ana", reason=before_services.store.END_LENDER)
            assert await store.goes_over(over, {"look": "e" * 64}) is None
        finally:
            async with pool.acquire() as connection:
                await connection.execute(f"DROP SCHEMA IF EXISTS {store._schema} CASCADE")
            await pool.close()
    go(body())


@pytest.mark.parametrize("more, goes", [({}, True), ({"grants": ("kites:all", "kites:read")}, False), ({"not_given": ("text",)}, False),
                                        ({"our_reader": ""}, False)])
def test_a_mailbox_this_app_reads_itself_goes_over_by_the_rights_at_the_server(world, more, goes):
    async def body():
        ours = replace(LOOK, our_reader="read")
        world.entry = replace(world.entry, needs={"look": ours})
        loan = dict(await world.lend_kite(("look",)))
        assert world.cards.made[0][1]["account_scope"] == {}
        world.entry = replace(world.entry, needs={"look": replace(ours, **more)}, said=SAID)
        assert set((await world.listed())[1]) == ({"look"} if goes else set())
        assert world.of(loan) == {**loan, "access_allowed": {"look": SAID["look"]} if goes else {}}
    go(body())


@pytest.mark.parametrize("word", ["publishes", "others_text"])
def test_what_only_makes_a_host_stricter_may_be_said_later_but_not_taken_back(word):
    from connection_hub.delegated_credentials.catalog.descriptors import server_tool_digest

    from services.said_yeses import agreed

    def access(**marks):
        return server_tool_digest(name="post", service_id="wall", grants=["wall:post"], read_only=False, stricter_way=False, accounts=[], marks=marks)

    def counts(given, now):
        return agreed({"access_allowed": {"post": given}}, SimpleNamespace(said={"post": now}), "post")
    assert counts(access(), access(**{word: True})) and counts(access(**{word: True}), access(**{word: True}))
    assert not counts(access(**{word: True}), access()), "without the word the lock would be gone"
    assert not counts("", access(**{word: True}))


@pytest.mark.parametrize("several", [False, True])
@pytest.mark.parametrize(("project_old", "owner_old", "removed", "approvers"), [
    (True, True, False, "the project admin and the account owner"),
    (True, False, False, "the project admin"),
    (False, True, False, "the account owner"),
    (True, True, True, ""),
])
def test_cached_upload_explains_who_needs_to_renew(world, monkeypatch, several, project_old, owner_old, removed, approvers):
    servers = hub_service("platform_servers")
    original_composition = world.composition
    old_access, new_access = SAID["fly"], "3" * 64
    project_tools = ["look", "fly"]
    project_access = {"look": SAID["look"], "fly": old_access}

    async def composition(*args, **kwargs):
        found = await original_composition(*args, **kwargs)
        control = found.control_card
        control.resource_operations = {SERVER: project_tools}
        control.resource_grants = {SERVER: [*LOOK.grants, *FLY.grants]}
        control.accepted_access = {SERVER: project_access}
        return found

    monkeypatch.setattr(world, "composition", composition)
    monkeypatch.setattr(world, "allows", servers.allowed)

    if several:
        async def kinds():
            return {"kites": {}}
        monkeypatch.setattr(world, "several_kinds", kinds)

    async def body():
        world.says()
        loan = await world.lend_said()
        _, tools = await world.listed()
        cached = tools["fly"]

        world.says(fly=replace(FLY, not_given=("files",), shown_files=("files",), uploads=True),
                   said={**SAID, "fly": new_access})
        if not project_old:
            project_access["fly"] = new_access
        if not owner_old:
            world.of(loan)["access_allowed"] = {**SAID, "fly": new_access}
            world.of(loan)["revision"] += 1
        if removed:
            project_tools.remove("fly")

        arguments = {"text": "example"}
        if several:
            arguments[platform.ACCOUNT] = hub_service("project_account_loan").call_name(loan["loan_id"])
        try:
            reply = await world.call(cached, **arguments)
        except DelegatedGatewayError as refusal:
            body = refusal.to_dict()
            message = body.get("recovery", {}).get("message")
        else:
            assert reply.is_error
            body = reply.structured_content
            message = body.get("message")

        if removed:
            assert body["reason"] == "tool_not_in_current_card"
            assert message is None
        else:
            assert body["reason"] == "project_server_tool_changed"
            assert message == (f"This upload tool has changed. Ask {approvers} to renew approval. "
                               "Read the tool list again before retrying.")
        assert world.sent == []

    go(body())
