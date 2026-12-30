# SPDX-License-Identifier: MIT
# Copyright (c) 2026 Elena Viter

"""A message that only names its files: they lie in the platform's store, and what goes out is what its owner opened."""

import asyncio
import base64
import hashlib
import json
import time
from dataclasses import replace

import pytest

from hub_services import hub_service
from test_always_for_sending import Ticked
from test_files_in_a_mail import PLAN, PNG, Mail, REFUSED, each, hub_surface, one_account, waiting
from test_project_mail_recipients import go
from test_project_servers import CHOIR, LIBRARY

staged, shown, servers, platform = (hub_service(name) for name in ("staged_files", "shown_whole", "platform_servers", "platform_loans"))
file_scan, server_tools = (hub_service(name) for name in ("file_scan", "project_server_tools"))
slot_store = hub_service("upload_act_store")
GONE = "waiting_call_file_gone"
PLACE_REF = "staged:" + "a" * 32 + ":plan.png"
LETTER = {"text": "ana@example.com"}


class Store:
    """The platform's store: each file belongs to one person."""

    def __init__(self):
        self.held, self.names, self.away, self.on_delete, self.kept, self.lost = {}, {}, False, None, [], None
        self.loads = []

    async def load(self, owner, ref):
        self.loads.append((owner, ref))
        if self.away:
            raise ConnectionError("store.example")
        if (owner, ref) not in self.held:
            raise FileNotFoundError(ref)
        return self.names.get(ref, "plan.png"), self.held[owner, ref]

    async def keep(self, owner, ref):
        if self.lost:
            raise self.lost
        self.kept.append((owner, ref))

    async def delete(self, owner, ref):
        if self.on_delete:
            self.on_delete()
        self.held.pop((owner, ref), None)


class Slots:
    def __init__(self):
        self.rows = {}

    @staticmethod
    def scope(loan, access_id, client_id):
        return (loan["loan_id"], loan["lender_subject"], access_id, client_id, slot_store._slot_scope(loan, None))

    async def slot(self, *, id, staged_ref, loan, access_id, client_id):
        assert id is None and staged_ref not in self.rows
        self.rows[staged_ref] = self.scope(loan, access_id, client_id)

    async def owns_places(self, *, refs, loan, access_id, client_id, keep):
        return all(self.rows.get(ref) == self.scope(loan, access_id, client_id) for ref in refs)


def place_answer(ref):
    return {"ok": True, "ret": {"extra": {"staged_ref": ref, "upload_url": "https://files.example/upload"}}}


class Upload(Mail):
    def __init__(self, folder):
        super().__init__(folder)
        needs, look = self.entry.needs, next(one for one in self.entry.tools if one.name == "look")
        self.entry = replace(self.entry, tools=(*self.entry.tools, replace(look, name="place", descriptor_digest="a" * 64)),
                             needs={**needs, "place": platform.ToolNeeds(("kites:write",), ("sky:write",), place=True)})
        self.store, self.slots = Store(), Slots()
        self.staged = staged.StagedFiles(load=self.store.load, delete=self.store.delete, keep=self.store.keep)

    async def send(self, url, access, name, arguments):
        reply = await super().send(url, access, name, arguments)
        if name == "place":
            return {"content": [{"type": "text", "text": json.dumps(place_answer(PLACE_REF))}]}
        return reply

    async def scan(self, held):
        self.scanned.append(held)
        if self.found:
            raise REFUSED(self.found)

    def door(self):
        made = super().door()
        made._staged, made._upload_slots = self.staged, self.slots
        return made

    def for_owner(self):
        made = super().for_owner()
        made._staged = self.staged
        return made

    def lay(self, ref="staged:one", data=PNG, name="plan.png", owner="ana", *, record=True):
        self.store.held[owner, ref] = data
        self.store.names[ref] = name
        if record:
            [loan] = [row for row in self.records.rows.values() if row["project_ref"] == self.project and row["ended_at"] is None]
            card = self.card()
            self.slots.rows[ref] = self.slots.scope(loan, card.access_id, card.client_id)
        return {"staged_ref": ref, "filename": name, "size": len(data), "sha256": hashlib.sha256(data).hexdigest()}

    async def asks(self, *files):
        said = (await self.try_it(**LETTER, already=list(files))).structured_content
        assert said["reason"] == "project_waits_for_owner", said
        return said["waiting"]["id"]

    async def answer(self, name, *files, answer="approve"):
        asked = {**LETTER, "already": list(files)}
        mark = (await self.for_owner().look(owner="ana", name=name, arguments=asked))["mark"]
        return await self.for_owner().answer(owner="ana", name=name, answer=answer, mark=mark, arguments=asked)


@pytest.fixture
def world(tmp_path, monkeypatch):
    monkeypatch.setattr(each, "A_SHARED_ACCOUNT_SENDS", True)
    return Upload(tmp_path)


def tried(body):
    """With a mailbox that is lent and may write to one address."""
    def test(world):
        async def all_of_it():
            await world.allow(await world.lend_kite(), recipients=["ana@example.com"])
            await body(world)
        go(all_of_it())
    test.__doc__ = body.__doc__
    return test


@tried
async def test_a_file_is_looked_through_opened_and_sent_as_named(world):
    filename = "Öffnungszeiten (neu).txt"
    data = b"New opening hours.\r\n"
    one = world.lay(name=filename, data=data)
    name = await world.asks(one)
    assert world.scanned == [[data]] and world.sent == []
    seen = await world.for_owner().look(owner="ana", name=name, arguments={**LETTER, "already": [one]})
    assert seen["same"] and seen["shown_files"] == ["already"]
    assert staged.of_row(world.waiting.rows[name]) == [one]
    opened = await world.for_owner().file(owner="ana", name=name, mark=seen["mark"], staged_ref=one["staged_ref"])
    assert base64.b64decode(opened.pop("content_base64")) == data
    assert opened == {"ok": True, "filename": filename, "size": len(data), "sha256": one["sha256"]}
    assert (await world.answer(name, one))["state"] == "approved"
    assert not (await world.try_it(waiting_id=name, **LETTER, already=[one])).is_error
    assert world.sent[-1][3]["already"] == [one] and world.store.held == {}, "nothing stays behind"


@tried
async def test_only_its_owner_opens_it_with_the_mark_and_only_a_file_of_this_call(world):
    one, other = world.lay(), world.lay("staged:other", b"other")
    name = await world.asks(one)
    mark = world.waiting.rows[name]["checksum"]
    ask = world.for_owner().file
    for wrong in ({"mark": "x"}, {"mark": None}, {"staged_ref": other["staged_ref"]}, {"staged_ref": None}):
        with pytest.raises(REFUSED, match=GONE):
            await ask(**{"owner": "ana", "name": name, "mark": mark, "staged_ref": one["staged_ref"], **wrong})
    with pytest.raises(REFUSED):
        await ask(owner="ben", name=name, mark=mark, staged_ref=one["staged_ref"])
    await world.answer(name, one)
    with pytest.raises(REFUSED, match="project_waiting_call_over"):
        await ask(owner="ana", name=name, mark=mark, staged_ref=one["staged_ref"])


def test_on_always_a_named_file_goes_as_it_was_laid_down_and_nothing_stays_behind(world, monkeypatch):
    async def body():
        await world.allow(await world.lend_kite(), recipients=["ana@example.com"])

        async def takes(*_, **_whose):
            return None
        monkeypatch.setattr(one_account.use, "must_ask", lambda *_, **__: False)
        monkeypatch.setattr(platform.PlatformLoans, "takes_an_unasked_place", takes)
        one = world.lay()
        assert not (await world.try_it(**LETTER, already=[one])).is_error
        assert world.sent[-1][3]["already"] == [one] and world.scanned == [[PNG]] and world.store.held == {}
        assert world.waiting.rows == {}, "nobody was asked"
        other, gone = world.lay(), {**one, "staged_ref": "staged:gone"}
        world.store.held["ana", other["staged_ref"]] = b"changed since"
        foreign = world.lay("staged:ben", owner="ben")
        for wrong, reason in ((other, "project_call_files_are_others"), (gone, GONE), (foreign, GONE)):
            assert (await world.try_it(**LETTER, already=[wrong])).structured_content["reason"] == reason
        for world.found in ("project_call_files_not_clean", "project_call_files_not_checked"):
            assert (await world.try_it(**LETTER, already=[world.lay()])).structured_content["reason"] == world.found
        world.found = None
        assert (await world.try_it(text="x@evil.example", already=[world.lay()])).structured_content["reason"] == "project_mail_recipient_not_allowed"
        assert len(world.sent) == 1 and world.waiting.rows == {}
    go(body())


@tried
async def test_a_file_exchanged_after_the_yes_does_not_leave(world):
    one = world.lay()
    name = await world.asks(one)
    await world.answer(name, one)
    for data in (PNG[:-1] + b"x", PNG + b"x"):
        world.lay(data=data)
        said = (await world.try_it(waiting_id=name, **LETTER, already=[one])).structured_content
        assert said["reason"] == "project_call_files_are_others" and world.sent == []


@tried
async def test_a_file_that_is_gone_gets_no_yes_and_may_come_again(world):
    one = world.lay()
    name = await world.asks(one)
    world.store.held.clear()
    with pytest.raises(REFUSED, match=GONE):
        await world.answer(name, one)
    assert world.waiting.rows[name]["state"] == "waiting"
    stopped = []

    async def stop(_name, *, owner):
        stopped.append(owner)
        return world.waiting.rows[_name]
    world.waiting.stop_waiting = stop
    assert (await world.answer(name, one, answer="deny"))["state"] == "over" and stopped == ["ana"], "no no is kept"


@tried
async def test_a_yes_after_which_the_file_went_sends_nothing(world):
    one = world.lay()
    name = await world.asks(one)
    await world.answer(name, one)
    world.store.held.clear()
    said = (await world.try_it(waiting_id=name, **LETTER, already=[one])).structured_content
    assert said["reason"] == GONE and "Upload the file again for this project and account" in said["message"] and world.sent == []


@tried
async def test_the_same_file_laid_down_again_is_the_same_question(world):
    one = world.lay()
    name = await world.asks(one)
    del world.store.held["ana", "staged:one"]
    again = world.lay("staged:two")
    assert await world.asks(again) == name
    mark = world.waiting.rows[name]["checksum"]
    assert (await world.for_owner().file(owner="ana", name=name, mark=mark, staged_ref="staged:two"))["ok"]
    assert (await world.answer(name, again))["state"] == "approved"
    assert not (await world.try_it(waiting_id=name, **LETTER, already=[again])).is_error


@tried
async def test_a_no_deletes_the_file(world):
    one = world.lay()
    assert (await world.answer(await world.asks(one), one, answer="deny"))["state"] == "denied" and world.store.held == {}


@tried
async def test_nobody_is_asked_about_a_file_that_is_not_there_or_is_anothers(world):
    one = world.lay(owner="ben")
    say = lambda *files: world.try_it(**LETTER, already=list(files))
    assert (await say(one)).structured_content["reason"] == GONE
    one = world.lay()
    assert (await say({**one, "size": one["size"] + 1})).structured_content["reason"] == "project_call_files_are_others"
    world.store.away = True
    assert (await say(one)).structured_content["reason"] == "project_waiting_unavailable", "it may still be there"
    world.store.away, world.found = False, "project_call_files_have_a_virus"
    assert (await say(one)).structured_content["reason"] == "project_call_files_have_a_virus"
    assert world.waiting.rows == {} and world.sent == [] and world.news == []


@pytest.mark.parametrize("change", [
    {"filename": "../plan.png"}, {"filename": ""}, {"filename": "plan\u202egnp.exe"}, {"size": 0}, {"size": True}, {"size": "3"}, {"sha256": "A" * 64},
    {"sha256": "a" * 63}, {"staged_ref": ""}, {"staged_ref": 1}, {"mime_type": "image/png"}, {"size": shown.MOST_NAMED_BYTES + 1}])
def test_a_file_is_named_in_one_form_only(change):
    one = {"staged_ref": "staged:one", "filename": "plan.png", "size": 3, "sha256": "a" * 64}
    assert shown.named_files([one]) == [one]
    with pytest.raises(REFUSED):
        shown.named_files([{**one, **change}])
    for wrong in ([one, one], [], [{**one, "staged_ref": f"staged:{n}"} for n in range(shown.MOST_FILES + 1)], [{k: v for k, v in one.items() if k != "size"}]):
        with pytest.raises(REFUSED):
            shown.named_files(wrong)


def test_a_place_is_open_only_where_a_file_may_go_and_asks_nobody(world):
    async def body():
        loan = await world.allow(await world.lend_kite(), recipients=["ana@example.com"])
        listed = (await world.listed())[1]["place"]
        assert listed.to_mcp_dict()["_meta"]["connection_hub"]["place_for_files"] is True
        assert hub_surface._bound_tool(tool=listed, gateway=None, caller=None, invocation_id="i").meta["connection_hub"]["place_for_files"] is True
        assert not (await world.call(listed, text="plan.png")).is_error and world.waiting.rows == {}
        assert world.sent[-1][2] == "place" and world.sent[-1][3] == {"text": "plan.png", "account_id": "acc-1"}, "of the account the mail goes from"
        assert "place" not in world.records.rows[loan["loan_id"]]["tools"], "nobody ticked it"
        world.files = False   # the project's yes is from before the tool took files
        assert "place" not in (await world.listed())[1]
        with pytest.raises(Exception):
            await world.call(listed, text="plan.png")
        assert len(world.sent) == 1
        world.files, world.ceiling = True, {"look"}   # the project may not send
        assert "place" not in (await world.listed())[1]
    go(body())


@pytest.mark.parametrize("change", ["none", "project", "account", "incarnation", "legacy"])
def test_a_staged_place_is_used_only_by_its_current_loan(world, change):
    async def body():
        loan = await world.allow(await world.lend_kite(), recipients=["ana@example.com"])
        if change != "legacy":
            place = (await world.listed())[1]["place"]
            assert not (await world.call(place, text="plan.png")).is_error
            assert PLACE_REF in world.slots.rows
        one = world.lay(PLACE_REF, record=False)
        world.sent.clear()

        if change == "project":
            world.project = CHOIR
            await world.allow(await world.lend_kite(project=CHOIR), recipients=["ana@example.com"])
        elif change in ("account", "incarnation"):
            world.entry = replace(
                world.entry,
                **({"connector_id": world.entry.connector_id + "-second", "account_id": "acc-2"} if change == "account"
                   else {"incarnation": "signed-in-again"}),
            )
            renewed = await world.allow(await world.lend_kite(), recipients=["ana@example.com"])
            assert (renewed["loan_id"] == loan["loan_id"]) is (change == "incarnation")

        words = {**LETTER, "already": [one]}
        if change == "none":
            assert not (await world.approved(**words)).is_error
            assert [name for _, _, name, _ in world.sent] == ["fly"]
        else:
            said = (await world.try_it(**words)).structured_content
            assert said["reason"] == GONE and "Upload the file again" in said["message"]
            assert not world.store.loads and not world.scanned and not world.waiting.rows and not world.sent
            assert ("ana", PLACE_REF) in world.store.held
    go(body())


def test_the_card_holds_the_place_and_is_not_made_anew_at_each_call(world):
    async def body():
        await world.allow(await world.lend_kite(), recipients=["ana@example.com"])
        for files in (True, True, False, True):
            world.slots.rows.clear()   # each provider response would mint a different ref
            world.files = files
            place = (await world.listed())[1].get("place")
            assert (place is not None) == files
            if place:
                assert not (await world.call(place, text="plan.png")).is_error
            assert not (await world.approved(**LETTER)).is_error
        assert [asked["resource_operations"] for _, asked in world.cards.made] == [{one_account.SERVER: ["fly", "look", "place"]}]
        world.cards.cards.clear()   # its time is over
        world.files = False
        listed = (await world.listed())[1]
        with pytest.raises(Exception):
            await world.call(place, text="plan.png")
        assert "place" not in listed
    go(body())


def test_a_service_has_its_place_beside_the_tool_that_takes_files():
    access = {"grants": ["mail:send"], "group": "mail"}
    door = servers.Door
    send = {**access, "sends": True, "recipients": ["to"], "not_given": ["files"], "shown_files": ["files"],
            "accounts": [{"provider_id": "google", "claims": ["gmail:send"]}]}
    place = {**access, "accounts": [], "place_for_files": True}
    made = object.__new__(door)
    object.__setattr__(made, "tools", {"send": send, "place": place})
    assert servers.needs_of(made, "place").place
    for more in ({"sends": True}, {"others_text": True}, {"not_given": ["x"]}, {"place_for_files": "yes"}):
        object.__setattr__(made, "tools", {"place": {**place, **more}})
        assert servers.needs_of(made, "place") is None


@tried
async def test_a_file_goes_under_no_other_name_than_it_was_laid_down_with(world):
    one = world.lay()
    said = (await world.try_it(**LETTER, already=[{**one, "filename": "invoice.png"}])).structured_content
    assert said["reason"] == "project_call_files_are_others" and world.sent == [] and world.scanned == []


@tried
async def test_what_became_of_the_call_is_written_down_before_its_files_go(world):
    one = world.lay()
    name = await world.asks(one)
    await world.answer(name, one)
    seen = []
    world.store.on_delete = lambda: seen.append(world.waiting.rows[name]["state"])
    assert not (await world.try_it(waiting_id=name, **LETTER, already=[one])).is_error
    assert seen == ["sent"] and world.store.held == {}


@pytest.mark.parametrize("grants, stands", [([], True), (["mail:send"], True), (["mail:send", "mail:read"], True), (["files:write"], False),
                                            (["mail:send", "files:write"], False)])
def test_a_place_brings_no_right_that_the_tool_with_files_lacks(grants, stands):
    access = {"group": "mail", "accounts": [{"provider_id": "google", "claims": ["gmail:send"]}]}
    made = servers.Door("mail", "Mail", {
        "send": {**access, "grants": ["mail:send", "mail:read"], "sends": True, "recipients": ["to"], "not_given": ["files"], "shown_files": ["files"]},
        "place": {"grants": grants, "group": "mail", "accounts": [], "place_for_files": True}}, {})
    kinds = object.__new__(servers.PlatformServers)._kinds(made)
    assert [("place" in kind) for kind in kinds.values()] == [stands]


@tried
async def test_a_file_stays_as_long_as_the_question_and_only_a_question_keeps_it(world):
    one = world.lay()
    name = await world.asks(one)
    assert world.store.kept == [("ana", one["staged_ref"])], "in the name of the account's owner"
    await world.answer(name, one)
    assert not (await world.try_it(waiting_id=name, **LETTER, already=[one])).is_error
    assert len(world.store.kept) == 1, "the call that goes out keeps nothing"


@pytest.mark.parametrize("lost, reason", [(FileNotFoundError("x"), GONE), (ConnectionError("x"), "project_waiting_unavailable")])
def test_nobody_is_asked_about_a_file_that_cannot_be_kept(world, lost, reason):
    async def body():
        await world.allow(await world.lend_kite(), recipients=["ana@example.com"])
        one, world.store.lost = world.lay(), lost
        said = (await world.try_it(**LETTER, already=[one])).structured_content
        assert said["reason"] == reason and not world.waiting.rows and world.sent == []
    go(body())


@tried
async def test_a_platform_that_keeps_nothing_longer_asks_as_before(world):
    world.staged._keep = None
    assert await world.asks(world.lay()) and world.store.kept == []


class AccountUpload(Upload, Ticked):
    """An account whose tool "fly" puts a file into it."""

    def __init__(self, folder):
        super().__init__(folder)
        need = replace(self.entry.needs["fly"], uploads=True, sends=False, recipients=())
        self.entry = replace(self.entry, needs={**self.entry.needs, "fly": need})

    async def lend_upload(self, always):
        wanted = {one.name: one.descriptor_digest for one in self.entry.tools if one.name == "fly"}
        await self.people.open(owner="ana", session="s", project_ref=LIBRARY,
                               connector_id=self.entry.connector_id, tools=wanted, always=always)
        [loan_id] = (await self.yes())["loans"]
        return self.records.rows[loan_id]


def test_an_account_upload_uses_the_current_tick_and_scans_before_dispatch(tmp_path):
    async def body():
        world = AccountUpload(tmp_path)
        tool = next(one for one in world.entry.tools if one.name == "fly")
        open_loan = world.lend_upload

        world.read = frozenset({each.LETTER})
        world.ticks = {"look": "another-tool"}
        with pytest.raises(REFUSED, match="project_server_always_asks"):
            await open_loan(["fly"])
        loan = await open_loan([])
        world.ticks = {"fly": "t1"}
        # The existing choice for the ordinary write does not become an upload approval.
        loan["ways"] = {"fly": {"digest": tool.descriptor_digest, "always": True, "said": each.CHANGES}}
        one = world.lay()
        assert await world.asks(one)
        assert world.sent == [] and world.scanned == [[PNG]]
        [question] = world.waiting.rows
        assert (await world.answer(question, one))["state"] == "approved"
        assert not (await world.try_it(waiting_id=question, **LETTER, already=[one])).is_error
        assert world.sent[-1][3]["already"] == [one]
        assert not world.store.held
        world.waiting.rows.clear()
        world.sent.clear()

        await open_loan(["fly"])
        one = world.lay()
        world.found = "project_call_files_not_checked"
        assert (await world.try_it(**LETTER, already=[one])).structured_content["reason"] == world.found
        assert world.sent == [] and world.unasked == []
        world.found = None
        assert not (await world.try_it(**LETTER, already=[one])).is_error
        assert world.sent[-1][3]["already"] == [one]
        assert world.scanned == [[PNG], [PNG], [PNG]]
        assert len(world.unasked) == 1 and world.hour.count
        assert not world.waiting.rows and not world.store.held

        asked = await world.try_it(**LETTER, already=PLAN)
        assert asked.structured_content["reason"] == "project_waits_for_owner"
        assert len(world.sent) == 1 and world.scanned[-1] == [PNG]

        world.ticks = {"fly": "t2"}
        assert await world.asks(world.lay())
        assert len(world.sent) == 1

    go(body())


def test_an_upload_asks_again_once_the_projects_tick_is_taken_back(tmp_path):
    async def body():
        world = AccountUpload(tmp_path)
        await world.lend_upload(["fly"])
        assert not (await world.try_it(**LETTER, already=[world.lay()])).is_error
        assert len(world.sent) == 1 and not world.waiting.rows, "with the tick and the owner's choice nobody is asked"
        world.ticks = {}
        assert await world.asks(world.lay())
        world.waiting.rows.clear()
        world.ticks = {"fly": "ticked-again"}   # a new tick doesn't bring the choice back that was made under the old one
        assert await world.asks(world.lay())
        assert len(world.sent) == 1 and len(world.unasked) == 1
    go(body())


@pytest.mark.parametrize("always", [[], ["fly"]])
def test_an_upload_whose_fields_do_not_fit_reaches_nobody_when_it_would_ask(tmp_path, always):
    async def body():
        world = AccountUpload(tmp_path)
        await world.lend_upload(always)
        world.ticks = {}
        refused = await world.try_it(**LETTER, already=[world.lay()], colour="red")
        assert refused.structured_content["reason"] == hub_service("call_fields").WRONG
        assert world.sent == [] and world.scanned == [] and not world.waiting.rows and world.store.held
    go(body())

def test_a_file_call_has_more_time_than_an_ordinary_call(world, monkeypatch):
    async def body():
        await world.allow(await world.lend_kite(), recipients=["ana@example.com"])
        world.seconds = (1, 0.15)
        monkeypatch.setattr(server_tools, "FILE_CALL_SECONDS", 1.0, raising=False)
        monkeypatch.setattr(server_tools, "FILE_CHECK_REPLY_SECONDS", 0.2, raising=False)
        one = world.lay()
        original_send = world.send

        async def slower(*args, **kwargs):
            await asyncio.sleep(0.25)
            return await original_send(*args, **kwargs)

        monkeypatch.setattr(world, "send", slower)
        no_file = await world.try_it("look", text="ana@example.com")
        assert no_file.structured_content["reason"] == "project_server_too_slow"
        name = await world.asks(one)
        assert (await world.answer(name, one))["state"] == "approved"
        assert not (await world.try_it(waiting_id=name, **LETTER, already=[one])).is_error
        assert world.sent[-1][3]["already"] == [one]

    go(body())


@pytest.mark.parametrize("wait_for_slot", [True, False])
def test_one_file_check_deadline_before_the_call_deadline(world, monkeypatch, wait_for_slot):
    async def body():
        await world.allow(await world.lend_kite(), recipients=["ana@example.com"])
        world.seconds = (1, 0.15)
        monkeypatch.setattr(server_tools, "FILE_CALL_SECONDS", 0.75, raising=False)
        monkeypatch.setattr(server_tools, "FILE_CHECK_REPLY_SECONDS", 0.2, raising=False)
        checked = []

        async def word(_self, data):
            checked.append(data)
            await asyncio.sleep(0.35)
            return "stream: OK"

        monkeypatch.setattr(file_scan.Scanner, "_word", word)
        if wait_for_slot:
            monkeypatch.setitem(file_scan._slots, asyncio.get_running_loop(), asyncio.Semaphore(0))
        monkeypatch.setattr(world, "scan", file_scan.Scanner(host="scanner.example.test", timeout_seconds=120))
        one = world.lay(data=b"first")
        two = world.lay("staged:two", data=b"second")

        answer = (await world.try_it(**LETTER, already=[one, two])).structured_content

        assert answer["reason"] == "project_call_files_not_checked" and answer["retryable"]
        assert checked == ([] if wait_for_slot else [b"first", b"second"])
        assert world.waiting.rows == {} and world.sent == []

    go(body())

def test_the_file_check_deadline_includes_reading_from_staging(world, monkeypatch):
    async def body():
        await world.allow(await world.lend_kite(), recipients=["ana@example.com"])
        world.seconds = (1, 0.15)
        monkeypatch.setattr(server_tools, "FILE_CALL_SECONDS", 0.55, raising=False)
        monkeypatch.setattr(server_tools, "FILE_CHECK_REPLY_SECONDS", 0.2, raising=False)

        async def stalled_read(*args):
            await asyncio.Future()

        one = world.lay()
        monkeypatch.setattr(world.staged, "_load", stalled_read)
        answer = (await world.try_it(**LETTER, already=[one])).structured_content

        assert answer["reason"] == "project_server_too_slow"
        assert world.scanned == [] and world.waiting.rows == {} and world.sent == []

    go(body())

@pytest.mark.parametrize("reason", ["missing", "foreign", "different_bytes"])
def test_only_verified_staged_file_input_can_extend_the_call(world, monkeypatch, reason):
    async def body():
        await world.allow(await world.lend_kite(), recipients=["ana@example.com"])
        window = hub_service("waiting_calls").FileCallWindow
        extended = []
        monkeypatch.setattr(window, "extend_for_staged_files", lambda self: extended.append(self))
        one = world.lay(owner="ben" if reason == "foreign" else "ana")
        if reason == "missing":
            world.store.held.clear()
        elif reason == "different_bytes":
            world.store.held["ana", one["staged_ref"]] = b"changed"

        answer = (await world.try_it(**LETTER, already=[one])).structured_content

        assert not extended and world.sent == []
        assert answer["reason"] == (GONE if reason != "different_bytes" else "project_call_files_are_others")

    go(body())


def test_inline_files_keep_the_full_ordinary_scan_window(world, monkeypatch):
    async def body():
        await world.allow(await world.lend_kite(), recipients=["ana@example.com"])
        world.seconds = (1, 0.4)

        async def scan(files):
            assert files == [PNG]
            await asyncio.sleep(0.33)

        monkeypatch.setattr(world, "scan", scan)
        answer = (await world.try_it(**LETTER, already=PLAN)).structured_content

        assert answer["reason"] == "project_waits_for_owner"
        assert not world.sent

    go(body())


@pytest.mark.parametrize("step,state", [("trace", "approved"), ("approval", "failed"), ("card", "failed")])
def test_a_file_is_not_sent_if_dispatch_work_runs_past_the_deadline(world, monkeypatch, step, state):
    async def body():
        await world.allow(await world.lend_kite(), recipients=["ana@example.com"])
        one = world.lay()
        name = await world.asks(one)
        assert (await world.answer(name, one))["state"] == "approved"
        world.seconds = (1, 0.14)
        monkeypatch.setattr(server_tools, "FILE_CALL_SECONDS", 0.28)
        monkeypatch.setattr(server_tools, "FILE_CHECK_REPLY_SECONDS", 0.06)

        def delay(method):
            async def late(*args, **kwargs):
                time.sleep(0.33)
                return await method(*args, **kwargs)
            return late

        if step == "trace":
            monkeypatch.setattr(world, "write", delay(world.write))
        elif step == "approval":
            monkeypatch.setattr(world.waiting, "use", delay(world.waiting.use))
        else:
            make_door = world.door

            def make():
                door = make_door()
                door._platform.cards.access = delay(door._platform.cards.access)
                return door

            monkeypatch.setattr(world, "door", make)

        answer = (await world.try_it(waiting_id=name, **LETTER, already=[one])).structured_content

        assert answer["reason"] == "project_file_call_dispatch_too_late"
        assert world.waiting.rows[name]["state"] == state
        assert world.sent == []

    go(body())


@pytest.mark.parametrize("phase", ["staging", "scanner"])
def test_a_file_check_that_returns_after_cutoff_never_proceeds(world, monkeypatch, phase):
    async def body():
        await world.allow(await world.lend_kite(), recipients=["ana@example.com"])
        one = world.lay()
        world.seconds = (1, 0.4)
        monkeypatch.setattr(server_tools, "FILE_CALL_SECONDS", 0.8)
        monkeypatch.setattr(server_tools, "FILE_CHECK_REPLY_SECONDS", 0.25)
        if phase == "staging":
            async def late(_owner, _files):
                time.sleep(0.43)
                return [PNG]

            monkeypatch.setattr(world.staged, "read", late)
        else:
            async def late(_files):
                time.sleep(0.58)

            monkeypatch.setattr(world, "scan", late)

        said = (await world.try_it(**LETTER, already=[one])).structured_content

        assert said["reason"] == "project_call_files_not_checked" and said["retryable"]
        assert not world.waiting.rows and not world.sent

    go(body())


def test_a_third_file_call_times_out_waiting_for_both_busy_scanner_slots(world, monkeypatch):
    async def body():
        await world.allow(await world.lend_kite(), recipients=["ana@example.com"])
        one = world.lay()
        world.seconds = (1, 0.2)
        monkeypatch.setattr(server_tools, "FILE_CALL_SECONDS", 0.6)
        monkeypatch.setattr(server_tools, "FILE_CHECK_REPLY_SECONDS", 0.2)
        occupied, release = asyncio.Event(), asyncio.Event()
        checked = []

        async def word(_self, data):
            checked.append(data)
            if len(checked) == 2:
                occupied.set()
            await release.wait()
            return "stream: OK"

        monkeypatch.setattr(file_scan.Scanner, "_word", word)
        scanner = file_scan.Scanner(host="scanner.example.test", timeout_seconds=5)
        monkeypatch.setattr(world, "scan", scanner)
        jobs = [asyncio.create_task(scanner([value])) for value in (b"one", b"two")]
        try:
            await asyncio.wait_for(occupied.wait(), 2)
            said = (await world.try_it(**LETTER, already=[one])).structured_content
            assert said["reason"] == "project_call_files_not_checked" and said["retryable"]
            assert checked == [b"one", b"two"] and not world.waiting.rows and not world.sent
        finally:
            release.set()
            await asyncio.gather(*jobs)

    go(body())
