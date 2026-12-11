"""W1250 S1: a team's own commands, listed from its utility records' command blocks.

``pb worker commands`` browses the project's utility records through the serving machine, reads each, and lists the
ones with a ``command`` block. A command pb could not run as listed is refused by name with its code: a malformed
name, a name starting with one of pb's own commands, a name two records claim, and a contract pb doesn't know.
"""

from __future__ import annotations

import itertools
from types import SimpleNamespace

import pytest

from project_board.client import cli, knowledge_reads as kr, team_commands as tc
from project_board.client.render import render_envelope
from project_board.contract.errors import DomainError

PROJECT = "work:project:alpha-abc"


def _utility(name="tasks.estimate", **block):
    command = {"name": name, "summary": "Estimate an item from its diff", "inputs": "--item <key>",
               "contract": "pb-extension/1", **block}
    return {"id": f"knowledge:record-utility:work/{name}", "purpose": "p", "inputs": "i", "outputs": "o",
            "how_to_run": "h", "code": f"repo:team/tools/{name}.sh", "secrets": ["tracker.token"], "command": command}


def _list(*fms, reserved=("worker", "send", "do")):
    return tc.command_list([(fm["id"], fm) for fm in fms], reserved)


# --- the list's rules -----------------------------------------------------------------------------------------------

def test_a_command_block_lists_what_pb_do_needs_and_no_secret_value():
    listed = _list(_utility())
    assert listed["refused"] == []
    [command] = listed["commands"]
    assert command == {"name": "tasks.estimate", "summary": "Estimate an item from its diff", "inputs": "--item <key>",
                       "who": ["members"], "utility_id": "knowledge:record-utility:work/tasks.estimate",
                       "code": "repo:team/tools/tasks.estimate.sh", "secrets": ["tracker.token"],
                       "contract": "pb-extension/1"}


def test_a_utility_without_a_command_block_is_not_a_command():
    plain = _utility()
    del plain["command"]
    assert _list(plain) == {"commands": [], "refused": []}


@pytest.mark.parametrize("fm,code", [
    (_utility(contract="pb-extension/2"), "command_contract_unknown"),
    (_utility(contract=None), "command_contract_unknown"),
    (_utility(name="estimate"), "command_name_invalid"),
    (_utility(name="Tasks.Estimate"), "command_name_invalid"),
    (_utility(name="send.later"), "command_name_reserved"),
    (_utility(name="worker.mine"), "command_name_reserved"),
])
def test_a_command_pb_cannot_run_as_listed_is_refused_by_name(fm, code):
    listed = _list(fm)
    assert listed["commands"] == []
    [refusal] = listed["refused"]
    assert refusal["code"] == code and refusal["utility_id"] == fm["id"] and refusal["reason"]


def test_a_name_two_records_claim_runs_for_neither():
    first, second = _utility(), _utility()
    second["id"] = "knowledge:record-utility:other/estimate"
    listed = _list(first, second, _utility(name="tasks.next"))
    assert [c["name"] for c in listed["commands"]] == ["tasks.next"]
    assert sorted((r["utility_id"], r["code"]) for r in listed["refused"]) == [
        ("knowledge:record-utility:other/estimate", "command_name_taken"),
        ("knowledge:record-utility:work/tasks.estimate", "command_name_taken")]


def test_who_defaults_to_members_and_is_kept_as_written():
    listed = _list(_utility(who=["role:coordinator", "admins"]), _utility(name="tasks.next"))
    by_name = {c["name"]: c for c in listed["commands"]}
    assert by_name["tasks.estimate"]["who"] == ["role:coordinator", "admins"]
    assert by_name["tasks.next"]["who"] == ["members"]


def test_pbs_own_command_names_are_reserved():
    reserved = tc.reserved_names(cli.build_parser())
    assert {"worker", "coordinate", "source", "send", "knowledge", "commands", "run-utility", "do"} <= reserved


# --- the reads ------------------------------------------------------------------------------------------------------

def test_the_browse_asks_for_current_utility_records_flat_and_pages_by_cursor():
    value = tc.browse_input()
    assert {k: v for k, v in value.items() if k != "request_id"} == {
        "schema_version": "1.0", "record_type": "knowledge_request", "op": "browse", "mode": "flat", "text": "",
        "limit": 50, "filters": {"components": ["records/utility"], "statuses": ["current"]}}
    assert tc.browse_input("c2")["cursor"] == "c2"
    assert tc.browse_page({"results": [{"kind": "folder", "id": "f"}, {"kind": "article", "id": "u1"}],
                           "next_cursor": "c2"}) == (["u1"], "c2")


# --- the command end to end, with the board and the serving machine faked -------------------------------------------

def _serve(monkeypatch, tmp_path, records, *, page_size=2, refuse=()):
    """Fake the board's relay call and the serving machine's held answers for a browse and the reads."""

    ids = [fm["id"] for fm in records]
    by_id = {fm["id"]: fm for fm in records}
    numbers = itertools.count(1)
    calls = []

    def invoke(args, *, action, object_ref, payload):
        assert action == "project.core.view.request" and object_ref == PROJECT
        tool, value = payload["tool"], payload["input"]
        calls.append((tool, value.get("id") or value.get("cursor") or ""))
        request_id = "cv_" + f"{next(numbers):02d}" * 16
        refused_here = ("browse" in refuse and tool == "knowledge_browse") or value.get("id") in refuse
        if refused_here:
            kr.hold_answer(tmp_path, request_id, {
                "request_id": request_id, "state": "answered", "tool": tool, "relay_worker_name": "resident@m",
                "answer": {"isError": True, "structuredContent": {"code": "core_view_snapshot_not_ready",
                                                                  "message": "PM Center is getting ready."}}})
            return {"operation": action, "object": {"request_id": request_id, "state": "requested"}}
        if tool == "knowledge_browse":
            start = int(value.get("cursor") or 0)
            page = ids[start:start + page_size]
            more = str(start + page_size) if start + page_size < len(ids) else ""
            content = {"results": [{"kind": "article", "id": i} for i in page], "next_cursor": more}
        else:
            fm = by_id.get(value["id"])
            content = {"results": [{"id": value["id"], "front_matter": fm}] if fm else []}
        kr.hold_answer(tmp_path, request_id, {"request_id": request_id, "state": "answered", "tool": tool,
                                              "relay_worker_name": "resident@m", "source_commit": "c0ffee1234567890",
                                              "answer": {"structuredContent": content}})
        return {"operation": action, "object": {"request_id": request_id, "state": "requested",
                                                "relay_worker_name": "resident@m"}}

    monkeypatch.setattr(cli, "_coordinate_invoke", invoke)
    args = SimpleNamespace(wait_seconds=1.0)
    result = cli._team_commands(args, SimpleNamespace(field_root=tmp_path), SimpleNamespace(),
                                SimpleNamespace(worker_name="claude-code-x"), PROJECT)
    return calls, result


def test_the_command_reads_every_page_then_each_record_and_lists_the_commands(monkeypatch, tmp_path):
    plain = _utility(name="tasks.plain")
    del plain["command"]
    records = [_utility(), _utility(name="tasks.next"), plain, _utility(name="send.later")]
    calls, result = _serve(monkeypatch, tmp_path, records)
    assert [tool for tool, _ in calls] == ["knowledge_browse", "knowledge_browse"] + ["knowledge_read"] * 4
    assert result["schema"] == "problem-board.team-commands.v1" and result["utilities_read"] == 4
    assert [c["name"] for c in result["commands"]] == ["tasks.estimate", "tasks.next"]
    assert [r["code"] for r in result["refused"]] == ["command_name_reserved"]
    brief = render_envelope({"ok": True, "result": result})
    assert f"commands · {PROJECT} · served by resident@m · 4 utilities read" in brief
    assert "pb do tasks.estimate --item <key>  Estimate an item from its diff" in brief
    assert "refused send.later" in brief and "(command_name_reserved)" in brief
    assert "tracker.token" not in brief                  # secret names stay in --format json; no value exists here


def test_a_refused_browse_is_said_with_its_code_never_as_no_commands(monkeypatch, tmp_path):
    # claude-e-main's review of #1363: the serving machine publishes a viewer's refusal as an ordinary answer.
    with pytest.raises(DomainError) as refused:
        _serve(monkeypatch, tmp_path, [_utility()], refuse=("browse",))
    assert refused.value.code == "core_view_snapshot_not_ready"


def test_a_refused_record_read_is_listed_refused_and_the_others_still_list(monkeypatch, tmp_path):
    broken = _utility(name="tasks.broken")
    _calls, result = _serve(monkeypatch, tmp_path, [_utility(), broken], refuse=(broken["id"],))
    assert [c["name"] for c in result["commands"]] == ["tasks.estimate"]
    [refusal] = result["refused"]
    assert refusal["utility_id"] == broken["id"] and refusal["code"] == "command_read_failed"
    assert "core_view_snapshot_not_ready" in refusal["reason"]


def test_a_project_without_commands_says_so(monkeypatch, tmp_path):
    _calls, result = _serve(monkeypatch, tmp_path, [])
    assert result["commands"] == [] and "No commands in this project yet." in result["text"]


def test_the_command_is_registered_and_takes_the_folders_project():
    args = cli.build_parser().parse_args(["worker", "commands"])
    assert args.worker_command == "commands" and args.project_ref == ""
    assert "commands" in cli.FOLDER_PROJECT_COMMANDS
