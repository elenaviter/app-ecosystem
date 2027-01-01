"""Any other mailbox behind the same record as Mail's: this app reads it itself, and our server is never asked with it."""

from __future__ import annotations

from dataclasses import replace

import pytest
from hub_services import hub_service

import test_platform_loans as one_account
from connection_hub.delegated_gateway import DelegatedGatewayError
from test_project_servers import LIBRARY, go
from test_platform_servers import account, listed, said, settings, tool

other = hub_service("other_mailbox")
servers, each = hub_service("platform_servers"), hub_service("each_time")
platform = one_account.platform


class Boxes:
    def __init__(self):
        self.asked, self.no = [], None

    def reader(self, owner, account_id):
        boxes = self

        class Reader:
            async def search(self, query):
                return await self.say("search", query, {"messages": [{"id": f"7.{n}", "subject": "Kites"} for n in range(1, 6)]})

            async def read(self, message_id):
                return await self.say("read", message_id, {"headers": {"subject": "Kites"}, "body_text": "Up"})

            async def say(self, what, value, answer):
                boxes.asked.append((owner, account_id, what, value))
                if boxes.no:
                    raise boxes.no
                return answer
        return Reader()


class Box(one_account.World):
    """``look`` searches and ``fly`` reads; the account is a mailbox our server doesn't know."""

    def __init__(self, folder):
        super().__init__(folder)
        self.boxes = Boxes()
        needs = self.entry.needs
        self.entry = replace(self.entry, provider_id=other.PROVIDER, account_id="mailbox_1", private=("ana@post.example",), needs={
            "look": replace(needs["look"], claims=(other.CLAIM,), our_reader="search"),
            "fly": replace(needs["fly"], claims=(other.CLAIM,), our_reader="read")})

    def platform(self):
        found = super().platform()
        found._mailboxes = self.boxes
        return found


@pytest.fixture
def world(tmp_path):
    return Box(tmp_path)


def test_it_is_searched_and_read_here_with_a_card_that_opens_no_account(world):
    async def body():
        await world.lend_kite()
        assert [asked["account_scope"] for _, asked in world.cards.made] == [{}]
        heard = await world.try_it("look", query="kites", max_results=2)
        assert [one["id"] for one in heard.structured_content["ret"]["messages"]] == ["7.1", "7.2"]
        heard = await world.try_it("fly", message_id="7.2")
        assert heard.structured_content["ret"] == {"message": {"id": "7.2", "headers": {"subject": "Kites"}, "body_text": "Up"}}
        assert world.boxes.asked == [("ana", "mailbox_1", "search", "kites"), ("ana", "mailbox_1", "read", "7.2")]
        assert world.sent == [], "our server hears nothing of it"
    go(body())


@pytest.mark.parametrize("name, arguments", [
    ("look", {"query": "a\nb"}), ("look", {"query": "x" * 1001}), ("look", {"query": 7}), ("look", {"query": "a", "max_results": 0}),
    ("look", {"query": "a", "max_results": "5"}), ("fly", {}), ("fly", {"message_id": "7.2 BODY"}), ("fly", {"message_id": ["7.2"]})])
def test_what_no_mailbox_is_asked_with_is_refused_before_it(world, name, arguments):
    async def body():
        await world.lend_kite()
        assert (await world.try_it(name, **arguments)).structured_content["ok"] is False and world.boxes.asked == []
    go(body())


def test_a_refusal_has_our_words_and_a_refused_password_is_for_its_person(world):
    async def body():
        await world.lend_kite()
        world.boxes.no = other.MailboxRefused("mailbox_busy", "Two are in progress.")
        heard = await world.try_it("look", query="kites")
        assert heard.structured_content["error"] == {"code": "mailbox_busy", "message": "Two are in progress."}
        world.boxes.no = other.MailboxRefused("mailbox_password_refused")
        heard = await world.try_it("look", query="kites")
        assert heard.is_error and heard.structured_content["reason"] == "lender_must_sign_in_again"
        world.boxes = None
        assert (await world.try_it("look", query="kites")).structured_content["error"]["code"] == "mailbox_unavailable"
    go(body())


def test_once_its_record_ends_it_is_not_read(world):
    async def body():
        loan = await world.lend_kite()
        found = (await world.listed())[1]["look"]
        await world.people.end(owner="ana", project_ref=LIBRARY, loan_id=loan["loan_id"])
        with pytest.raises(DelegatedGatewayError, match="tool_not_in_current_card"):
            await world.call(found, query="kites")
        assert world.boxes.asked == []
    go(body())


@pytest.mark.asyncio
async def test_the_catalog_says_for_which_tools_such_a_mailbox_is_enough():
    mail = {"find": tool("letters", ["mail:read"], {"shop": ["mail:read"]}, our_reader="search"),
            "get": tool("letters", ["mail:read"], {"shop": ["mail:read"]}, our_reader="read"),
            "send": tool("letters", ["mail:send"], {"shop": ["mail:send"]}, recipients=["to"], sends=True),
            "odd": tool("letters", ["mail:read"], {"shop": ["mail:read"]}, our_reader="delete")}
    box, shop = account("box", other.PROVIDER, (other.CLAIM,)), account("one", claims=("mail:read", "mail:send"))
    found = listed([box, shop], settings(mail), live=said(*mail))[0]
    items = {one["provider_id"]: one for one in await found.offered("ana")}
    assert [one["name"] for one in items[other.PROVIDER]["tools"]] == ["find", "get"]
    assert [one["name"] for one in items["shop"]["tools"]] == ["find", "get", "send"]
    assert items["shop"]["service"] == items[other.PROVIDER]["service"], "one kind, so the same ticks"
    ours = await found.one("ana", items[other.PROVIDER]["connector_id"])
    theirs = await found.one("ana", items["shop"]["connector_id"])
    assert {name: one.our_reader for name, one in ours.needs.items()} == {"find": "search", "get": "read"}
    assert {one.our_reader for one in theirs.needs.values()} == {""}
    # whoever keeps it, and whatever its account may do: also one that only sends
    sends = listed([account("two", claims=("mail:send",))], settings(mail), live=said(*mail))[0]
    only_sends = await sends.one("ana", (await sends.offered("ana"))[0]["connector_id"])
    assert set(only_sends.needs) == {"send"}
    for entry in (ours, theirs, only_sends):
        assert each.most_of(platform.PlatformConnector(owner_subject="ana", entry=entry), None, None) is None, "a mailbox has no table in the project"
    nobody = await listed([], settings(mail), live=said(*mail))[0].offered("ana")
    assert [one["provider_id"] for one in nobody] == ["shop"], "whoever has none is led to the usual one"


@pytest.mark.asyncio
@pytest.mark.parametrize("provider", ["google", "icloud_mail", other.PROVIDER])
async def test_a_project_links_any_mailbox_for_the_first_time_and_sending_still_asks(provider):
    # what an account of this deployment may do is the same for the first two; our own reader only searches and reads
    accounts = {"google": ["mail:read", "mail:write", "mail:send"], "icloud_mail": ["mail:read", "mail:write", "mail:send"]}
    only = lambda *claims: {name: [one for one in claims] for name in accounts}
    mail = {"find": tool("letters", ["mail:read"], only("mail:read"), our_reader="search"),
            "draft": tool("letters", ["mail:write"], only("mail:write"), recipients=["to"]),
            "send": tool("letters", ["mail:send"], only("mail:send"), recipients=["to"], sends=True),
            "fold": tool("paper", ["paper:write"], only("mail:read") | {other.PROVIDER: [other.CLAIM]})}
    claims = (other.CLAIM,) if provider == other.PROVIDER else tuple(accounts["google"])
    found = listed([account("one", provider, claims)], settings(mail), live=said(*mail))[0]
    entries = [await found.one("ana", one["connector_id"]) for one in await found.offered("ana") if one["connector_id"]]
    letters = [one for one in entries if "find" in one.needs]
    assert len(letters) == 1 and set(letters[0].needs) == ({"find"} if provider == other.PROVIDER else {"find", "draft", "send"})
    box = platform.PlatformConnector(owner_subject="ana", entry=letters[0])
    for allowed in (None, [], ["find"]):
        assert each.most_of(box, allowed, None) is None, "nobody can fill a table for it, so none is asked for"
    if provider != other.PROVIDER:
        most = each.most_of(box, None, None)
        assert each.may_be_always(box, "send", {}, most) is False, "without the project's tick each mail is asked about"
        assert each.may_be_always(box, "send", {"send": "m1"}, most) is True and each.needs_a_list(box, "send")
    for one in entries:
        if "fold" in one.needs:
            paper = platform.PlatformConnector(owner_subject="ana", entry=one)
            assert each.most_of(paper, None, None) == {}, "every other connector keeps its table"
            break
    else:
        pytest.fail("the other kind isn't offered, so nothing is shown of it")
