# SPDX-License-Identifier: MIT
# Copyright (c) 2026 Elena Viter

"""Files a call is about, although its tool takes none: whoever is asked opens them, and they never go out with the call."""

import base64
import hashlib
import uuid

import pytest

from hub_services import hub_service
from test_always_at_an_added_service import TOOL
from test_call_permit import ASK, Machine, opened, reason
from test_project_servers import go
from test_waiting_calls_entrypoint import surface_module

beside, staged, waiting, uploads = (hub_service(name) for name in ("files_beside", "staged_files", "waiting_calls", "upload_act_store"))
REFUSED = hub_service("project_account_use").ProjectAccountRefused
PLAN, OTHER = b"the plan everybody looks at", b"another plan of the same day"
WORDS = {"text": "hello"}


def named(data=PLAN, name="plan.png", **more):
    return {"filename": name, "size": len(data), "sha256": hashlib.sha256(data).hexdigest(), "type": "image/png", **more}


class Slots:
    """``PostgresUploadActs``' places in memory; its own statements are tried in ``test_files_beside_postgres``."""

    def __init__(self):
        self.rows = []

    @staticmethod
    def whose(id, loan, access_id, client_id):
        return uploads._slot_scope(loan, id), loan["loan_id"], loan["lender_subject"], access_id, client_id

    async def slot(self, *, id, staged_ref, loan, access_id, client_id):
        self.rows.append({"staged_ref": staged_ref, "filled": False, "whose": self.whose(id, loan, access_id, client_id)})

    async def place(self, *, id, loan, access_id, client_id):
        return next((row for row in reversed(self.rows) if row["whose"] == self.whose(id, loan, access_id, client_id)), None)

    async def copies(self, *, access_id):
        return sum(row["whose"][3] == access_id for row in self.rows)

    async def owns_places(self, *, refs, id, loan, access_id, client_id, keep):
        return all(any(row["staged_ref"] == ref and row["filled"] and row["whose"] == self.whose(id, loan, access_id, client_id)
                       for row in self.rows) for ref in refs)


class Agent(Machine):
    """An agent whose service takes the id of an uploaded file, and never the file."""

    def __init__(self, folder):
        super().__init__(folder)
        self.slots, self.store, self.scanned, self.virus, self.record = Slots(), {}, [], False, []
        self.staged = staged.StagedFiles(load=self.load, delete=self.delete)
        self.beside = beside.FilesBeside(files=self, slots=self.slots)

    async def write(self, *, files=(), operation, refused="", **given):
        done = await super().write(operation=operation, refused=refused, **given)
        self.record.append((operation, refused, list(files)))
        return done

    async def load(self, owner, ref):
        if (owner, ref) not in self.store:
            raise FileNotFoundError(ref)
        return ref.rpartition(":")[2], self.store[owner, ref]

    async def delete(self, owner, ref):
        self.store.pop((owner, ref), None)

    async def slot(self, owner, filename):
        ref = f"staged:{uuid.uuid4().hex}:{filename}"
        return {"staged_ref": ref, "upload_url": f"https://hub.example/up?{ref}", "max_bytes": 25}

    async def again(self, owner, ref):
        return {"staged_ref": ref, "upload_url": f"https://hub.example/up?{ref}", "max_bytes": 25}

    async def scan(self, contents):
        self.scanned.extend(contents)
        if self.virus:
            raise REFUSED("project_call_files_have_a_virus")

    def door(self):
        made = super().door()
        made._staged, made._scan, made._beside, made._upload_slots = self.staged, self.scan, self.beside, self.slots
        return made

    def put(self, urls, *contents, owner="ana"):
        """What pb does with the addresses."""
        for url, data in zip(urls, contents, strict=True):
            ref = url.partition("?")[2]
            next(row for row in self.slots.rows if row["staged_ref"] == ref)["filled"] = True
            self.store[owner, ref] = data

    async def tries(self, tool, files, *, waiting_id="", words=WORDS, permit=True):
        """One request, as the machine's program sends it: for a permit, or for a call this server makes."""
        binding = await self.binding()
        binding.gateway.keep(keeps=True, candidate="" if waiting_id else f"w_{uuid.uuid4().hex}", waiting_id=waiting_id,
                             **({"beside": files} if files is not None else {}))
        said = {"tool_name": ASK, "arguments": {"name": tool.name, "call": "c" * 20, "arguments": words}} if permit else {
            "tool_name": tool.name, "arguments": words}
        return (await binding.gateway.call_tool(binding.caller, **said, invocation_id=uuid.uuid4().hex)).result

    async def question(self, tool, files, *contents, **more):
        """Both requests, up to the question."""
        first = await self.tries(tool, files, **more)
        assert reason(first) == "file_copy_needed", first.structured_content
        assert first.structured_content["max_bytes"] == 25
        self.put(first.structured_content["upload_urls"], *contents)
        second = await self.tries(tool, files, **more)
        assert reason(second) == "project_waits_for_owner", second.structured_content
        return second.structured_content["waiting"]["id"]

    def for_owner(self):
        async def nobody(*_):
            return []

        return waiting.WaitingCallsForPeople(calls=self.waiting, secret=self.secret, tell=self.hear, outside=nobody, limited=nobody,
                                             staged=self.staged)

    async def look(self, name, words=WORDS):
        self.waiting.mails = self.no_mails
        return await self.for_owner().look(owner="ana", name=name, arguments=words)

    async def no_mails(self, _owner):
        return {}


@pytest.fixture
def world(tmp_path):
    return Agent(tmp_path)


by_both = pytest.mark.parametrize("permit", [True, False], ids=["the machine calls", "this server calls"])


@by_both
def test_whoever_is_asked_opens_the_file_and_the_yes_lets_only_the_call_go(world, permit):
    async def body():
        world.all_calls_from_here = not permit
        tool, files = await world.ready(always=()), [named(sent_to="files.example.com"), named(OTHER, "b.png")]
        name = await world.question(tool, files, PLAN, OTHER, permit=permit)
        assert world.scanned == [PLAN, OTHER] and world.server.seen == []
        seen = await world.look(name)
        assert [{key: one[key] for key in one if key != "staged_ref"} for one in seen["files_beside"]] == [
            {key: one[key] for key in one if key != "type"} for one in files]
        for one, data in zip(seen["files_beside"], (PLAN, OTHER), strict=True):
            got = await world.for_owner().file(owner="ana", name=name, mark=seen["mark"], staged_ref=one["staged_ref"])
            assert base64.b64decode(got["content_base64"]) == data
        said = await world.for_owner().answer(owner="ana", name=name, answer="approve", mark=seen["mark"], arguments=WORDS)
        assert said["state"] == "approved"
        done = await world.tries(tool, files, waiting_id=name, permit=permit)
        assert not done.is_error, done.structured_content
        if permit:
            inside = opened(world.key, done.structured_content["permit"])
            assert inside["arguments"] == WORDS and "plan.png" not in str(inside)
            await world.report(id=inside["id"], report=inside["report"], became="done")
        else:
            assert len(world.server.seen) == 1 and "plan.png" not in str(world.server.seen)
        assert world.waiting.rows[name]["state"] == "sent" and world.store == {}, "nobody needs the copies any more"
    go(body())


@by_both
def test_always_wants_no_copy(world, permit):
    async def body():
        world.all_calls_from_here = not permit
        tool = await world.ready()
        done = await world.tries(tool, [named()], permit=permit)
        assert not done.is_error, done.structured_content
        assert world.slots.rows == [] and world.scanned == [] and world.waiting.rows == {}
    go(body())


@pytest.mark.parametrize("other", [[named(OTHER)], [named(sent_to="other.example")], [named(name="b.png")], [], None,
                                   [named(sent_to="files.example.com"), named(OTHER, "b.png")]])
def test_a_yes_counts_for_exactly_these_files_and_where_they_went(world, other):
    async def body():
        tool, files = await world.ready(always=()), [named(sent_to="files.example.com")]
        name = await world.question(tool, files, PLAN)
        world.waiting.rows[name]["state"] = "approved"
        assert reason(await world.tries(tool, other, waiting_id=name)) == "project_waiting_call_over"
        assert reason(await world.tries(tool, files, waiting_id=name, words={"text": "other"})) == "project_waiting_call_over"
        assert not (await world.tries(tool, files, waiting_id=name)).is_error
    go(body())


def test_another_file_or_another_host_is_another_question(world):
    async def body():
        tool = await world.ready(always=())
        first = await world.question(tool, [named()], PLAN)
        assert reason(await world.tries(tool, [named()])) == "project_waits_for_owner" and len(world.waiting.rows) == 1
        again = await world.tries(tool, [named(sent_to="files.example.com")])   # the copy is here, only what is said of it changed
        assert reason(again) == "project_waits_for_owner" and again.structured_content["waiting"]["id"] != first
        await world.question(tool, [named(OTHER)], OTHER)
        assert len(world.waiting.rows) == 3
    go(body())


@pytest.mark.parametrize("came", [OTHER, PLAN + b"!"])
def test_a_copy_that_is_not_the_file_is_refused_and_the_right_one_can_come(world, came):
    async def body():
        tool = await world.ready(always=())
        first = await world.tries(tool, [named()])
        world.put(first.structured_content["upload_urls"], came)
        assert reason(await world.tries(tool, [named()])) == "project_call_files_are_others"
        assert world.store == {} and world.waiting.rows == {} and world.scanned == []
        await world.question(tool, [named()], PLAN)
    go(body())


def test_a_copy_with_a_virus_is_shown_to_nobody(world):
    async def body():
        tool, world.virus = await world.ready(always=()), True
        first = await world.tries(tool, [named()])
        world.put(first.structured_content["upload_urls"], PLAN)
        assert reason(await world.tries(tool, [named()])) == "project_call_files_have_a_virus" and world.waiting.rows == {}
    go(body())


def test_asked_again_before_anything_came_the_same_place_is_named(world):
    async def body():
        tool = await world.ready(always=())
        urls = [(await world.tries(tool, [named(), named(OTHER, "b.png")])).structured_content["upload_urls"] for _ in range(3)]
        assert urls[0] == urls[1] == urls[2] and len(world.slots.rows) == 2
        assert world.rows == [], "nothing was decided, so the record says of no refusal"
    go(body())


def test_no_yes_to_a_file_that_is_gone_and_a_no_deletes_the_copy(world):
    async def body():
        tool = await world.ready(always=())
        name = await world.question(tool, [named()], PLAN)
        mark, held = (await world.look(name))["mark"], dict(world.store)
        world.store.clear()
        with pytest.raises(REFUSED, match="waiting_call_file_gone"):
            await world.for_owner().answer(owner="ana", name=name, answer="approve", mark=mark, arguments=WORDS)
        world.store.update(held)
        assert (await world.for_owner().answer(owner="ana", name=name, answer="deny", mark=mark, arguments=WORDS))["state"] == "denied"
        assert world.store == {}
    go(body())


def test_a_program_that_names_no_file_asks_as_before(world):
    async def body():
        tool = await world.ready(always=())
        asked = await world.tries(tool, None)
        assert reason(asked) == "project_waits_for_owner" and world.slots.rows == []
        row = world.waiting.rows[asked.structured_content["waiting"]["id"]]
        assert row["checksum"] == waiting.checksum(await world.secret(), arguments=WORDS,
                                                   **{key: row[key] for key in ("loan_id", "incarnation", "tool", "digest")})
        assert "files_beside" not in await world.look(row["id"])
    go(body())


@pytest.mark.parametrize("wrong", ["plan.png", ["plan.png"], {"filename": "plan.png"}, [named(name="../plan.png")], [{**named(), "size": "9"}],
                                   [{**named(), "size": 0}], [{**named(), "sha256": "x"}], [named(sent_to="https://files.example.com/a")],
                                   [named(sent_to=7)], [named()] * 11, [{**named(), "size": 26 * 1024 * 1024}]])
def test_what_is_no_file_is_refused_before_anybody_is_asked(world, wrong):
    async def body():
        assert reason(await world.tries(await world.ready(always=()), wrong)) == "project_call_files_can_not_be_shown"
        assert world.slots.rows == [] and world.waiting.rows == {}
    go(body())


def test_the_files_come_as_the_program_wrote_them_beside_the_call():
    read = surface_module()._kept_call
    said = read({"params": {"_meta": {"connection_hub/keeps_waiting": True, "connection_hub/shown_files": [named()]}}})
    assert said["beside"] == [named()] and said["keeps"] is True
    assert "beside" not in read({"params": {"_meta": {"connection_hub/keeps_waiting": True}}}), "an older program says nothing of files"


ONCE_SENT = [{**{name: value for name, value in named().items() if name != "type"}, "sent_to": "files.example.com"}]


@by_both
@pytest.mark.parametrize("always", [True, False])
def test_the_record_names_the_files_of_a_call_that_goes_out(world, permit, always):
    async def body():
        world.all_calls_from_here = not permit
        tool, files = await world.ready(always=(TOOL,) if always else ()), [named(sent_to="files.example.com")]
        name = "" if always else await world.question(tool, files, PLAN, permit=permit)
        if name:
            assert world.record == [(TOOL, "project_waits_for_owner", [])], "nothing went out yet"
            world.waiting.rows[name]["state"] = "approved"
        assert not (await world.tries(tool, files, waiting_id=name, permit=permit)).is_error
        assert world.record[-1] == (TOOL, "", ONCE_SENT)
        await world.tries(tool, None, permit=permit)
        assert world.record[-1][2] == [], "a program that names none has none in its line"
    go(body())


def test_an_agent_puts_up_so_many_copies_a_day_and_what_waits_goes_on(world):
    async def body():
        world.beside = beside.FilesBeside(files=world, slots=world.slots, a_day=2)
        tool = await world.ready(always=())
        name = await world.question(tool, [named(), named(OTHER, "b.png")], PLAN, OTHER)
        assert reason(await world.tries(tool, [named(b"a third")])) == "project_too_many_file_copies" and len(world.slots.rows) == 2
        again = await world.tries(tool, [named(), named(OTHER, "b.png")])
        assert reason(again) == "project_waits_for_owner" and again.structured_content["waiting"]["id"] == name
        world.waiting.rows[name]["state"] = "approved"
        assert not (await world.tries(tool, [named(), named(OTHER, "b.png")], waiting_id=name)).is_error
        assert reason(await world.tries(tool, None)) == "project_waits_for_owner", "a call without a file isn't held up"
    go(body())


@pytest.mark.parametrize("said, holds", [({"file_copies_a_day": 7}, 7), ({}, 200), ({"file_copies_a_day": 0}, 200), ({"file_copies_a_day": "9"}, 200)])
def test_how_many_copies_is_a_setting(said, holds):
    read = hub_service("project_servers").ProjectServersConfig.read
    assert read({"project_servers": {"limits": said}}).file_copies_a_day == holds
