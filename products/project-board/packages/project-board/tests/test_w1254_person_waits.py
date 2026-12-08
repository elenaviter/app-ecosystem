"""W1254 slice 2b: an agent lists its own requests that wait on a person (pb worker waits, project.person_waits.list).

The operator's answer to the design's choices, 8 Dec 2026: "all fine as proposed" (the design names pb worker waits).
"""

from __future__ import annotations

from types import SimpleNamespace

from project_board.client import cli
from project_board.client.render import render_envelope
from project_board.contract import operation_shapes, worker_operation_contract as contract

OP = "project.person_waits.list"
PROJECT = "work:project:alpha-abc"
UTILITY = "knowledge:record-utility:project-board/work/video-transcripts"


def test_the_operation_is_in_the_contract_for_a_project_with_the_relay_grant():
    shape = operation_shapes.PROBLEM_BOARD_OPERATION_SHAPES[OP]
    assert shape["object_ref"] == "work:project:<project_id>" and shape["payload"] == {}
    assert contract.PROBLEM_BOARD_OPERATION_POLICIES[OP]["grants"] == ("work:relay",)
    assert OP in contract.PROBLEM_BOARD_OPERATIONS_BY_KIND["work.project"]
    assert OP not in contract.RUN_UTILITY_ONLY_OPERATIONS


def test_the_command_is_registered_and_takes_the_folders_project():
    parser = cli.build_parser()
    args = parser.parse_args(["worker", "waits", "--project-ref", PROJECT])
    assert (args.worker_command, args.project_ref) == ("waits", PROJECT)
    assert "waits" in cli.FOLDER_PROJECT_COMMANDS


def test_the_waits_come_back_newest_first_with_their_answer_or_reminders(monkeypatch):
    calls = []

    def invoke(args, *, action, object_ref, payload):
        calls.append((action, object_ref, payload))
        return {"object": {"project_ref": object_ref, "worker_name": "claude-tool", "waits": [
            {"wait_id": "wait_2", "kind": "utility_secrets.approval", "state": "open", "created_at": "2026-12-08T20:00:00Z",
             "subject": {"utility_id": UTILITY, "secrets": ["youtube.cookie"]}, "reminders": 2,
             "reminded_at": "2026-12-09T21:00:00Z"},
            {"wait_id": "wait_1", "kind": "utility_secrets.approval", "state": "approved",
             "created_at": "2026-12-07T10:00:00Z", "subject": {"utility_id": UTILITY, "secrets": ["youtube.cookie"]},
             "answer": {"choice": "approved", "by": "Owner", "at": "2026-12-07T11:00:00Z", "text": ""}},
        ]}}

    monkeypatch.setattr(cli, "_coordinate_invoke", invoke)
    field = SimpleNamespace()
    result = cli._person_waits(SimpleNamespace(), field, SimpleNamespace(worker_name="claude-tool"), PROJECT)
    assert calls == [(OP, PROJECT, {})]
    assert result["schema"] == "problem-board.person-waits.v1" and [w["wait_id"] for w in result["waits"]] == ["wait_2", "wait_1"]
    lines = result["text"].splitlines()
    assert lines[0].startswith("open") and "video-transcripts (youtube.cookie)" in lines[0] and "reminded 2x" in lines[0]
    assert lines[1].startswith("approved") and "approved by Owner at 2026-12-07T11:00:00Z" in lines[1]
    brief = render_envelope({"ok": True, "result": result}, worker_flags=["--format", "brief"])
    assert "waits · work:project:alpha-abc · claude-tool · 1 open" in brief


def test_no_waits_says_so(monkeypatch):
    monkeypatch.setattr(cli, "_coordinate_invoke", lambda args, **_: {"object": {"waits": []}})
    result = cli._person_waits(SimpleNamespace(), SimpleNamespace(), SimpleNamespace(worker_name="claude-tool"), PROJECT)
    assert result["text"] == "No requests of yours wait on a person in this project."
