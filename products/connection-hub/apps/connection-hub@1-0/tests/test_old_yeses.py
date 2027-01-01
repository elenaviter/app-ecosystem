"""What people allowed before a project had services goes over to them, and nobody's account is lost on the way."""

from __future__ import annotations

import asyncio
import os
import uuid
from dataclasses import replace

import pytest

import test_platform_loans as one_account
from connection_hub.delegated_to_kdcube.models import ConnectedAccount
from hub_services import hub_service
from test_platform_loans import KITE, SERVICE, World, entry, go, platform, tool
from test_platform_servers import listed, settings, tool as marked

old = hub_service("old_yeses")
store = hub_service("project_account_loan")
door_of = hub_service("project_account_use")
Refused = door_of.ProjectAccountRefused
LIBRARY, MAIL, DOCS = one_account.outside.LIBRARY, "mail:read", "docs:read"


class Old:
    def __init__(self):
        self.rows = {}

    def add(self, loan_id="1" * 32, person="ana", rights=(MAIL,), **more):
        self.rows[loan_id] = {"loan_id": loan_id, "project_ref": LIBRARY, "lender_subject": person, "provider_id": "kites",
                              "account_id": "acc-1", "incarnation": "one", "lender_term": "term-1", "rights": rights,
                              "rights_allowed": rights, "ended_at": None, "end_reason": None, "revision": 1, "changed_by": person,
                              **more}
        return self.rows[loan_id]

    async def open_in_project(self, project_ref):
        return [row for row in self.rows.values() if row["project_ref"] == project_ref and not row["ended_at"]]

    async def read(self, *, project_ref, loan_id):
        return self.rows.get(loan_id)

    def changed(self, loan_id="1" * 32, by="ana", **now):
        self.rows[loan_id] = {**self.rows[loan_id], **now, "changed_by": by, "revision": self.rows[loan_id]["revision"] + 1}

    async def taken_over(self, *, project_ref, loan_id, right, changed_by, expected_revision=None):
        row = self.rows[loan_id]
        if expected_revision not in (None, row["revision"]):
            raise store.ProjectAccountLoanError("project_account_revision_conflict")
        left = tuple(one for one in row["rights_allowed"] if one != right)
        self.rows[loan_id] = {**row, "rights": tuple(one for one in row["rights"] if one != right), "rights_allowed": left,
                              "revision": row["revision"] + 1, "changed_by": changed_by,
                              **({} if left else {"ended_at": "now", "end_reason": store.END_OVER})}
        return self.rows[loan_id]


class Before(World):
    def __init__(self, folder):
        super().__init__(folder)
        self.way, self.old, self.no_entry, self.asked_ways = "", Old(), None, 0
        self.old_role = {"admin": True, "term": "term-1"}
        self.connected = ConnectedAccount(account_id="acc-1", provider_id="kites", credential_id="c", claims=("sky:read",), incarnation="one")

    async def ask(self, project_ref, subject, *, caller="", service="", own_agents=False, **_):
        if not service:
            return {**self.old_role, "way": ""}
        self.asked_ways += 1
        if isinstance(self.way, Exception):
            raise self.way
        assert (service, own_agents, caller) == (SERVICE, True, subject)
        return {"admin": True, "term": "term-1", "way": self.way}

    async def old_standing(self, asked):
        assert all((one["service"], one["own_agents"]) == ("", False) for one in asked)
        return ["term-1" if one["subject"] != "gone" else "" for one in asked]

    async def its_entry(self, owner, connector_id):
        if self.no_entry:
            raise self.no_entry
        assert (owner, connector_id) == ("ana", KITE)
        return platform.PlatformConnector(owner_subject=owner, entry=self.entry)

    async def its_account(self, _owner, _account_id):
        return self.connected

    def yeses(self):
        async def successors():
            return [old.Successor(MAIL, SERVICE, {"kites": frozenset({"look"})}, lambda provider, account: f"platform:kites:fly:{account}")]
        return old.OldYeses(old=self.old, new=self.records, cards=self.platform().cards, successors=successors, lender=self.ask,
                            standing=self.old_standing, entry=self.its_entry, account=self.its_account, secret=self.secret,
                            changed=self.changed, personal=frozenset({MAIL}))

    def door(self):
        found = super().door()
        found._old = self.yeses()
        return found

    @property
    def people(self):
        found = super().people
        found._old = self.yeses()
        return found

    def new(self):
        return [row for row in self.records.rows.values() if not row["ended_at"]]

    def on(self, way):
        self.way, self.modes[SERVICE] = way, {"personal": "own", "shared": "project"}.get(way, "off")


@pytest.fixture
def world(tmp_path):
    return Before(tmp_path)


def test_until_somebody_chooses_the_old_way_goes_on(world):
    async def body():
        loan = world.old.add()
        assert await world.yeses().settled(loan) == loan and not world.new() and not world.cards.made
        assert (await world.listed())[1] == {}
        assert world.old.rows[loan["loan_id"]] == loan and world.heard == []
    go(body())


def test_on_personal_an_agents_next_list_has_it_and_only_reading(world):
    async def body():
        world.old.add()
        world.on("personal")
        assert (await world.listed())[1] == {} and not world.new(), "owner-1's agent moves nothing of ana's"
        world.person = "ana"
        assert set((await world.listed())[1]) == {"look"}
        [new] = world.new()
        assert new["own_agents"] is True and set(new["tools"]) == {"look"} and new["lender_term"] == "term-1"
        assert world.old.rows["1" * 32]["end_reason"] == store.END_OVER and world.heard == [(LIBRARY, "ana", True)]
        heard = await world.try_it("look")
        assert not heard.is_error
        asked = world.asked_ways
        await world.listed()
        assert world.asked_ways == asked and len(world.new()) == 1 and len(world.heard) == 1, "once is enough"
    go(body())


def test_the_person_sees_it_in_their_row_without_any_agent(world):
    async def body():
        world.old.add()
        world.on("personal")
        found = await world.people.mine(owner="ana", project_ref=LIBRARY)
        assert [set(one["tools"]) for one in found["loans"]] == [{"look"}]
    go(body())


def test_somebody_elses_look_moves_nothing_of_theirs(world):
    async def body():
        world.old.add()
        world.on("personal")
        await world.people.mine(owner="ben", project_ref=LIBRARY)
        assert not world.new() and world.old.rows["1" * 32]["ended_at"] is None
    go(body())


@pytest.mark.parametrize("way", ["shared", "off"])
def test_on_shared_or_off_it_ends_and_nothing_goes_over(world, way):
    async def body():
        loan = world.old.add(rights=(DOCS, MAIL))
        world.on(way)
        now = await world.yeses().settled(loan)
        assert now["rights"] == (DOCS,) and now["ended_at"] is None and not world.new() and not world.cards.made
    go(body())


def test_mail_goes_over_and_its_documents_stay(world):
    async def body():
        loan = world.old.add(rights=(DOCS, MAIL))
        world.on("personal")
        now = await world.yeses().settled(loan)
        assert now["rights"] == now["rights_allowed"] == (DOCS,) and now["ended_at"] is None and len(world.new()) == 1
    go(body())


@pytest.mark.parametrize("wrong", ["entry", "sign_in", "tool", "account", "person", "role", "card", "narrow"])
def test_whatever_goes_wrong_leaves_the_old_way_as_it_was(world, wrong):
    async def body():
        loan = world.old.add()
        world.on("personal")
        if wrong == "entry":
            world.no_entry = RuntimeError("ana@kites.example")
        elif wrong == "narrow":
            world.no_entry = Refused("lender_must_allow_at_the_provider")
        elif wrong == "sign_in":
            world.entry = entry(connected=False)
        elif wrong == "tool":
            world.entry = entry(tools=(tool("fly"),))
        elif wrong == "account":
            world.connected = None
        elif wrong == "person":   # signed in anew where the address is the id
            world.connected = replace(world.connected, incarnation="two", external_subject="a@b.example", email="a@b.example")
        elif wrong == "role":
            world.old_role = {"admin": True, "term": "term-2"}
        elif wrong == "card":
            world.cards.answer = {"ok": False, "error": "busy"}
        assert await world.yeses().settled(loan) == loan and world.old.rows[loan["loan_id"]] == loan
        assert not world.new()
        if wrong == "card":   # the next look tries again
            world.cards.answer = None
            assert (await world.yeses().settled(loan))["end_reason"] == store.END_OVER and len(world.new()) == 1
    go(body())


@pytest.mark.parametrize("where", ["entry", "card"])
@pytest.mark.parametrize("no", ["ended", "lowered", "mail taken out"])
def test_a_no_said_while_it_goes_over_counts(world, where, no):
    """The person takes the old yes back while the server is asked, or while the Card is made."""
    async def body():
        loan = world.old.add(rights=(DOCS, MAIL))
        world.on("personal")

        def says_no():
            world.old.changed(**{"ended": {"ended_at": "now", "end_reason": store.END_LENDER}, "lowered": {"rights": (DOCS,)},
                                 "mail taken out": {"rights": (DOCS,), "rights_allowed": (DOCS,)}}[no])
        its_entry, create = world.its_entry, world.cards.create_access

        async def entry_then_no(*asked):
            says_no()
            return await its_entry(*asked)

        async def card_then_no(*asked, **more):
            says_no()
            return await create(*asked, **more)
        if where == "entry":
            world.its_entry = entry_then_no
        else:
            world.cards.create_access = card_then_no
        await world.yeses().settled(loan)
        assert not world.new() and world.cards.ended and not world.cards.cards
        assert world.old.rows[loan["loan_id"]]["end_reason"] == (store.END_LENDER if no == "ended" else None)
    go(body())


def test_a_no_never_ends_the_record_the_person_had_already(world):
    async def body():
        world.on("personal")
        mine = await world.lend_kite(("look",), own_agents=True)
        loan = world.old.add()
        world.old.changed(ended_at="now", end_reason=store.END_LENDER)
        await world.yeses().settled(loan)
        assert [one["loan_id"] for one in world.new()] == [mine["loan_id"]]
    go(body())


def test_two_agents_at_the_same_moment_make_one_record_and_lose_nothing(world):
    async def body():
        loan = world.old.add()
        world.on("personal")
        create = world.cards.create_access

        async def the_other_was_faster(*asked, **more):
            made = await create(*asked, **more)
            world.cards.create_access = create
            await world.yeses().settled(loan)
            return made
        world.cards.create_access = the_other_was_faster
        assert (await world.yeses().settled(loan))["end_reason"] == store.END_OVER
        assert len(world.new()) == 1 and not world.cards.ended
    go(body())


def test_a_record_that_ends_while_a_second_agent_stands_on_it_takes_nothing_with_it(world):
    """The first agent gets no Card and ends its record; the second had found that record and got one."""
    async def body():
        world.on("personal")
        theirs = await world.lend_kite(("look",), own_agents=True)
        world.cards.cards.clear()
        loan = world.old.add()
        create = world.cards.create_access

        async def then_it_ends(*asked, **more):
            made = await create(*asked, **more)
            await world.records.end(loan_id=theirs["loan_id"], reason=store.END_LENDER)
            return made
        world.cards.create_access = then_it_ends
        assert await world.yeses().settled(loan) == loan and not world.new()
        world.cards.create_access = create
        assert (await world.yeses().settled(loan))["end_reason"] == store.END_OVER and len(world.new()) == 1
    go(body())


def test_a_list_that_waits_no_longer_leaves_nothing_halfway(world, monkeypatch):
    async def body():
        world.old.add()
        world.on("personal")
        monkeypatch.setattr(old, "MOVE_SECONDS", 0.02)
        create = world.cards.create_access

        async def slow(*asked, **more):
            await asyncio.sleep(0.05)
            return await create(*asked, **more)
        world.cards.create_access = slow
        await world.yeses().of_person(project_ref=LIBRARY, person="ana")
        assert world.old.rows["1" * 32]["ended_at"] is None
        await asyncio.sleep(0.1)
        assert world.old.rows["1" * 32]["end_reason"] == store.END_OVER and len(world.new()) == 1
    go(body())


def test_who_may_not_lend_it_keeps_the_old_way_and_no_new_record(world):
    async def body():
        loan = world.old.add()
        world.on("personal")
        world.cards.answer = {"ok": False, "error": sorted(platform._NO_RIGHT)[0]}
        assert await world.yeses().settled(loan) == loan and not world.new()
    go(body())


def test_a_record_the_person_has_already_is_left_as_they_set_it(world):
    async def body():
        world.on("personal")
        mine = await world.lend_kite(("look", "fly"), own_agents=True)
        loan = world.old.add()
        assert (await world.yeses().settled(loan))["end_reason"] == store.END_OVER
        [new] = world.new()
        assert new["loan_id"] == mine["loan_id"] and set(new["tools"]) == {"look", "fly"}
    go(body())


def test_while_the_application_is_silent_a_call_is_refused_and_a_list_goes_on(world):
    async def body():
        loan = world.old.add()
        world.way = RuntimeError("away")
        with pytest.raises(RuntimeError):
            await world.yeses().settled(loan)
        await world.listed()
        assert world.old.rows[loan["loan_id"]] == loan
    go(body())


def test_the_window_hears_a_number_and_nobodys_name(world):
    async def body():
        world.old.add()
        world.old.add("2" * 32, account_id="acc-2")
        world.old.add("3" * 32, person="ben")
        world.old.add("4" * 32, person="gone")
        world.old.add("5" * 32, person="carl", rights=(DOCS,))
        found = await world.people.used_before(owner="ana", project_ref=LIBRARY)
        assert found == {"ok": True, "checked": True, "services": [{"service": SERVICE, "people": 2, "own": 2}]}
        with pytest.raises(Refused, match="owner_or_admin_required"):
            await world.people.used_before(owner="carl", project_ref=LIBRARY)
    go(body())


@pytest.mark.parametrize("people", [0, 1, 3])
def test_the_window_hears_how_many_have_an_account_of_their_own_there(world, people):
    """Once the service has a mode, nobody's is of the older way any more."""
    async def body():
        world.modes["https://notes.example/mcp"] = "own"
        who = ["ana", "ben", "carl"][:people]
        for person in ("ana", "ben", "carl"):
            if person in who:
                await world.lend(await world.add("https://notes.example/mcp", owner=person), names=("search",), owner=person, own_agents=True)
        shared = await world.lend(await world.add("https://plans.example/mcp", owner="ben"), names=("search",), owner="ben")
        assert not shared["own_agents"]
        found = await world.people.used_before(owner="ana", project_ref=LIBRARY)
        said = {one["service"]: (one["people"], one["own"]) for one in found["services"]}
        assert found["checked"] and said.get("https://notes.example/mcp", (0, 0)) == (0, people)
        assert "https://plans.example/mcp" not in said, "what is for everybody ends nobody's own"
        assert not {"ana", "ben", "carl"} & set(repr(found).replace("'", " ").split())
    go(body())


def test_who_has_one_of_each_way_counts_once_and_silence_is_no_number(world, monkeypatch):
    async def body():
        world.modes[SERVICE] = "own"
        await world.lend_kite(("look",), own_agents=True)
        world.old.add()
        world.old.add("2" * 32, person="ben")
        assert (await world.people.used_before(owner="ana", project_ref=LIBRARY))["services"] == [{"service": SERVICE, "people": 2, "own": 2}]
        people = world.people

        async def silent(_asked):
            raise ConnectionError("board.example")
        people._ask_standing = silent
        assert await people.used_before(owner="ana", project_ref=LIBRARY) == {"ok": True, "checked": False, "services": []}
    go(body())


@pytest.mark.asyncio
async def test_the_catalog_says_which_tools_take_a_right_over():
    entry_of = {"search": marked("post", ["mail:read"], {"shop": ["mail:look"], "sky": ["wind:mail"]}, takes_over=MAIL),
                "get": marked("post", ["mail:read"], {"shop": ["mail:look"]}, takes_over=MAIL),
                "send": marked("post", ["mail:send"], {"shop": ["mail:send"]}, recipients=["to"], sends=True, takes_over=MAIL),
                "plain": marked("post", ["mail:read"], {"shop": ["mail:look"]})}
    found, _ = listed([], settings(entry_of))
    [one] = await found.successors()
    assert one.right == MAIL and one.tools == {"shop": {"search", "get"}, "sky": {"search"}}
    assert await listed([], settings())[0].successors() == [] == await listed([], settings(entry_of), secret="")[0].successors()


@pytest.mark.asyncio
async def test_the_entrys_id_is_the_one_the_list_gives():
    from test_platform_servers import account, said
    shop = {"search": marked("post", ["mail:read"], {"shop": ["mail:look"]}, takes_over=MAIL)}
    found, _ = listed([account("one/two", claims=("mail:look",))], settings(shop), live=said("search"))
    [shown], [one] = await found.offered("ana"), await found.successors()
    assert one.entry_id("shop", "one/two") == shown["connector_id"] and one.service == shown["service"]


def test_the_old_door_uses_only_what_is_left_and_says_where_it_went():
    import test_project_account_use as before
    world = before.World()

    async def settled(loan):
        return {**loan, "rights": (), "rights_allowed": (), "ended_at": "now", "end_reason": store.END_OVER}

    async def body():
        door = world.door()
        assert len(await door.choices(access_id="a", client_id="c", right=before.READ)) == 1
        door._settled = settled
        assert await door.choices(access_id="a", client_id="c", right=before.READ) == []
        with pytest.raises(Refused, match="^project_account_went_over$"):
            await door.use(access_id="a", client_id="c", account_id=store.call_name(before.A), provider_id="google",
                           claim=before.READ, operation="read")
        assert world.rows[-1][2] == "project_account_went_over"
    go(body())


def test_the_store_takes_one_right_and_ends_with_the_last():
    dsn = os.environ.get("CONNECTION_HUB_TEST_POSTGRES_DSN")
    if not dsn:
        pytest.skip("CONNECTION_HUB_TEST_POSTGRES_DSN is not set")
    asyncpg = pytest.importorskip("asyncpg")

    async def body():
        pool = await asyncpg.create_pool(dsn, min_size=1, max_size=2)
        loans = store.PostgresProjectAccountLoans(pool=pool, tenant="t" + uuid.uuid4().hex[:10], project="p", application="board")
        try:
            await loans.ensure_schema()
            loan = await loans.allow(project_ref=LIBRARY, lender_subject="ana", provider_id="google", account_id="a",
                                     incarnation="one", lender_term="term-1", rights=[MAIL, DOCS])
            asked = {"project_ref": LIBRARY, "loan_id": loan["loan_id"], "changed_by": old.SYSTEM}
            now = await loans.taken_over(**asked, right=MAIL)
            assert (now["rights"], now["rights_allowed"], now["ended_at"], now["revision"]) == ((DOCS,), (DOCS,), None, 2)
            assert (await loans.taken_over(**asked, right=MAIL))["revision"] == 2
            with pytest.raises(store.ProjectAccountLoanError, match="revision_conflict"):
                await loans.taken_over(**asked, right=DOCS, expected_revision=1)
            with pytest.raises(store.ProjectAccountLoanError, match="lender_must_allow"):
                await loans.set_rights(project_ref=LIBRARY, loan_id=loan["loan_id"], rights=[MAIL], changed_by="ana", expected_revision=2)
            now = await loans.taken_over(**asked, right=DOCS)
            assert now["ended_at"] and (now["end_reason"], now["ended_by"]) == (store.END_OVER, old.SYSTEM)
            assert await loans.open_in_project(LIBRARY) == []
        finally:
            async with pool.acquire() as connection:
                await connection.execute(f"DROP SCHEMA IF EXISTS {loans._schema} CASCADE")
            await pool.close()
    go(body())
