"""Several accounts of a kind that may have them in a project (Mail): each with its own record, ticks and Card, and none in
another's way. Of every other kind a second account ends the first."""

from __future__ import annotations

import asyncio
from dataclasses import replace

import pytest

import test_platform_loans as one_account
from connection_hub.delegated_credentials.cards.identity import stable_resident_access_id
from test_files_by_upload import Slots, place_answer
from test_platform_loans import World, entry, go, platform, refuses

LIBRARY = one_account.outside.LIBRARY
SECOND = "platform:kites:fly:acc-2"
Moved = one_account.outside.accounts_loan.ProjectAccountLoanError


class Gone(Exception):
    status_code = 401


class Two(World):
    def __init__(self, folder):
        super().__init__(folder)
        self.entry = entry(several=True)
        self.entries = {self.entry.connector_id: self.entry,
                        SECOND: entry(several=True, connector_id=SECOND, label="Ana's other kites", account_id="acc-2", incarnation="two")}

    async def several_kinds(self):
        return {"kites": {}}

    async def one(self, owner, connector_id, tools):
        found = self.entries.get(connector_id) if owner == "ana" else None
        return found if found is None or tools is None else replace(found, tools=tuple(await tools(found.url)))

    async def lend_of(self, connector_id, names=("look", "fly"), **how):
        self.entry = self.entries[connector_id]
        return await self.lend_kite(names, **how)

    async def fly(self, loan):
        digest = next(one.descriptor_digest for one in self.entry.tools if one.name == "fly")
        return await self.door().call(access_id="a", client_id="c", loan_id=loan["loan_id"], tool="fly", digest=digest,
                                      arguments={"text": "up"})

    def held(self):
        return set(self.cards.cards)


@pytest.fixture
def world(tmp_path):
    made = Two(tmp_path)

    async def ends_one(user, *, access_id):
        made.cards.ended.append((user, access_id))
        for client in [one for one in made.cards.cards if stable_resident_access_id(user["user_id"], one) == access_id]:
            del made.cards.cards[client]
        return {"ok": True}
    made.cards.revoke_access = ends_one
    made.person, made.modes[one_account.SERVICE] = "ana", "own"
    return made


def test_two_accounts_have_each_their_record_their_ticks_and_their_card(world):
    async def body():
        first = await world.lend_of(one_account.KITE, own_agents=True)
        second = await world.lend_of(SECOND, ("fly",), own_agents=True)
        assert not first["ended_at"] and not second["ended_at"]
        assert world.held() == {platform.client_of(one["loan_id"]) for one in (first, second)}
        scopes = [asked["account_scope"]["kites"] for _, asked in world.cards.made]
        assert [list(one) for one in scopes] == [["acc-1"], ["acc-2"]], "no card holds more than one account"
        assert [asked["operations"] for _, asked in world.cards.made] == [["fly", "look"], ["fly"]]
        for loan, account in ((second, "acc-2"), (first, "acc-1")):
            await world.fly(loan)
            assert world.sent[-1][3] == {"text": "up", "account_id": account}
        await world.people.end(owner="ana", project_ref=LIBRARY, loan_id=first["loan_id"])
        assert first["ended_at"] and not second["ended_at"] and world.held() == {platform.client_of(second["loan_id"])}
        await refuses("project_account_loan_ended", world.fly(first))
        await world.fly(second)
        assert world.sent[-1][3]["account_id"] == "acc-2"
    go(body())


def test_the_page_names_no_account_that_ends_where_none_does(world):
    async def body():
        await world.lend_of(one_account.KITE, own_agents=True)
        other = world.entries[SECOND]
        await world.people.open(owner="ana", session="s", project_ref=LIBRARY, connector_id=SECOND, own_agents=True,
                                tools={one.name: one.descriptor_digest for one in other.tools})
        asked = await world.people.question(owner="ana", session="s", name="q")
        assert (asked["ends"], asked["replaces"]) == ([], "")
    go(body())


@pytest.mark.parametrize("own_agents", [False, True])
@pytest.mark.parametrize("several", [False, True])
def test_only_a_kind_that_says_so_has_several_accounts_in_a_project(world, several, own_agents):
    async def body():
        if not own_agents:
            world.modes.clear()
        world.entries = {name: replace(one, several=several) for name, one in world.entries.items()}
        first = await world.lend_of(one_account.KITE, own_agents=own_agents)
        second = await world.lend_of(SECOND, own_agents=own_agents)
        assert not second["ended_at"] and bool(first["ended_at"]) is not several
        assert len(world.held()) == (2 if several else 1), "the Card of one that ends goes with it"
    go(body())


def test_what_is_written_about_an_account_comes_with_the_yes_and_changes_without_one(world):
    async def body():
        world.entry = world.entries[SECOND]
        await world.people.open(owner="ana", session="s", project_ref=LIBRARY, connector_id=SECOND, own_agents=True,
                                purpose=" Club kites ", tools={one.name: one.descriptor_digest for one in world.entry.tools})
        [loan_id] = (await world.yes())["loans"]
        shown = lambda: world.people.mine(owner="ana", project_ref=LIBRARY)
        assert [one["purpose"] for one in (await shown())["loans"]] == ["Club kites"]
        [seen] = await world.door().open_servers(access_id="a", client_id="c", project_ref=LIBRARY)
        assert seen["purpose"] == "Club kites"
        cards = len(world.cards.made)
        said = await world.people.describe(owner="ana", project_ref=LIBRARY, loan_id=loan_id, purpose="Kites for the fair")
        assert said["loan"]["purpose"] == "Kites for the fair" and len(world.cards.made) == cards
        for wrong in ("two\nlines", "x" * 201, None, 7):
            await refuses("project_service_purpose_invalid", world.people.describe(
                owner="ana", project_ref=LIBRARY, loan_id=loan_id, purpose=wrong), Moved)
        await refuses("project_account_loan_not_found", world.people.describe(
            owner="ben", project_ref=LIBRARY, loan_id=loan_id, purpose="Mine now"))
    go(body())


@pytest.mark.parametrize("says", [None, "For the whole club"])
def test_what_was_written_for_ones_own_agents_doesnt_go_to_the_project_by_itself(world, says):
    async def body():
        world.entry = world.entries[SECOND]
        ask = lambda own, purpose: world.people.open(
            owner="ana", session="s", project_ref=LIBRARY, connector_id=SECOND, own_agents=own, purpose=purpose,
            tools={one.name: one.descriptor_digest for one in world.entry.tools})
        shown = lambda: world.people.question(owner="ana", session="s", name="q")
        await ask(True, "My lessons with Bo")
        assert (await shown())["purpose"] == "My lessons with Bo"
        await world.yes()
        await ask(True, None)
        assert (await shown())["purpose"] == "My lessons with Bo", "for the same agents it stays, and the page says it"
        world.modes.clear()
        await ask(False, says)
        assert (await shown())["purpose"] == (says or "")
    go(body())


def test_a_server_is_asked_once_for_all_accounts_of_a_list(world):
    async def body():
        for name in (one_account.KITE, SECOND):
            await world.lend_of(name, own_agents=True)
        asked, before = [], world.list_tools

        async def list_tools(url, access):
            asked.append(url)
            await asyncio.sleep(0)
            return await before(url, access)
        world.list_tools = list_tools
        door = world.door()
        lent = await door.open_servers(access_id="a", client_id="c", project_ref=LIBRARY)
        found = await asyncio.gather(*(door.tools_of(one, now=False) for one in lent))
        assert len(found) == 2 and len(asked) == 1
    go(body())


def test_a_call_whose_card_another_call_has_just_renewed_is_made_once_with_the_new_access(world):
    async def body():
        loan = await world.lend_of(one_account.KITE, own_agents=True)
        client, tried = platform.client_of(loan["loan_id"]), []

        async def send(url, access, name, arguments):
            tried.append(access)
            if len(tried) == 1:   # between our reading and our asking
                world.cards.cards[client] = {**world.cards.cards[client], "access_token": "the-new-one"}
            if access != "the-new-one":
                raise Gone("no longer valid")
            return {"ok": True, "ret": {"height": 7}}
        world.send = send
        assert (await world.fly(loan))["ret"] == {"height": 7}
        assert len(tried) == 2 and tried[1] == "the-new-one"
    go(body())


@pytest.mark.parametrize("status, tries", [(401, 1), (403, 1), (500, 1)])
def test_a_refusal_that_is_meant_is_not_tried_again(world, status, tries):
    async def body():
        loan = await world.lend_of(one_account.KITE, own_agents=True)
        world.reply = type("No", (Exception,), {"status_code": status})("no")
        with pytest.raises(Exception, match="no"):
            await world.fly(loan)
        assert len(world.sent) == tries
    go(body())


def test_an_agent_finds_each_tool_once_and_reaches_exactly_the_account_it_names(world):
    async def body():
        first = await world.lend_of(one_account.KITE, own_agents=True)
        second = await world.lend_of(SECOND, ("fly",), own_agents=True)
        names = [one_account.call_name(one["loan_id"]) for one in (first, second)]
        listed = (await world.listed())[1]
        assert sorted(listed) == ["fly", "look"]
        choices = {name: found.input_schema["properties"]["account_id"]["enum"] for name, found in listed.items()}
        assert choices == {"fly": names, "look": names[:1]}
        for name, account in zip(names, ("acc-1", "acc-2"), strict=True):
            world.reply = {"ok": True, "ret": {"account_id": account}}
            done = await world.call(listed["fly"], text="up", account_id=name)
            assert not done.is_error and done.structured_content["ret"]["account_id"] == name
            assert world.sent[-1][3] == {"text": "up", "account_id": account}
        sent = len(world.sent)
        for asked in ({"account_id": None}, {"account_id": "acc-2"}, {"account_id": "somebody's"}):   # none, the real one, none of ours
            said = await world.call(listed["fly"], text="up", **asked)
            assert said.is_error and [one["account_id"] for one in said.structured_content["accounts"]] == names
        said = await world.call(listed["look"], text="up", account_id=names[1])
        assert said.is_error and len(world.sent) == sent, "ticked for the first account only"
        assert "acc-" not in repr((listed, said))
        await world.people.end(owner="ana", project_ref=LIBRARY, loan_id=first["loan_id"])
        listed = (await world.listed())[1]
        assert list(listed) == ["fly"] and listed["fly"].input_schema["properties"]["account_id"]["enum"] == names[1:]
    go(body())


def test_the_place_for_a_file_belongs_to_the_account_the_message_goes_from(world, monkeypatch):
    """Of two mailboxes, the one that may not send has no place, and each place is asked for with its own account."""
    slots, original_door = Slots(), world.door

    def door_with_slots():
        door = original_door()
        door._upload_slots = slots
        return door

    monkeypatch.setattr(world, "door", door_with_slots)

    async def ask_for_place(tool, loan, **arguments):
        ref = f"staged:{len(slots.rows) + 1:032x}:plan.png"
        world.reply = place_answer(ref)
        result = await world.call(tool, text="plan.png", **arguments)
        assert not result.is_error, result
        assert result.structured_content["ret"]["extra"]["staged_ref"] == ref
        card = world.card()
        assert slots.rows[ref] == slots.scope(loan, card.access_id, card.client_id)

    async def body():
        look = next(one for one in world.entry.tools if one.name == "look")
        place = replace(look, name="place", descriptor_digest="a" * 64)
        for name, one in world.entries.items():
            world.entries[name] = replace(one, tools=(*one.tools, place), needs={
                "look": one.needs["look"], "place": platform.ToolNeeds(("kites:write",), ("sky:write",), place=True),
                "fly": replace(one.needs["fly"], sends=True, recipients=("text",), not_given=("files",), shown_files=("files",))})
        first = await world.lend_of(one_account.KITE, own_agents=True)
        await world.lend_of(SECOND, ("look",), own_agents=True)
        listed = (await world.listed())[1]
        assert listed["place"].input_schema["properties"]["account_id"]["enum"] == [platform_name(first)]
        await ask_for_place(listed["place"], first)
        assert world.sent[-1][2:] == ("place", {"text": "plan.png", "account_id": "acc-1"})
        second = await world.lend_of(SECOND, own_agents=True)
        listed = (await world.listed())[1]["place"]
        assert set(listed.input_schema["properties"]["account_id"]["enum"]) == {platform_name(first), platform_name(second)}
        for loan, account in ((second, "acc-2"), (first, "acc-1")):
            await ask_for_place(listed, loan, account_id=platform_name(loan))
            assert world.sent[-1][3]["account_id"] == account
        said = await world.call(listed, text="plan.png", account_id=None)
        assert said.is_error and said.structured_content["reason"] == "project_server_account_needed"
        assert len(slots.rows) == 3
    go(body())


def platform_name(loan):
    return one_account.call_name(loan["loan_id"])
