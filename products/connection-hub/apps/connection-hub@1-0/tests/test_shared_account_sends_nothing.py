"""From an account lent to everybody's agents nothing is sent or published yet, and reading goes on."""

from dataclasses import replace

import pytest

import test_platform_loans as one_account
from hub_services import hub_service
from test_project_mail_recipients import Post
from test_project_servers import go

Refused = hub_service("project_account_use").ProjectAccountRefused
door = hub_service("project_server_use")
CALLS = [{}, {"keeps": True, "candidate": "w_" + "a" * 40}, {"keeps": True, "waiting_id": "w_" + "a" * 40}]


@pytest.fixture
def world(tmp_path):
    return Post(tmp_path)


async def past_the_list(world, loan, tool, **kept):
    """A call that comes although the tool stands in no list."""
    words = {"text": "ana@example.com"}
    return await world.door().call(access_id="access-1", client_id="client-1", loan_id=loan["loan_id"], tool=tool, digest=loan["tools"][tool],
                                   arguments=words, kept=door.Kept(arrived=words, **kept))


@pytest.mark.parametrize("person", ["owner-1", "ana"])
@pytest.mark.parametrize("kind", ["sends", "publishes"])
def test_shared_nobodys_agent_finds_it_or_gets_it_past_the_list_and_reading_goes_on(world, person, kind):
    async def body():
        needs = world.entry.needs
        world.entry = replace(world.entry, needs={"fly": replace(needs["fly"], sends=kind == "sends", publishes=kind == "publishes"),
                                                  "look": replace(needs["look"], recipients=())})
        world.person = person
        loan = await world.lend_kite()
        if kind == "sends":
            await world.allow(loan, everyone=True)
        assert set((await world.listed())[1]) == {"look"}
        for kept in CALLS:
            with pytest.raises(Refused) as refused:
                await past_the_list(world, loan, "fly", **kept)
            assert refused.value.reason == "project_server_tool_not_given"
        assert world.sent == [] and world.waiting.rows == {}, "nothing went out, and nobody was asked"
        assert not (await world.try_it("look")).is_error and [one[2] for one in world.sent] == ["look"]
    go(body())


def test_for_the_owners_own_agents_it_asks_as_before_and_nobody_elses_finds_it(world):
    async def body():
        world.modes[one_account.SERVICE] = "own"
        loan = await world.lend_kite(own_agents=True)
        await world.allow(loan, everyone=True)
        assert (await world.listed())[1] == {}
        with pytest.raises(Refused, match="loan_not_found"):
            await past_the_list(world, loan, "fly", **CALLS[1])
        world.person = "ana"
        assert set((await world.listed())[1]) == {"look", "fly"} and world.sent == []
        assert not (await world.approved(text="ana@example.com")).is_error
        assert [one[2] for one in world.sent] == ["fly"]
    go(body())


def test_it_is_off_and_the_page_hears_which_tools(world, monkeypatch):
    each, connector_of = hub_service("each_time"), hub_service("platform_loans").PlatformConnector

    def said(**marks):
        needs = {"fly": replace(world.entry.needs["fly"], **marks)}
        return each.for_page(connector_of(owner_subject="ana", entry=replace(world.entry, needs=needs)), "fly")

    assert each.A_SHARED_ACCOUNT_SENDS is False
    assert said(sends=True, publishes=False)["shared"] is said(sends=False, publishes=True)["shared"] is False
    assert "shared" not in said(sends=False, publishes=False)
    monkeypatch.setattr(each, "A_SHARED_ACCOUNT_SENDS", True)
    assert "shared" not in said(sends=True, publishes=True)
