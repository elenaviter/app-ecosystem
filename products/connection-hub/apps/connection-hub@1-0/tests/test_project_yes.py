# SPDX-License-Identifier: MIT
# Copyright (c) 2026 Elena Viter

"""A service says something new of a tool. The project's own yes is then from before, as the account owner's is, and is said again
by an owner or admin, for exactly what they were shown and without anybody's account being linked anew."""

from dataclasses import replace
from types import SimpleNamespace

import pytest
from connection_hub.delegated_credentials.cards.model import CardAuthority
from connection_hub.delegated_credentials.catalog.descriptors import server_tool_digest

from hub_services import hub_service
from test_files_in_a_mail import NEW, OLD, access, one_account, servers, world  # noqa: F401
from test_project_servers import go
from test_shared_account_sends_nothing import past_the_list

module = hub_service("project_yes")
REFUSED = hub_service("project_account_use").ProjectAccountRefused
KITES, MAIL, PROJECT, CARD = "hub.example/hidden/kites", "kites", "work:project:library", "control-1"
OTHER = server_tool_digest(name="look", service_id="kites", grants=["kites:look"], read_only=True, stricter_way=False, accounts=[])
CHANGED = server_tool_digest(name="look", service_id="kites", grants=["kites:look", "kites:all"], read_only=True, stricter_way=False,
                             accounts=[])


def need(*grants, files=(), sends=False):
    return SimpleNamespace(grants=grants, shown_files=files, sends=sends, publishes=False)


class Cards:
    """The project's way to its Control Card: keeps what a save accepts, as the Hub does while its server answers."""

    def __init__(self, given, *, can_edit=True, takes=True, ticked=("fly", "look")):
        self.given, self.can_edit, self.takes, self.saved, self.read = dict(given), can_edit, takes, [], None
        self.operations, self.grants = {MAIL: list(ticked), "board": ["read"]}, {MAIL: ["kites:fly", "kites:look"], "board": ["b"]}

    async def get(self, user, *, control_id, project_ref):
        assert (user, control_id, project_ref) == ({"user_id": "ana"}, CARD, PROJECT)
        if self.read:
            return self.read
        return {"ok": True, "authority": self, "access": {"can_edit": self.can_edit, "card_revision": 7,
                                                          "catalog_drift": {"current_version": "v1"}}}

    async def update(self, user, **asked):
        self.saved.append(asked)
        if self.takes:
            self.grants = asked["resource_grants"]
            self.given.update({name: NOW[name][1] for name in asked["accepted_operations"][MAIL]})
        return {"ok": True}


NOW = {"fly": (need("kites:fly", files=("already",), sends=True), NEW), "look": (need("kites:look"), OTHER)}


@pytest.fixture
def yes(monkeypatch):
    monkeypatch.setattr(module, "CardAuthority", SimpleNamespace(from_mapping=lambda one: SimpleNamespace(
        resource_operations=one.operations, resource_grants=one.grants, accepted_access={MAIL: one.given})))

    def made(cards, *, personal=None, service=KITES):
        async def kinds():
            return [(service, MAIL, {name: one[0] for name, one in NOW.items()}, {name: one[1] for name, one in NOW.items()})]

        async def way():
            return cards
        return module.ProjectYes(user={"user_id": "ana"}, cards=way, kinds=kinds, request_id="r1", personal_services=personal)
    return made


def test_the_card_a_real_answer_holds_can_be_read():
    assert callable(CardAuthority.from_mapping) and hasattr(CardAuthority, "accepted_access")


def test_only_what_is_new_is_named_and_only_where_the_project_has_ticked_it(yes):
    async def body():
        read = lambda cards: yes(cards).read(project_ref=PROJECT, control_id=CARD)  # noqa: E731
        assert await read(Cards({"fly": NEW, "look": OTHER})) == [], "nothing is old"
        assert await read(Cards({"fly": OLD, "look": OTHER})) == [{"service": KITES, "tools": [], "files": ["fly"], "may_renew": True}]
        assert await read(Cards({"fly": OLD, "look": CHANGED}, can_edit=False)) == [
            {"service": KITES, "tools": ["look"], "files": ["fly"], "may_renew": False}]
        assert await read(Cards({"look": OTHER}, ticked=("look",))) == [], "a tool nobody ticked is no old yes"
    go(body())


def test_what_cannot_be_read_is_not_said(yes):
    async def body():
        cards = Cards({"fly": OLD})
        assert await yes(cards).read(project_ref=PROJECT, control_id="") is None, "a page from before names no Card"
        cards.read = {"ok": False, "error": "project_control_card_denied"}
        assert await yes(cards).read(project_ref=PROJECT, control_id=CARD) is None
    go(body())


def test_one_press_renews_exactly_what_was_shown_and_keeps_every_other_tick(yes):
    async def body():
        cards = Cards({"fly": OLD, "look": OTHER})
        before = {name: list(one) for name, one in cards.operations.items()}
        await yes(cards).renew(project_ref=PROJECT, control_id=CARD, service=KITES, tools=["fly"])
        [saved] = cards.saved
        assert saved["accepted_operations"] == {MAIL: ["fly"]} and saved["resource_operations"] == before
        assert saved["resource_grants"] == {MAIL: ["kites:fly", "kites:look"], "board": ["b"]}
        assert (saved["expected_card_revision"], saved["expected_catalog_version"], saved["request_id"]) == (7, "v1", "r1")
        assert await yes(cards).read(project_ref=PROJECT, control_id=CARD) == []
    go(body())


@pytest.mark.parametrize("asked", [[], ["look"], ["fly", "look"], "fly", None, [1]])
def test_another_list_than_the_page_showed_changes_nothing(yes, asked):
    async def body():
        cards = Cards({"fly": OLD, "look": OTHER})
        with pytest.raises(REFUSED) as refusal:
            await yes(cards).renew(project_ref=PROJECT, control_id=CARD, service=KITES, tools=asked)
        assert refusal.value.reason == "project_server_tool_changed" and cards.saved == []
    go(body())


def test_a_member_renews_nothing_and_a_save_that_kept_the_old_yes_is_no_success(yes):
    async def body():
        renew = lambda cards: yes(cards).renew(project_ref=PROJECT, control_id=CARD, service=KITES, tools=["fly"])  # noqa: E731
        member = Cards({"fly": OLD, "look": OTHER}, can_edit=False)
        with pytest.raises(REFUSED) as refusal:
            await renew(member)
        assert refusal.value.reason == "project_account_owner_or_admin_required" and member.saved == []
        with pytest.raises(REFUSED) as refusal:
            await renew(Cards({"fly": OLD, "look": OTHER}, takes=False))
        assert refusal.value.retryable
    go(body())


def test_the_question_shows_the_projects_part_and_its_yes_comes_first(world):  # noqa: F811
    """The project's yes is renewed before the person's own is kept; if it is refused, nothing is."""
    async def body():
        world.entry = replace(world.entry, said={**world.entry.said, "fly": OLD})
        loan = await world.allow(await world.lend_kite(), recipients=["ana@example.com"])
        world.entry = replace(world.entry, said={**world.entry.said, "fly": NEW})
        people, asked = world.people, []
        service = await people._name(await people._get("ana", loan["connector_id"]))

        def project(may):
            async def read(project_ref, own_agents):
                assert own_agents is loan["own_agents"]
                asked.append(project_ref)
                return [{"service": "another", "tools": ["x"], "files": [], "may_renew": True},
                        {"service": service, "tools": [], "files": ["fly"], "may_renew": may}]
            return read

        async def question():
            [offered] = [one for one in (await people._get("ana", loan["connector_id"], asked=True)).tools if one.name == "fly"]
            kept = await people.open(owner="ana", session="s", project_ref=loan["project_ref"], connector_id=loan["connector_id"],
                                     tools={"fly": offered.descriptor_digest}, own_agents=loan["own_agents"])
            return {"owner": "ana", "session": "s", "name": kept["question"]}

        async def files():
            [row] = [one for one in (await people.mine(owner="ana", project_ref=loan["project_ref"]))["loans"] if one["loan_id"] == loan["loan_id"]]
            return row.get("files_need_yes", [])

        one = await question()
        assert (await people.question(**one, project_yes=project(True)))["project_yes"] == {"tools": [], "files": ["fly"]}
        assert "project_yes" not in await people.question(**one, project_yes=project(False)), "who can't renew it isn't told they do"
        assert "project_yes" not in await people.question(**one) and asked == [loan["project_ref"]] * 2

        async def refused(*_):
            raise REFUSED("project_account_owner_or_admin_required")
        with pytest.raises(REFUSED):
            await people.answer(**one, allow=True, renew=refused)
        assert await files() == ["fly"], "nothing was kept"
        done = []

        async def renewed(project_ref, name, own_agents):
            assert own_agents is loan["own_agents"]
            done.append((project_ref, name, await files()))
        assert (await people.answer(**await question(), allow=True, renew=renewed))["allowed"] is True
        assert done == [(loan["project_ref"], service, ["fly"])] and await files() == [], "the project's first, then theirs"
        no = await people.answer(**await question(), allow=False, renew=refused)
        assert no["allowed"] is False, "a no renews nothing"
    go(body())


@pytest.mark.parametrize("own_agents,look_stale,expected", [
    (False, True, {"tools": ["look"], "files": []}),
    (False, False, None),
    (True, True, {"tools": ["look"], "files": ["fly"]}),
    (True, False, {"tools": [], "files": ["fly"]}),
])
def test_account_question_project_approval_matches_current_scope(world, yes, monkeypatch, own_agents, look_stale, expected):
    async def body():
        monkeypatch.setattr(hub_service("each_time"), "A_SHARED_ACCOUNT_SENDS", False)
        world.modes[one_account.SERVICE] = "own" if own_agents else "project"
        world.projects.add(PROJECT)
        people = world.people
        connector = await people._get("ana", world.entry.connector_id, asked=True)
        service = await people._name(connector)
        offered = {one.name: one.descriptor_digest for one in connector.tools}
        kept = await people.open(owner="ana", session="s", project_ref=PROJECT, connector_id=connector.connector_id,
                                 tools=offered, own_agents=own_agents)
        cards = Cards({"fly": OLD, "look": CHANGED if look_stale else OTHER})
        project_yes = yes(cards, service=service)

        async def read(project_ref, loan_own_agents):
            return await project_yes.read(project_ref=project_ref, control_id=CARD, own_agents=loan_own_agents)

        said = await people.question(owner="ana", session="s", name=kept["question"], project_yes=read)
        assert said.get("project_yes") == expected
        if expected is None:
            assert "project_yes" not in said

    go(body())


def test_shared_allow_preserves_the_omitted_approval_across_transition_to_personal(world, yes, monkeypatch):
    async def body():
        monkeypatch.setattr(hub_service("each_time"), "A_SHARED_ACCOUNT_SENDS", False)
        world.person = "ana"
        world.entry = replace(world.entry, said={"fly": NEW, "look": OTHER},
                              needs={**world.entry.needs, "look": replace(world.entry.needs["look"], recipients=())})
        service = await world.people._name(await world.people._get("ana", world.entry.connector_id))
        old_fly = access(sends=False)
        cards = Cards({"fly": old_fly, "look": CHANGED})

        async def personal(project_ref, names):
            assert (project_ref, names) == (PROJECT, (service,))
            return {service} if world.modes.get(one_account.SERVICE) == "own" else set()

        def allows(_control, entry, name):
            control = SimpleNamespace(
                resource_operations={entry.resource: cards.operations[MAIL]},
                resource_grants={entry.resource: sorted({grant for need in entry.needs.values() for grant in need.grants})},
                accepted_access={entry.resource: cards.given},
            )
            return servers.allowed(control, entry, name)

        monkeypatch.setattr(world, "allows", allows)
        project_yes = yes(cards, personal=personal, service=service)
        shared = await world.lend_kite()
        assert await project_yes.read(project_ref=PROJECT, control_id=CARD) == [
            {"service": service, "tools": ["look"], "files": [], "may_renew": True}
        ]
        for extra in (None, False):
            with pytest.raises(REFUSED, match="project_server_tool_changed"):
                await project_yes.renew(project_ref=PROJECT, control_id=CARD, service=service,
                                        tools=["look", "fly"], own_agents=extra)
        await project_yes.renew(project_ref=PROJECT, control_id=CARD, service=service, tools=["look"], own_agents=False)
        assert cards.saved[-1]["accepted_operations"] == {MAIL: ["look"]}
        assert cards.given["fly"] == old_fly
        assert await project_yes.read(project_ref=PROJECT, control_id=CARD) == []

        world.modes[one_account.SERVICE] = "own"
        loan = await world.lend_kite(own_agents=True)
        assert loan["loan_id"] != shared["loan_id"]
        await world.allow(loan, everyone=True)
        assert "fly" not in (await world.listed())[1]
        with pytest.raises(REFUSED, match="project_does_not_allow_this"):
            await past_the_list(world, loan, "fly", keeps=True, candidate="w_" + "a" * 40)
        assert not world.sent and not world.waiting.rows
        assert await project_yes.read(project_ref=PROJECT, control_id=CARD) == [
            {"service": service, "tools": ["fly"], "files": [], "may_renew": True}
        ]
        await project_yes.renew(project_ref=PROJECT, control_id=CARD, service=service, tools=["fly"])
        assert (await world.try_it(text="ana@example.com")).structured_content["reason"] == "project_waits_for_owner"
        assert not world.sent

    go(body())
