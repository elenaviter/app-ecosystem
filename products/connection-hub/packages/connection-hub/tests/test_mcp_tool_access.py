# SPDX-License-Identifier: MIT
# Copyright (c) 2026 Elena Viter

"""What a server says about a tool's access: written and read in one form."""

from __future__ import annotations

from types import SimpleNamespace

import pytest

from connection_hub.mcp_tool_access import (
    TOOL_ACCESS_META_KEY,
    read_tool_access,
    tool_access_meta,
)

NOTES = {"provider_id": "notes", "claims": ["notes:read", "notes:write"]}


def _said(**changed):
    said = {"service": {"id": "notes", "label": "Notes"}, "grants": ["notes:write"], "accounts": [NOTES], "stricter_way": False}
    return {"name": "notes_add", "_meta": {TOOL_ACCESS_META_KEY: {**said, **changed}}}


def test_what_is_written_is_read_back():
    group = {"any_of": [NOTES, {"provider_id": "paper", "claims": ["paper:read"], "connector_app_id": "a"}]}
    meta = tool_access_meta(service_id="notes", service_label="Notes", grants=["notes:write"], accounts=[NOTES, group], stricter_way=True)
    for tool in ({"_meta": meta}, SimpleNamespace(meta=meta)):
        access = read_tool_access(tool)
        assert (access.service_id, access.service_label, access.stricter_way) == ("notes", "Notes", True)
        assert access.grants == ("notes:write",)
        assert [item.to_dict() for item in access.accounts] == [NOTES, group]


def test_what_else_a_host_must_know_is_read_back():
    sends = tool_access_meta(service_id="notes", service_label="Notes", grants=[], accounts=[NOTES], several_accounts=True,
                             recipients=("to", "cc"), sends=True, not_given=["as_is"])
    access = read_tool_access({"_meta": sends})
    assert (access.recipients, access.sends, access.not_given, access.several_accounts) == (("cc", "to"), True, ("as_is",), True)
    assert access.marks() == {"recipients": ["cc", "to"], "sends": True, "not_given": ["as_is"]}
    assert read_tool_access(_said(publishes=True)).marks() == {"publishes": True}
    assert read_tool_access(_said(not_given=["files"], shown_files=["files"])).marks() == {
        "not_given": ["files"], "shown_files": ["files"],
    }
    draft = {"recipients": ["to"], "not_given": ["files"], "shown_files": ["files"]}   # a letter its owner sends themselves
    assert read_tool_access(_said(**draft)).marks() == draft and read_tool_access(_said(**draft)).sends is False
    assert read_tool_access(_said(others_text=True)).marks() == {"others_text": True}
    assert read_tool_access(_said(for_host=True, others_text=True)).marks() == {"others_text": True, "for_host": True}
    assert read_tool_access(_said(mailbox="read")).marks() == {"mailbox": "read"}
    assert read_tool_access(_said(accounts=[], lists_accounts=True)).lists_accounts is True
    assert read_tool_access(_said(place_for_files=True)).marks() == {"place_for_files": True}
    assert read_tool_access(_said()).marks() == {}, "a tool that says none of it is written as before"


def test_no_account_and_no_right_are_said_and_never_guessed():
    assert read_tool_access(_said(accounts=[], grants=[])).accounts == ()
    for field in ("accounts", "grants"):
        silent = _said()
        del silent["_meta"][TOOL_ACCESS_META_KEY][field]
        assert read_tool_access(silent) is None


@pytest.mark.parametrize("tool", [
    {}, {"_meta": None}, {"_meta": {}}, {"_meta": {TOOL_ACCESS_META_KEY: "notes"}}, SimpleNamespace(),
    _said(service=None), _said(service={"id": "notes"}), _said(service={"id": "", "label": "Notes"}),
    _said(service={"id": "Notes App", "label": "Notes"}), _said(service={"id": "notes", "label": " "}),
    _said(service={"id": "notes", "label": "No\ntes"}), _said(service={"id": "notes", "label": "n" * 81}),
    _said(accounts=None), _said(accounts={}), _said(accounts=["notes"]), _said(accounts=[NOTES] * 33),
    _said(accounts=[{"provider_id": "notes"}]), _said(accounts=[{"provider_id": "notes", "claims": []}]),
    _said(accounts=[{"provider_id": "notes", "claims": "notes:read"}]),
    _said(accounts=[{"provider_id": "", "claims": ["notes:read"]}]),
    _said(accounts=[{**NOTES, "claims": ["notes:read", 7]}]), _said(accounts=[{**NOTES, "scope": "all"}]),
    _said(accounts=[{"any_of": []}]), _said(accounts=[{"any_of": [NOTES, {"provider_id": "paper"}]}]),
    _said(accounts=[{"any_of": [{"any_of": [NOTES]}]}]), _said(accounts=[{**NOTES, "any_of": [NOTES]}]),
    _said(grants=None), _said(grants="notes:write"), _said(grants=[""]), _said(grants=[7]), _said(grants=["a b"]),
    _said(stricter_way="no"), _said(only_for="owners"),
    _said(sends=True), _said(sends="yes", recipients=["to"]), _said(recipients=[]), _said(recipients="to"),
    _said(recipients=["to", 7]), _said(recipients=["to me"]), _said(not_given=[]), _said(sends=True, recipients=["to"], shown_files=["files"]),
    _said(place_for_files="yes"), _said(place_for_files=True, publishes=True), _said(place_for_files=True, sends=True, recipients=["to"]),
    _said(not_given=["files"], shown_files=["files"], accounts=[]),
    _said(not_given=["files"], shown_files=["files"], recipients=["to"], accounts=[]),
    _said(not_given=["files"], shown_files=["files"], for_host=True),
    _said(not_given=["a.b"]),
    _said(publishes="yes"), _said(publishes=1), _said(publishes=True, lists_accounts=True, accounts=[]),
    _said(others_text="yes"), _said(others_text=1), _said(others_text=True, lists_accounts=True, accounts=[]),
    _said(for_host="yes"), _said(for_host=1), _said(for_host=None), _said(for_host=True, accounts=[]), _said(for_host=True, publishes=True),
    _said(for_host=True, mailbox="read"), _said(for_host=True, recipients=["to"]),
    _said(mailbox="write"), _said(mailbox=None), _said(mailbox=["read"]), _said(lists_accounts=True),
    _said(lists_accounts="yes", accounts=[]), _said(lists_accounts=True, accounts=[], mailbox="read"),
    _said(service={"id": "notes", "label": "Notes", "several_accounts": 1}),
    _said(opens={"post": "https://notes.example/posts/"}), *(_said(publishes=True, opens=wrong) for wrong in (
        {}, ["post"], {"post": ""}, {"a post": "https://notes.example/posts/"}, {"post": "http://notes.example/posts/"},
        {"post": "https://notes.example/posts"}, {"post": "https://ana@notes.example/"}, {"post": "https://notes.example/../"},
        {"post": "https://notes.example/?to=/"}, {"post": "https://notes.example/" + "a" * 200 + "/"})),
    _said(service={"id": "notes", "label": "Notes", "color": "red"}),
])
def test_another_form_is_no_known_access(tool):
    assert read_tool_access(tool) is None


def test_a_server_can_not_write_what_no_reader_takes():
    for wrong in ({"service_id": "", "accounts": []}, {"service_id": "notes", "accounts": [{"any_of": []}]},
                  {"service_id": "notes", "accounts": [], "color": "red"}, {"service_id": "notes", "accounts": [NOTES], "sends": True}):
        with pytest.raises(ValueError):
            tool_access_meta(service_label="Notes", grants=[], **wrong)


def test_only_what_goes_out_can_say_that_it_works_only_where_its_owner_is_asked():
    assert read_tool_access(_said(publishes=True, asked_only=True)).marks() == {"publishes": True, "asked_only": True}
    assert read_tool_access(_said(sends=True, recipients=["to"], asked_only=True)).asked_only is True
    assert read_tool_access(_said(publishes=True)).asked_only is False
    for wrong in (_said(asked_only=True), _said(publishes=True, asked_only="yes"), _said(publishes=True, asked_only=1)):
        assert read_tool_access(wrong) is None


def test_a_tool_says_which_address_a_person_can_open():
    said = tool_access_meta(service_id="notes", service_label="Notes", grants=[], accounts=[NOTES], publishes=True,
                            opens={"post": "https://notes.example/feed/update/"})
    access = read_tool_access({"_meta": said})
    assert access.opens == (("post", "https://notes.example/feed/update/"),) and hash(access)
    assert access.to_dict()["opens"] == {"post": "https://notes.example/feed/update/"} and read_tool_access({"_meta": {
        TOOL_ACCESS_META_KEY: access.to_dict()}}) == access
