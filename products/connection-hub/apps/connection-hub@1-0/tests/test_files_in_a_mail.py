# SPDX-License-Identifier: MIT
# Copyright (c) 2026 Elena Viter

"""Files in a message: its owner opens them before the yes, a virus scanner has seen them before that, and what goes out is
what was shown."""

import asyncio
import base64
import importlib.util
import json
from dataclasses import replace
from pathlib import Path
from types import SimpleNamespace

import pytest
from connection_hub.delegated_credentials.catalog.descriptors import same_server_access, server_tool_digest, yes_to_files

from hub_services import hub_service
from test_project_mail_recipients import Post, one_account
from test_project_servers import go

shown, scan, each, servers = (hub_service(name) for name in ("shown_whole", "file_scan", "each_time", "platform_servers"))
_FOUND = importlib.util.spec_from_file_location("files_in_a_mail_surface", Path(__file__).resolve().parents[1] / "surfaces" / "delegated_gateway.py")
hub_surface = importlib.util.module_from_spec(_FOUND)
_FOUND.loader.exec_module(hub_surface)
waiting = hub_service("waiting_calls")
REFUSED = hub_service("project_account_use").ProjectAccountRefused
PNG = b"\x89PNG\r\n\x1a\n" + b"\0" * 20


def files(*ones):
    return json.dumps([{"filename": name, "content_base64": base64.b64encode(data).decode(), **({"mime_type": kind} if kind else {})}
                       for name, data, kind in ones])


PLAN = files(("plan.png", PNG, "image/png"))


class Mail(Post):
    def __init__(self, folder):
        super().__init__(folder)
        needs = self.entry.needs
        self.entry = replace(self.entry, needs={**needs, "fly": replace(needs["fly"], shown_files=("already",))})
        self.scanned, self.found = [], None

    async def list_tools(self, url, access):
        return self.entry.tools   # a server that says itself what its tools need is asked before a Card is there

    async def scan(self, held):
        assert self.waiting.rows == {} or self.found, "before anybody is asked"
        self.scanned.append(held)
        if self.found:
            raise REFUSED(self.found)

    def door(self):
        made = super().door()
        made._scan = self.scan
        return made


@pytest.fixture
def world(tmp_path, monkeypatch):
    monkeypatch.setattr(each, "A_SHARED_ACCOUNT_SENDS", True)
    return Mail(tmp_path)


def test_a_file_is_scanned_then_shown_and_goes_out_as_it_came(world):
    async def body():
        await world.allow(await world.lend_kite(), recipients=["ana@example.com"])
        listed = (await world.listed())[1]["fly"]
        assert listed.to_mcp_dict()["_meta"]["connection_hub"].get("shown_files") == ["already"]
        bound = hub_surface._bound_tool(tool=listed, gateway=None, caller=None, invocation_id="i")
        assert bound.meta["connection_hub"]["shown_files"] == ["already"], "where the agent's program reads it"
        assert not (await world.approved(text="ana@example.com", already=PLAN)).is_error
        assert world.sent[-1][3]["already"] == PLAN and world.scanned == [[PNG]], "once, before the question"
    go(body())


def test_a_yes_fits_only_this_file(world):
    async def body():
        await world.allow(await world.lend_kite(), recipients=["ana@example.com"])
        name = (await world.try_it(text="ana@example.com", already=PLAN)).structured_content["waiting"]["id"]
        seen = await world.for_owner().look(owner="ana", name=name, arguments={"text": "ana@example.com", "already": PLAN})
        assert seen["shown_files"] == ["already"], "the page opens the field the tool names, whatever its name"
        await world.for_owner().answer(owner="ana", name=name, answer="approve", mark=seen["mark"],
                                       arguments={"text": "ana@example.com", "already": PLAN})
        for other in (files(("plan.png", PNG + b"\0", "image/png")), files(("Plan.png", PNG, "image/png")), None):
            asked = {"text": "ana@example.com", **({"already": other} if other else {})}
            assert (await world.try_it(waiting_id=name, **asked)).is_error and world.sent == []
    go(body())


def test_the_page_hears_which_fields_hold_files_or_that_nobody_said(world, monkeypatch):
    """A list is complete, also an empty one. No list means that nobody said it, never that there is no file."""
    async def body():
        await world.allow(await world.lend_kite(), recipients=["ana@example.com"])
        asked = {"text": "ana@example.com"}

        async def seen():
            name = (await world.try_it(**asked)).structured_content["waiting"]["id"]
            found = await world.for_owner().look(owner="ana", name=name, arguments=asked)
            assert found["same"] is True
            return found
        assert (await seen())["shown_files"] == ["already"], "the field is named, whether this call fills it or not"
        monkeypatch.setitem(world.entry.needs, "fly", replace(world.entry.needs["fly"], shown_files=()))
        assert (await seen())["shown_files"] == []
        ask = world.for_owner

        def of_an_outside_server():
            made = ask()
            made._files = waiting._nobody_says
            return made
        monkeypatch.setattr(world, "for_owner", of_an_outside_server)
        assert "shown_files" not in await seen()
    go(body())


def test_a_yes_that_is_used_up_takes_no_place_and_a_full_hour_uses_it_up(world, monkeypatch):
    """Only what leaves counts among the hour's messages, whatever stops a call before."""
    async def body():
        await world.allow(await world.lend_kite(), recipients=["ana@example.com"])
        asked = {"text": "ana@example.com", "already": PLAN}
        name = (await world.try_it(**asked)).structured_content["waiting"]["id"]
        seen = await world.for_owner().look(owner="ana", name=name, arguments=asked)
        await world.for_owner().answer(owner="ana", name=name, answer="approve", mark=seen["mark"], arguments=asked)
        places, use = [], world.waiting.use

        async def place(_owner, _account, *, only_look=False, **_whose):
            places.append(only_look)
            return 0
        monkeypatch.setattr(world.hour, "one_more", place)

        async def over(*_):
            return None
        world.waiting.use = over
        assert (await world.try_it(waiting_id=name, **asked)).structured_content["reason"] == "project_waiting_call_over"
        assert world.sent == [] and False not in places and places, "it was looked at, and no place was taken"
        world.waiting.use = use

        async def full(_owner, _account, *, only_look=False, **_whose):
            return 0 if only_look else 60
        monkeypatch.setattr(world.hour, "one_more", full)
        assert (await world.try_it(waiting_id=name, **asked)).structured_content["reason"] == "project_mail_limit_reached"
        assert world.sent == [] and world.waiting.rows[name]["state"] == "failed"
    go(body())


def access(**marks):
    return server_tool_digest(name="fly", service_id="kites", grants=["kites:fly"], read_only=False, stricter_way=False, accounts=[],
                              marks={"sends": True, "recipients": ["text"], "not_given": ["already"], **marks})


OLD, NEW = access(), access(shown_files=["already"])


@pytest.mark.parametrize("person, project", [(OLD, True), (NEW, False), (OLD, False)], ids=["person", "project", "both"])
def test_a_yes_from_before_goes_on_for_all_but_files(world, person, project):
    """The tool takes files since today. Nobody loses it, nobody's older yes opens the files, and a new yes does."""
    async def body():
        world.entry = replace(world.entry, said={**world.entry.said, "fly": person})
        loan = await world.allow(await world.lend_kite(), recipients=["ana@example.com"])
        world.entry, world.files = replace(world.entry, said={**world.entry.said, "fly": NEW}), project
        listed = (await world.listed())[1]["fly"]
        assert "already" not in listed.input_schema["properties"] and not listed.shown_files
        asked = await world.try_it(text="ana@example.com", already=PLAN)
        assert asked.structured_content["reason"] == "project_server_files_need_a_yes" and world.scanned == [] == world.sent
        assert not (await world.approved(text="ana@example.com")).is_error and len(world.sent) == 1, "without a file as before"
        [row] = (await world.people.mine(owner="ana", project_ref=loan["project_ref"]))["loans"]
        assert row.get("files_need_yes", []) == (["fly"] if person == OLD else []) and row["changed"] == []
        await world.lend_kite()
        world.files = True
        assert (await world.listed())[1]["fly"].shown_files == ("already",)
    go(body())


def test_the_projects_yes_to_files_is_one_given_with_them():
    entry = SimpleNamespace(resource="kites", said={"fly": NEW})

    def yes(given):
        return servers.allowed_files(SimpleNamespace(accepted_access={"kites": given}), entry, "fly")
    assert yes({"fly": NEW}) and not yes({"fly": OLD}) and not yes({}) and not servers.allowed_files(None, entry, "fly")
    assert same_server_access(OLD, NEW, ["already"]) and not same_server_access(NEW, OLD) and not same_server_access(access(sends=False), NEW, ["already"])
    two = access(shown_files=["already", "other"])
    assert not yes_to_files(NEW, two) and not same_server_access(NEW, two, ["already", "other"]), "a yes opens the fields it was given for"
    assert same_server_access(OLD, two, ["other", "already"]) and not yes_to_files(OLD, two)


def test_a_tool_that_does_not_say_where_its_files_are_is_not_shown(world):
    async def body():
        await world.allow(await world.lend_kite(), recipients=["ana@example.com"])
        asked = {"text": "ana@example.com", "already": PLAN}
        name = (await world.try_it(**asked)).structured_content["waiting"]["id"]
        world.entry = replace(world.entry, needs={})
        with pytest.raises(REFUSED) as refusal:
            await world.for_owner().look(owner="ana", name=name, arguments=asked)
        assert refusal.value.retryable
    go(body())


@pytest.mark.parametrize("found", ["project_call_files_have_a_virus", "project_call_files_not_checked"])
def test_without_a_clean_scan_nobody_is_asked(world, found):
    async def body():
        await world.allow(await world.lend_kite(), recipients=["ana@example.com"])
        world.found = found
        said = await world.try_it(text="ana@example.com", already=PLAN)
        assert said.structured_content["reason"] == found and world.waiting.rows == {} and world.news == [] and world.sent == []
    go(body())


def test_a_door_without_a_scanner_takes_no_file(world, monkeypatch):
    async def body():
        await world.allow(await world.lend_kite(), recipients=["ana@example.com"])
        monkeypatch.setattr(Mail, "scan", staticmethod(scan.Scanner()))
        said = await world.try_it(text="ana@example.com", already=PLAN)
        assert said.structured_content["reason"] == "project_call_files_not_checked" and world.waiting.rows == {}
        assert (await world.try_it(text="ana@example.com")).structured_content["reason"] == "project_waits_for_owner", "a plain one goes on"
    go(body())


def test_only_the_files_may_be_large(world):
    async def body():
        await world.allow(await world.lend_kite(), recipients=["ana@example.com"])
        large = files(("a.bin", b"\1" * 3_000_000, ""))
        assert (await world.try_it(text="ana@example.com", already=large)).structured_content["reason"] == "project_waits_for_owner"
        said = await world.try_it("look", text="ana@example.com" + " " * 300_000)
        assert said.structured_content["reason"] == "project_server_arguments_too_large" and world.sent == []
    go(body())


@pytest.mark.parametrize("held", [
    "x", "{}", "[]", "[1]", files(*[("a.txt", b"a", "")] * 11), files(("a/b.txt", b"a", "")), files(("a\\b.txt", b"a", "")),
    files(("..", b"a", "")), files(("", b"a", "")), files((" a.txt", b"a", "")), files(("a\nb.txt", b"a", "")), files(("a" * 121, b"a", "")),
    files(("a\u202egnp.exe", b"a", "")), files(("a\u200bb.txt", b"a", "")), files(("a.txt", b"a", "text/html; charset=x")),
    files(("a.bin", b"\1" * (shown.MOST_FILE_BYTES + 1), "")),
    files(("a.bin", b"\1" * 3_000_000, ""), ("b.bin", b"\1" * 3_000_000, "")),
    json.dumps([{"filename": "a.txt"}]), json.dumps([{"filename": "a.txt", "content_base64": "YQ"}]),
    json.dumps([{"filename": "a.txt", "content_base64": "Y Q=="}]), json.dumps([{"filename": "a.txt", "content_base64": "YQ==", "url": "x"}]),
    json.dumps([{"filename": "a.txt", "content_base64": 5}]),
    # what its own first bytes say is something else than the agent writes
    files(("a.png", b"MZ\x90", "image/png")), files(("a.pdf", b"\x7fELF", "application/pdf")), files(("a.png", b"%PDF-1.7", "image/png")),
    files(("a.png", b"hello", "image/png")), files(("a.txt", b"\xcf\xfa\xed\xfe", "text/plain"))])
def test_files_a_person_could_not_judge_are_refused(held):
    with pytest.raises(REFUSED, match=f"^{shown.FILES_REASON}$"):
        shown.shown_whole({"files": held}, ("files",))


def test_ordinary_files_are_read_and_the_rest_is_still_looked_at():
    word = files(("Größe.docx", b"PK\x03\x04...", "application/vnd.openxmlformats-officedocument.wordprocessingml.document"),
                 ("a.webp", b"RIFF\0\0\0\0WEBP", "image/webp"), ("run.exe", b"MZ", ""))
    assert len(shown.shown_whole({"files": word, "text": "Hello"}, ("files",))) == 3
    with pytest.raises(REFUSED, match=f"^{shown.REASON}$"):
        shown.shown_whole({"files": word, "text": "a\u202eb"}, ("files",))


@pytest.mark.parametrize("answers, reason", [
    ([b"stream: OK\0"] * 2, None), ([b"stream: OK\0", b"stream: Eicar-Test FOUND\0"], "project_call_files_have_a_virus"),
    ([(b"str", b"eam: OK\0")], None), ([b"stream: OK"], "project_call_files_not_checked"),
    ([(b"stream: OK", b" FOUND\0")], "project_call_files_have_a_virus"), ([b"a" * 9000 + b"\0"], "project_call_files_not_checked"),
    ([b"INSTREAM size limit exceeded. ERROR\0"], "project_call_files_not_checked"), ([b""], "project_call_files_not_checked"),
    (["never"], "project_call_files_not_checked")])
def test_only_the_scanners_plain_ok_lets_files_through(answers, reason):
    async def body():
        got, left = [], list(answers)

        async def clamd(reader, writer):
            assert await reader.readexactly(10) == b"zINSTREAM\0"
            data = b""
            while size := int.from_bytes(await reader.readexactly(4), "big"):
                data += await reader.readexactly(size)
            got.append(data)
            answer = left.pop(0)
            if answer == "never":
                await asyncio.sleep(1)
            else:
                for part in answer if isinstance(answer, tuple) else (answer,):
                    writer.write(part)
                    await writer.drain()
                    await asyncio.sleep(0.02)
            writer.close()
        server = await asyncio.start_server(clamd, "127.0.0.1", 0)
        ask = scan.Scanner.read({"host": "127.0.0.1", "port": server.sockets[0].getsockname()[1], "timeout_seconds": 0.5})
        held = [b"a" * 200_000, b"b"][:max(1, len(answers))]
        try:
            await ask(held)
            assert reason is None and got == held
        except REFUSED as refusal:
            assert refusal.reason == reason
        server.close()
    asyncio.run(body())


@pytest.mark.parametrize("setting", [None, "clamav", {}, {"host": ""}, {"host": "x", "port": "y"}, {"host": "x", "timeout_seconds": 0.0001 - 1}])
def test_a_setting_nobody_can_use_lets_no_file_through(setting):
    with pytest.raises(REFUSED, match="not_checked"):
        asyncio.run(scan.Scanner.read(setting)([b"a"]))
