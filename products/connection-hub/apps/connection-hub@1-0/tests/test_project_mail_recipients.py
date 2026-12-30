"""To whom an agent may write from a person's mailbox: only what its owner listed, and exactly what was checked goes out."""

from __future__ import annotations

import asyncio
import os
import uuid
from dataclasses import replace

import pytest
from hub_services import hub_service

import test_platform_loans as one_account
from test_project_servers import LIBRARY, go

mail = hub_service("project_mail_recipients")
waiting = hub_service("waiting_calls")
Refused = hub_service("project_account_use").ProjectAccountRefused
LISTED = mail.checked_list(False, ["Ana@Example.com", " @School.example ", "ana@example.com"])


def test_the_list_keeps_whole_addresses_and_whole_domains_once_each():
    assert LISTED.recipients == ("@school.example", "Ana@example.com") and not LISTED.everyone
    assert mail.MayWriteTo().refused(["a@b.example"]) == ["a@b.example"], "begins with nobody"
    assert mail.MayWriteTo(True).refused(["a@b.example"]) == []


@pytest.mark.parametrize("everyone, recipients", [
    ("true", []), (None, []), (False, None), (False, "a@b.example"), (False, ["*@b.example"]), (False, ["@"]), (False, ["@b"]),
    (False, ["b.example"]), (False, ["@*.b.example"]), (False, ["Ana <ana@b.example>"]), (False, [1]), (False, ["a@b.example,c@d.example"]),
    (False, [f"a{n}@b.example" for n in range(101)])])
def test_anything_else_is_no_list(everyone, recipients):
    with pytest.raises(Refused, match="project_mail_recipients_invalid"):
        mail.checked_list(everyone, recipients)


@pytest.mark.parametrize("address, goes", [
    ("ANA@example.COM", True), ("teacher@school.example", True), ("x@evil-school.example", False), ("x@sub.school.example", False),
    ("x@school.example.evil.example", False), ("anna@example.com", False), ("ana@example.com.evil.example", False)])
def test_a_domain_is_the_whole_domain_and_an_address_the_whole_address(address, goes):
    assert (LISTED.refused([address]) == []) is goes


@pytest.mark.parametrize("written", [
    "Ana <ana@example.com>", '"ana@example.com" <x@evil.example>', "x@evil.example <ana@example.com>", "ana@example.com x@evil.example",
    "ana@example.com\tx@evil.example", "nobody", "ana@example.com, nobody", "(x@evil.example) ana@example.com", "ana@example.com\x00",
    "=?utf-8?q?x=40evil.example=2C_ana?=@school.example", "=?utf-8?b?eEBldmlsLmV4YW1wbGUsIGFuYQ==?=@school.example",
    "ana@example.com\u2028x@evil.example", "group: x@evil.example;", "a@evil.example@example.com", ["ana@example.com"], {"a": 1}, 7, False])
def test_what_is_no_plain_address_refuses_the_message_instead_of_being_skipped(written):
    with pytest.raises(mail.RecipientRefused, match="project_mail_recipient_invalid"):
        mail.checked_arguments({"to": written}, ("to", "cc", "bcc"), LISTED)


@pytest.mark.parametrize("name", ["to", "cc", "bcc"])
@pytest.mark.parametrize("coded", ["=?utf-8?q?x=40evil.example=2C_ana?=@school.example",
                                   "=?utf-8?b?eEBldmlsLmV4YW1wbGUsIGFuYQ==?=@school.example"])
@pytest.mark.parametrize("may", [LISTED, mail.MayWriteTo(True), None])   # None: a draft
def test_a_coded_word_never_becomes_another_address(monkeypatch, name, coded, may):
    refuses = lambda: pytest.raises(mail.RecipientRefused, match="project_mail_recipient_invalid")
    with refuses():
        mail.checked_arguments({"to": "ana@example.com", name: coded}, ("to", "cc", "bcc"), may)
    with pytest.raises(Refused):
        mail.checked_list(False, [coded])
    # and if the first check ever let one through, reading back what was written stops it
    monkeypatch.setattr(mail, "addresses_in", lambda value: [value] if value else [])
    with refuses():
        mail.checked_arguments({name: coded}, ("to", "cc", "bcc"), may)


def test_every_plain_address_reads_back_as_it_was_written():
    plain = ["o'neil+list@school.example", "a.b-c_d@school.example", "{x}~!#$%&/^`|@school.example", "A@b-c.example"]
    many = [*plain, *(f"{'long' * 12}{n}@{'sub.' * 10}school.example" for n in range(90))]   # folded over many lines
    assert mail.checked_arguments({"to": ";".join(many)}, ("to",), mail.MayWriteTo(True)) == {"to": ", ".join(many)}


def test_the_server_gets_the_addresses_that_were_checked_and_the_rest_untouched():
    asked = {"to": " ana@example.com ;teacher@SCHOOL.example\r\n", "cc": "", "subject": "To: x@evil.example"}
    assert mail.checked_arguments(asked, ("to", "cc", "bcc"), LISTED) == {
        "to": "ana@example.com, teacher@school.example", "cc": "", "subject": "To: x@evil.example"}
    for name in ("to", "cc", "bcc"):
        with pytest.raises(mail.RecipientRefused, match="not_allowed") as refused:
            mail.checked_arguments({"to": "ana@example.com", name: "x@evil.example"}, ("to", "cc", "bcc"), LISTED)
        assert refused.value.addresses == ["x@evil.example"]
    with pytest.raises(mail.RecipientRefused, match="too_many"):
        mail.checked_arguments({"to": ",".join(f"a{n}@b.example" for n in range(101))}, ("to",), mail.MayWriteTo(True))


def test_the_hours_count_holds_for_calls_at_the_same_time():
    url = os.environ.get("REDIS_URL")
    if not url:
        pytest.skip("REDIS_URL is not set; the count needs a disposable Redis")

    async def body():
        from redis.asyncio import Redis

        redis, name = Redis.from_url(url), f"hub:test-mail:{uuid.uuid4().hex}"
        try:
            limit = hub_service("project_account_limit").AccountHourlyLimit(redis, name, hub_service("an_hour").AT_THE_START["account"])
            waits = await asyncio.gather(*(limit("ana", "acc-1") for _ in range(40)))
            assert waits.count(0) == 30 and all(0 < wait <= 3600 for wait in waits if wait)
            assert await limit("ana", "acc-2") == 0 and await limit("ben", "acc-1") == 0
        finally:
            for key in [one async for one in redis.scan_iter(f"{name}:*")]:
                await redis.delete(key)
            await redis.aclose()
    asyncio.run(body())


class Kept:
    """The store, as far as a call and the page use it."""

    def __init__(self):
        self.rows, self.away, self.count, self.wait = {}, False, [], 0

    async def one_more(self, subject, account_id, *, only_look=False, **_whose):
        if self.wait is None:
            raise ConnectionError("redis.example")
        if not only_look:
            self.count.append((subject, account_id))
        return self.wait

    async def read(self, loan):
        if self.away:
            raise ConnectionError("db.example")
        return self.rows.get((loan["loan_id"], loan["incarnation"]), mail.MayWriteTo())

    async def save(self, loan, may, was=None):
        kept = await self.read(loan)
        if was is not None and not kept.same(was) and not kept.same(may):
            return False
        self.rows[(loan["loan_id"], loan["incarnation"])] = may
        return True

    async def forget(self, loan):
        self.rows = {key: may for key, may in self.rows.items() if key[0] != loan["loan_id"]}


class Post(one_account.World):
    """``fly`` sends to ``text``; ``look`` only writes a draft to it."""

    def __init__(self, folder):
        super().__init__(folder)
        self.kept = self.hour = Kept()
        needs = self.entry.needs
        self.entry = replace(self.entry, tools=tuple(one_account.tool(one.name, more=("to", "cc", "bcc", "note", "post")) for one in self.entry.tools), needs={
            "fly": replace(needs["fly"], recipients=("text",), sends=True, not_given=("already",)),
            "look": replace(needs["look"], recipients=("text",))})

    def platform(self):
        found = super().platform()
        found.recipients = self.kept
        found._count = self.hour.one_more
        return found

    def for_owner(self):
        async def outside(row, arguments):
            return await self.platform().outside(self.records.rows[row["loan_id"]], row["tool"], arguments, channel=waiting.channel_of(row))

        async def files(row):
            return await self.platform().files_of(self.records.rows[row["loan_id"]], row["tool"])

        async def limited(row, arguments):
            return await self.platform().outside(self.records.rows[row["loan_id"]], row["tool"], arguments, limit=True, channel=waiting.channel_of(row))

        async def opens(row, arguments):
            return await self.platform().opens_in(self.records.rows[row["loan_id"]], row["tool"], arguments)

        return waiting.WaitingCallsForPeople(calls=self.waiting, secret=self.secret, tell=self.hear, outside=outside, files=files,
                                            limited=limited, opens=opens)

    async def approved(self, name="fly", **arguments):
        """The call waits, ana looks at it and says yes, and the agent's client makes it again."""
        asked = await self.try_it(name, **arguments)
        assert asked.structured_content["reason"] == "project_waits_for_owner", asked
        [key] = [asked.structured_content["waiting"]["id"]]
        seen = await self.for_owner().look(owner="ana", name=key, arguments=arguments)
        said = await self.for_owner().answer(owner="ana", name=key, answer="approve", mark=seen["mark"], arguments=arguments)
        assert said == {"ok": True, "state": "approved"}
        return await self.try_it(name, waiting_id=key, **arguments)

    async def allow(self, loan, owner="ana", everyone=False, recipients=()):
        now = self.kept.rows.get((loan["loan_id"], loan["incarnation"]), mail.MayWriteTo()).shown()
        return (await self.people.write_to(owner=owner, project_ref=loan["project_ref"], loan_id=loan["loan_id"], everyone=everyone,
                                           recipients=list(recipients), was=now))["loan"]


@pytest.fixture
def world(tmp_path, monkeypatch):
    monkeypatch.setattr(hub_service("each_time"), "A_SHARED_ACCOUNT_SENDS", True)
    return Post(tmp_path)


def test_a_message_goes_only_to_whom_the_mailboxs_owner_allowed(world, monkeypatch):
    """The stricter form: a yes to one message opens no other address."""
    monkeypatch.setattr(one_account.use.ProjectServerDoor, "a_yes_is_enough", False)

    async def body():
        loan = await world.lend_kite()
        said = await world.try_it(text="ana@example.com")
        assert said.is_error and said.structured_content["reason"] == "project_mail_recipient_not_allowed"
        assert said.structured_content["addresses"] == ["ana@example.com"] and world.sent == []
        shown = await world.allow(loan, recipients=["@example.com"])
        assert shown["may_write_to"] == {"everyone": False, "recipients": ["@example.com"]}
        assert not (await world.approved(text="ana@example.com;")).is_error
        assert world.sent[-1][3]["text"] == "ana@example.com"
        assert (await world.try_it(text="ana@example.com, x@evil.example")).is_error and len(world.sent) == 1
        await world.allow(loan, everyone=True)
        assert not (await world.approved(text="x@evil.example")).is_error
        world.kept.away = True
        said = await world.try_it(text="ana@example.com")
        assert said.is_error and said.structured_content["reason"] == "project_mail_recipients_unavailable" and len(world.sent) == 2
        assert (await world.people._shown(loan, "ana"))["may_write_to"] is None, "its owner sees that it can't be read"
    go(body())


def test_a_window_that_began_with_an_older_list_saves_nothing(world):
    """Two windows: what one took off doesn't come back with the other's save, and what one added isn't lost."""
    async def body():
        loan = await world.lend_kite()
        save = lambda recipients, was, everyone=False: world.people.write_to(
            owner="ana", project_ref=loan["project_ref"], loan_id=loan["loan_id"], everyone=everyone, recipients=recipients, was=was)
        nobody, both = {"everyone": False, "recipients": []}, {"everyone": False, "recipients": ["ben@b.example", "vera@b.example"]}
        assert (await save(["vera@b.example", "ben@b.example"], nobody))["loan"]["may_write_to"] == both
        await save(["ben@b.example"], both)   # the second window takes vera off
        for mine in (["ben@b.example", "vera@b.example", "yann@b.example"], []):
            with pytest.raises(Refused, match="^project_server_list_changed$"):
                await save(mine, both)
        assert (await world.people._shown(loan, "ana"))["may_write_to"]["recipients"] == ["ben@b.example"]
        await save(["ben@b.example"], both)   # already kept, as after a lost answer
        await save(["ben@b.example", "yann@b.example"], {"everyone": False, "recipients": ["BEN@b.example"]})
        await save(["zoe@b.example"], None)   # an older page says nothing of it
        for wrong in ([], "x", {}, {"everyone": False}, {"everyone": 0, "recipients": []}, {"everyone": False, "recipients": [1]}):
            with pytest.raises(Refused, match="^project_mail_recipients_invalid$"):
                await save(["a@b.example"], wrong)
        assert (await world.people._shown(loan, "ana"))["may_write_to"]["recipients"] == ["zoe@b.example"]
    go(body())


def test_a_yes_to_a_letter_whose_address_was_taken_off_is_refused_at_the_press(world):
    async def body():
        loan = await world.lend_kite()
        await world.allow(loan, recipients=["ana@example.com"])
        asked = (await world.try_it(text="ana@example.com")).structured_content["waiting"]["id"]
        page, words = world.for_owner(), {"text": "ana@example.com"}
        mark = (await page.look(owner="ana", name=asked, arguments=words))["mark"]
        press = lambda answer="approve": page.answer(owner="ana", name=asked, answer=answer, mark=mark, arguments=words)
        await world.allow(loan, recipients=["ben@example.com"])
        with pytest.raises(Refused, match="^project_mail_recipient_not_allowed$"):
            await press()
        assert world.waiting.rows[asked]["state"] == "waiting" and world.sent == [], "no yes is left that could count later"
        await world.allow(loan, recipients=[])   # without an address each letter is asked about, and the yes counts
        assert await press() == {"ok": True, "state": "approved"}
        asked = (await world.try_it(text="ana@example.com", waiting_id="")).structured_content["waiting"]["id"]
        await world.allow(loan, recipients=["ben@example.com"])
        assert (await press("deny"))["state"] in ("denied", "over")
    go(body())


def test_a_draft_needs_plain_addresses_only_and_never_says_it_was_sent(world):
    async def body():
        await world.lend_kite()
        world.kept.away = True   # nothing goes out: the list isn't asked
        assert not (await world.try_it("look", text="x@evil.example")).is_error
        assert (await world.try_it("look", text="Ana <x@evil.example>")).is_error
        world.kept.away = False
        await world.allow(next(iter(world.records.rows.values())), everyone=True)
        said = await world.try_it(text="ana@example.com", already=True)
        assert said.is_error and said.structured_content["reason"] == "project_server_argument_not_given" and len(world.sent) == 1
        assert world.waiting.rows == {}, "nor is its owner asked"
    go(body())


@pytest.mark.parametrize("name", ["to", "cc", "bcc"])
def test_a_list_with_an_address_is_a_limit_and_a_refused_one_rings_nobody(world, name):
    async def body():
        needs = world.entry.needs
        world.entry = replace(world.entry, needs={**needs, "fly": replace(needs["fly"], recipients=("text", "to", "cc", "bcc"))})
        await world.allow(await world.lend_kite(), recipients=["ana@example.com", "@school.example"])
        for other in ("x@evil.example", "a@sub.school.example", "ana@example.com, x@evil.example"):
            said = (await world.try_it(text="ana@example.com", **{name: other})).structured_content
            assert said["reason"] == "project_mail_recipient_not_allowed" and "Services" in said["message"]
            assert said["addresses"] == [other.split(", ")[-1]]
        assert world.waiting.rows == {} and world.news == [] and world.sent == [] and world.hour.count == []
        assert not (await world.approved(text="ANA@example.com", **{name: "b@school.example"})).is_error and len(world.sent) == 1
    go(body())


def test_an_address_taken_off_the_list_gets_nothing_any_more_also_with_a_yes(world):
    async def body():
        loan = await world.lend_kite()
        await world.allow(loan, recipients=["ana@example.com", "ben@example.com"])
        name = (await world.try_it(text="ana@example.com")).structured_content["waiting"]["id"]
        seen = await world.for_owner().look(owner="ana", name=name, arguments={"text": "ana@example.com"})
        await world.for_owner().answer(owner="ana", name=name, answer="approve", mark=seen["mark"], arguments={"text": "ana@example.com"})
        await world.allow(loan, recipients=["ben@example.com"])
        said = await world.try_it(text="ana@example.com", waiting_id=name)
        assert said.structured_content["reason"] == "project_mail_recipient_not_allowed" and world.sent == []
    go(body())


def test_a_domain_where_anybody_gets_a_mailbox_is_no_entry_also_not_an_old_one():
    for entry in ("@gmail.com", "@GMX.de"):
        with pytest.raises(Refused):
            mail.checked_list(False, ["ana@example.com", entry])
    assert mail.checked_list(False, ["allowed-fixture@gmail.com"]).refused(["other-fixture@gmail.com"]) == [
        "other-fixture@gmail.com"
    ]
    assert mail.MayWriteTo(False, ("@gmail.com",)).refused(["other-fixture@gmail.com"]) == ["other-fixture@gmail.com"]


def test_without_a_list_every_message_asks_and_the_window_names_the_addresses(world):
    async def body():
        await world.lend_kite()
        for to, outside in (("x@evil.example", ["x@evil.example"]), ("a@sub.example.com, ana@example.com", ["a@sub.example.com", "ana@example.com"])):
            asked = (await world.try_it(text=to)).structured_content
            name, before = asked["waiting"]["id"], len(world.sent)
            assert asked["reason"] == "project_waits_for_owner" and asked["waiting"]["owner"] == "ana"
            seen = await world.for_owner().look(owner="ana", name=name, arguments={"text": to})
            assert (seen["same"], seen["outside"], seen["may_allow"]) == (True, outside, []) and to not in repr(world.waiting.rows)
            assert (await world.for_owner().answer(owner="ana", name=name, answer="approve", mark=seen["mark"],
                                                   arguments={"text": to}))["state"] == "approved" and len(world.sent) == before
            assert not (await world.try_it(text=to, waiting_id=name)).is_error and world.sent[-1][3]["text"] == to
            assert (await world.try_it(text=to, waiting_id=name)).is_error and len(world.sent) == before + 1, "once"
        assert [state for _name, state in world.news][:3] == ["waiting", "approved", "sent"]
    go(body())


def test_a_yes_never_gets_past_what_was_refused_without_a_question(world):
    """Addresses that aren't plain, files, and a tool the project can't have: no question, and nothing kept."""
    async def body():
        await world.allow(await world.lend_kite(), everyone=True)
        for asked, reason in (({"text": "Ana <x@evil.example>"}, "project_mail_recipient_invalid"),
                              ({"text": "ana@example.com", "already": True}, "project_server_argument_not_given"),
                              ({"text": "ana@example.com", "note": "Hi\u200b"}, "project_call_can_not_be_shown")):
            assert (await world.try_it(**asked)).structured_content["reason"] == reason
        loan = next(iter(world.records.rows.values()))
        with pytest.raises(Refused, match="project_server_tool_not_given"):   # as ``productivity_mail_send_draft``, which has a stricter way
            await world.door().call(access_id="a", client_id="c", loan_id=loan["loan_id"], tool="send_draft", digest="d", arguments={"draft": "1"},
                                    kept=waiting.Kept(keeps=True, candidate="w_" + "a" * 32, arrived={"draft": "1"}))
        assert world.waiting.rows == {} and world.sent == [] and world.news == []
    go(body())


def test_an_older_client_sends_nothing(world):
    async def body():
        await world.allow(await world.lend_kite(), everyone=True)
        world.keeps = False
        said = await world.try_it(text="ana@example.com")
        assert said.is_error
        assert said.structured_content["reason"] == "project_needs_newer_pb"
        assert said.structured_content["retryable"] is False
        assert "program on this machine is too old" in said.structured_content["message"]
        assert world.sent == [] and world.waiting.rows == {}
        assert not (await world.try_it("look", text="ana@example.com")).is_error, "what doesn't ask goes on"
    go(body())


def test_a_mail_the_service_refused_failed_and_one_without_an_answer_is_unknown(world):
    async def body():
        await world.allow(await world.lend_kite(), everyone=True)
        for reply, state in (({"ok": False, "error": "quota"}, "failed"), (ConnectionError("gone"), "unknown"), ({"ok": True}, "sent")):
            world.reply = reply
            await world.approved(text="ana@example.com", note=state)
            assert list(world.waiting.rows.values())[-1]["state"] == state
        assert len(world.sent) == 3
    go(body())


def test_a_mailbox_writes_only_so_much_in_an_hour_drafts_too(world):
    async def body():
        await world.allow(await world.lend_kite(), recipients=["ana@example.com"])
        assert (await world.try_it(text="x@evil@example")).is_error and world.hour.count == [], "a refused one doesn't count"
        assert not (await world.approved(text="ana@example.com")).is_error
        assert not (await world.try_it("look", text="ana@example.com")).is_error
        assert world.hour.count == [("ana", world.entry.account_id)] * 2, "what left and the draft count, the question doesn't"
        sent = len(world.sent)
        world.hour.wait = 120
        for name in ("fly", "look"):
            said = await world.try_it(name, text="ana@example.com")
            assert (said.structured_content["reason"], said.structured_content["retry_after_seconds"]) == ("project_mail_limit_reached", 120)
        world.hour.wait = None
        said = await world.try_it(text="ana@example.com")
        assert said.structured_content["reason"] == "project_mail_limit_unavailable" and len(world.sent) == sent
    go(body())


@pytest.mark.parametrize("before, after", [(True, False), (False, True)])
def test_from_personal_to_shared_and_back_the_list_begins_with_nobody(world, before, after):
    async def body():
        world.person = "ana"
        if before:
            world.modes[one_account.SERVICE] = "own"
        first = await world.lend_kite(own_agents=before)
        await world.allow(first, everyone=True)
        ask = lambda own: world.people.open(owner="ana", session="s", project_ref=LIBRARY, connector_id=world.entry.connector_id,
                                            own_agents=own, tools={one.name: one.descriptor_digest for one in world.entry.tools})
        await ask(before)
        same = await world.people.question(owner="ana", session="s", name="q")
        assert same["may_write_to"] == {"everyone": True, "recipients": []}, "the same agents: it stays"
        world.modes.clear() if before else world.modes.update({one_account.SERVICE: "own"})
        await ask(after)
        asked = await world.people.question(owner="ana", session="s", name="q")
        assert asked["may_write_to"] == {"everyone": False, "recipients": []}
        [loan_id] = (await world.yes())["loans"]
        assert loan_id != first["loan_id"] and world.kept.rows == {}
        assert (await world.people._shown(world.records.rows[loan_id], "ana"))["may_write_to"] == asked["may_write_to"]
    go(body())


def test_the_list_goes_with_its_record(world):
    async def body():
        loan = await world.lend_kite()
        await world.allow(loan, everyone=True)
        await world.people.end(owner="ana", project_ref=LIBRARY, loan_id=loan["loan_id"])
        assert world.kept.rows == {}
    go(body())


def test_without_a_store_nothing_is_sent(world):
    async def body():
        await world.lend_kite()
        world.kept = None
        assert (await world.try_it(text="ana@example.com")).structured_content["reason"] == "project_mail_recipients_unavailable"
        assert world.sent == []
    go(body())


def test_nobody_but_the_mailboxs_owner_sets_or_sees_the_list(world):
    async def body():
        loan = await world.lend_kite()
        with pytest.raises(Refused, match="project_account_loan_not_found"):
            await world.allow(loan, owner="bob", everyone=True)
        assert world.kept.rows == {}
        world.entry = replace(world.entry, incarnation="two")   # signed in anew, perhaps as somebody else
        with pytest.raises(Refused, match="lender_must_allow_again"):
            await world.allow(loan, everyone=True)
        assert "may_write_to" not in await world.people._shown(loan, "bob")
    go(body())


def test_the_table_begins_empty_and_forgets_with_the_account():
    dsn = os.environ.get("CONNECTION_HUB_TEST_POSTGRES_DSN")
    if not dsn:
        pytest.skip("CONNECTION_HUB_TEST_POSTGRES_DSN is not set")

    async def body():
        import asyncpg

        pool = await asyncpg.create_pool(dsn, min_size=1, max_size=3)
        store = mail.PostgresMailRecipients(pool=pool, tenant="t", project=f"p{uuid.uuid4().hex[:12]}")
        try:
            await asyncio.gather(store.ensure_schema(), store.ensure_schema())
            loan = {"loan_id": "one", "lender_subject": "ana", "connector_id": "platform:abc:google:acc-1", "project_ref": LIBRARY, "incarnation": "one"}
            assert await store.read(loan) == mail.MayWriteTo()
            await store.save(loan, LISTED)
            assert await store.read(loan) == LISTED
            for other in ({"loan_id": "two"}, {"incarnation": "two"}):
                assert await store.read({**loan, **other}) == mail.MayWriteTo()
            await store.save({**loan, "incarnation": "two"}, mail.MayWriteTo(True))
            assert await store.read(loan) == mail.MayWriteTo() and (await store.read({**loan, "incarnation": "two"})).everyone
            await store.forget_account(lender_subject="ana", provider_id="google", account_id="acc-11")
            assert (await store.read({**loan, "incarnation": "two"})).everyone
            await store.forget_account(lender_subject="ana", provider_id="google", account_id="acc-1")
            assert await store.read({**loan, "incarnation": "two"}) == mail.MayWriteTo()
            await store.save(loan, LISTED)
            await store.save({**loan, "loan_id": "two"}, LISTED)
            await store.forget(loan)
            assert await store.read(loan) == mail.MayWriteTo() and await store.read({**loan, "loan_id": "two"}) == LISTED
            nobody, one, two = mail.MayWriteTo(), mail.checked_list(False, ["a@b.example"]), mail.checked_list(False, ["c@b.example"])
            # both began with nobody and save at once: one of them is told
            assert sorted(await asyncio.gather(store.save(loan, one, nobody), store.save(loan, two, nobody))) == [False, True]
            kept = await store.read(loan)
            assert kept in (one, two) and not await store.save(loan, LISTED, nobody) and await store.read(loan) == kept
            assert await store.save(loan, kept, nobody) and await store.save(loan, LISTED, kept) and await store.read(loan) == LISTED
        finally:
            async with pool.acquire() as connection:
                await connection.execute(f"DROP SCHEMA IF EXISTS {store._schema} CASCADE")
            await pool.close()
    asyncio.run(body())
