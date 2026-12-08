"""W1218: an agent searches and reads PM Center through the project's serving machine.

``pb worker knowledge`` asks ``project.core.view.request`` through the agent's relay channel. The board answers the
asking Card on its live push (``project.core.view.answer.v1``). The relay holds that answer, owner-only, for the
waiting command, which takes it once. Refusals are plain sentences with their code.
"""

from __future__ import annotations

import logging
import os
import stat
from types import SimpleNamespace

import pytest

from project_board.client import cli, knowledge_reads as kr
from project_board.client.relay import ProblemBoardHostRelayAdapter
from project_board.client.render import render_envelope
from project_board.contract.errors import DomainError

PROJECT = "work:project:alpha-abc"
REQUEST = "cv_" + "a1" * 16


def _push(payload, *, request_id=REQUEST, project_ref=PROJECT, kind=kr.ANSWER_KIND):
    return {"data": {"schema": "problem_board.worker.event.v1", "kind": kind,
                     "refs": {"request_id": request_id, "project_ref": project_ref}, "payload": payload}}


def _answered(structured):
    return {"request_id": REQUEST, "state": "answered", "tool": "knowledge_search", "relay_worker_name": "resident@m",
            "source_commit": "c0ffee1234567890", "answer": {"structuredContent": structured}}


# --- the commands' inputs -------------------------------------------------------------------------------------------

def _without_id(value):
    assert value.get("request_id", "k").startswith("k")
    return {k: v for k, v in value.items() if k != "request_id"}


NATIVE = {"schema_version": "1.0", "record_type": "knowledge_request"}


def test_each_action_asks_its_reading_tool_with_the_viewers_input():
    tool, value = kr.tool_input("search", ["relay", "idle"], node="knowledge:ontology:product-tree/relay")
    assert tool == "knowledge_search" and _without_id(value) == {
        **NATIVE, "op": "search", "query": "relay idle", "mode": "lexical", "limit": 20,
        "filters": {"product_tree": ["knowledge:ontology:product-tree/relay"]}}
    tool, value = kr.tool_input("read", ["knowledge:wiki:relay/idle"])
    assert tool == "knowledge_read" and _without_id(value) == {**NATIVE, "op": "read", "entity": "item",
                                                               "id": "knowledge:wiki:relay/idle"}
    assert _without_id(kr.tool_input("read", ["t1"], entity="test")[1])["entity"] == "test"
    tool, value = kr.tool_input("browse", [])
    assert tool == "knowledge_browse" and _without_id(value) == {**NATIVE, "op": "browse", "folder": "", "limit": 20}
    assert _without_id(kr.tool_input("browse", ["relay"])[1])["folder"] == "relay"
    assert kr.tool_input("journal", ["terminal"], limit=50) == ("journal_search", {"limit": 20, "query": "terminal"})
    assert kr.tool_input("journal", []) == ("journal_search", {"limit": 20})
    assert kr.tool_input("journal-read", ["journal/2026.12.07.x.md"]) == ("journal_read",
                                                                         {"path": "journal/2026.12.07.x.md"})
    with pytest.raises(DomainError) as refused:
        kr.tool_input("read", ["x"], entity="page")
    assert refused.value.code == "work_knowledge_entity_invalid"


def test_a_read_shows_the_item_it_found():
    answer = {"answer": {"structuredContent": {"record_type": "knowledge_read_response",
                                               "results": [{"id": "k:1", "title": "Relay idle", "body": "Text."}]}}}
    assert kr.render_brief("read", answer) == "# Relay idle\n\nText."
    assert kr.render_brief("read", {"answer": {"structuredContent": {"results": []}}}) == "Nothing found."


@pytest.mark.parametrize("action,terms,code", [
    ("search", [], "work_knowledge_query_missing"),
    ("read", [], "work_knowledge_id_missing"),
    ("journal-read", [], "work_knowledge_id_missing"),
    ("write", ["x"], "work_knowledge_action_invalid"),
])
def test_a_missing_or_unknown_argument_is_refused_before_anything_is_sent(action, terms, code):
    with pytest.raises(DomainError) as refused:
        kr.tool_input(action, terms)
    assert refused.value.code == code


# --- the relay's half -----------------------------------------------------------------------------------------------

def _adapter(tmp_path, project_id="alpha-abc"):
    adapter = ProblemBoardHostRelayAdapter.__new__(ProblemBoardHostRelayAdapter)
    adapter.config = SimpleNamespace(project_id=project_id)
    adapter.field = SimpleNamespace(root=tmp_path)
    return adapter


def test_the_relay_holds_its_projects_answer_owner_only_and_consumes_the_push(tmp_path):
    adapter = _adapter(tmp_path)
    assert adapter._on_core_view_answer(_push({"state": "answered", "answer": {"ok": 1}})) is True
    held = kr.answer_folder(tmp_path) / f"{REQUEST}.json"
    assert stat.S_IMODE(held.stat().st_mode) == 0o600
    assert stat.S_IMODE(held.parent.stat().st_mode) == 0o700
    assert kr.take_answer(tmp_path, REQUEST) == {"state": "answered", "answer": {"ok": 1}}
    assert not held.exists() and kr.take_answer(tmp_path, REQUEST) is None   # taken once


def test_another_projects_answer_is_left_to_that_projects_adapter(tmp_path):
    assert _adapter(tmp_path)._on_core_view_answer(_push({"state": "answered"}, project_ref="work:project:beta")) \
        is False
    assert not kr.answer_folder(tmp_path).exists()


def test_other_pushes_are_not_touched_and_an_invalid_answer_is_consumed_and_logged(tmp_path, caplog):
    adapter = _adapter(tmp_path)
    assert adapter._on_core_view_answer(_push({}, kind="core.view.input")) is False
    caplog.set_level(logging.WARNING, logger=kr.LOGGER.name)
    assert adapter._on_core_view_answer(_push({"state": "answered"}, request_id="../etc")) is True
    assert "code=knowledge_answer_invalid" in caplog.text
    assert not kr.answer_folder(tmp_path).exists()


def test_an_answer_no_command_took_is_swept_after_two_minutes(tmp_path):
    kr.hold_answer(tmp_path, REQUEST, {"state": "answered"})
    held = kr.answer_folder(tmp_path) / f"{REQUEST}.json"
    old = held.stat().st_mtime - kr.ANSWER_KEEP_SECONDS - 1
    os.utime(held, (old, old))
    assert kr.sweep_answers(tmp_path) == 1 and not held.exists()


def test_an_oversized_answer_is_not_held(tmp_path, caplog):
    caplog.set_level(logging.WARNING, logger=kr.LOGGER.name)
    assert kr.hold_answer(tmp_path, REQUEST, {"text": "x" * (kr.ANSWER_MAX_BYTES + 1)}) is False
    assert "code=knowledge_answer_too_large" in caplog.text


# --- the command's half ---------------------------------------------------------------------------------------------

def test_no_answer_in_time_is_a_plain_timeout():
    ticks = iter([0.0, 0.0, 5.0])
    with pytest.raises(DomainError) as refused:
        kr.wait_for_answer("/nonexistent-w1218", REQUEST, timeout=1, clock=lambda: next(ticks), sleep=lambda s: None)
    assert refused.value.code == "knowledge_answer_timeout"
    assert "serving machine may be slow" in str(refused.value) and "relay" in str(refused.value)


def test_a_damaged_answer_file_is_a_coded_refusal(tmp_path):
    folder = kr.answer_folder(tmp_path)
    folder.mkdir(parents=True)
    (folder / f"{REQUEST}.json").write_bytes(b"{not json")
    with pytest.raises(DomainError) as refused:
        kr.take_answer(tmp_path, REQUEST)
    assert refused.value.code == "knowledge_answer_unreadable"


def test_a_failure_from_the_serving_machine_is_its_code_in_plain_words(tmp_path):
    kr.hold_answer(tmp_path, REQUEST, {"state": "failed", "code": "core_view_not_set_up", "reason": "x"})
    with pytest.raises(DomainError) as refused:
        kr.wait_for_answer(tmp_path, REQUEST, timeout=1)
    assert refused.value.code == "core_view_not_set_up"
    assert str(refused.value) == "PM Center isn't set up for this project yet."
    kr.hold_answer(tmp_path, REQUEST, {"state": "failed", "code": "core_view_other", "reason": "Its own sentence."})
    with pytest.raises(DomainError) as other:
        kr.wait_for_answer(tmp_path, REQUEST, timeout=1)
    assert str(other.value) == "Its own sentence."


def test_search_hits_render_as_one_line_each_with_summary_and_node():
    text = kr.render_brief("search", _answered({"items": [
        {"id": "knowledge:wiki:relay/idle", "title": "Relay idle cost", "summary": "Why the relay spends CPU at idle.",
         "product_tree": ["knowledge:ontology:product-tree/relay"]},
    ], "next_cursor": "c2"}))
    assert text.splitlines() == ["knowledge:wiki:relay/idle  Relay idle cost",
                                 "    Why the relay spends CPU at idle.",
                                 "    node: knowledge:ontology:product-tree/relay",
                                 "(1 shown; more exist)"]


def test_a_read_renders_the_items_text_and_journal_hits_their_paths():
    assert kr.render_brief("read", _answered({"title": "Relay idle cost", "text": "Body."})) == \
        "# Relay idle cost\n\nBody."
    journal = kr.render_brief("journal", _answered({"hits": [{"path": "journal/a.md", "title": "Terminal",
                                                              "snippet": "the keeper's terminal"}], "total": 3}))
    assert journal.splitlines()[0] == "journal/a.md  Terminal" and journal.splitlines()[-1] == "(1 shown of 3)"
    assert kr.render_brief("search", _answered({"items": []})) == "Nothing found."


# --- the command end to end, with the board and relay faked ---------------------------------------------------------

def _run(monkeypatch, tmp_path, *, receipt=None, refusal=None, held=None, argv=("search", "relay")):
    calls = []

    def invoke(args, *, action, object_ref, payload):
        calls.append((action, object_ref, payload))
        if refusal is not None:
            raise refusal
        if held is not None:
            kr.hold_answer(tmp_path, REQUEST, held)
        # The relay call's own shape: {operation, object}, the board's answer in object (the live check, 8 Dec).
        return receipt or {"operation": action, "object": {"request_id": REQUEST, "state": "requested",
                                                           "relay_worker_name": "resident@m"}}

    monkeypatch.setattr(cli, "_coordinate_invoke", invoke)
    args = SimpleNamespace(action=argv[0], terms=list(argv[1:]), node="", limit=20, wait_seconds=1.0, entity="item")
    config = SimpleNamespace(field_root=tmp_path)
    identity = SimpleNamespace(worker_name="claude-code-x")
    return calls, cli._knowledge_read(args, config, SimpleNamespace(), identity, PROJECT)


def test_the_command_asks_through_the_relay_and_prints_the_answer(monkeypatch, tmp_path):
    calls, result = _run(monkeypatch, tmp_path, held=_answered({"items": [{"id": "k:1", "title": "One"}]}))
    [(action, project, payload)] = calls
    assert (action, project, payload["tool"]) == ("project.core.view.request", PROJECT, "knowledge_search")
    assert _without_id(payload["input"]) == {**NATIVE, "op": "search", "query": "relay", "mode": "lexical",
                                             "limit": 20}
    assert result["schema"] == "problem-board.knowledge-read.v1" and result["served_by"] == "resident@m"
    assert result["text"] == "k:1  One" and result["source_commit"] == "c0ffee1234567890"
    brief = render_envelope({"ok": True, "result": result})
    assert brief.splitlines()[1].startswith(f"knowledge search · {PROJECT} · served by resident@m · ")
    assert brief.splitlines()[1].endswith("· commit c0ffee123456") and "k:1  One" in brief
    assert "structuredContent" not in brief          # the raw answer only in --format json
    # W1264: a serving machine that names no origin for the built-ins is said to, not guessed
    assert result["searched"] == ["built-ins: the serving machine does not name their origin"]


def test_the_answer_names_every_source_it_searched(monkeypatch, tmp_path):
    """W1264: the project's knowledge at its pinned commit, and where the built-in branch came from."""

    held = _answered({"items": []})
    held["answer"]["_meta"] = {
        "source_pins": {"core": {"repository": "applications", "path": "projects/one", "commit": "5a03abac457681adc0d5"}},
        "builtins_origin": "machine_copy:" + "ab" * 32}
    _calls, result = _run(monkeypatch, tmp_path, held=held)
    assert result["searched"] == ["project knowledge applications/projects/one @5a03abac4576",
                                  "built-ins: the board's copy on the serving machine (abababababab)"]
    for origin, phrase in (("copies", "built-ins: the project's own copies"), ("none", "built-ins: none"),
                           ("project", "built-ins: the origin the project's settings name"),
                           ("later-kind", "built-ins: later-kind")):
        assert cli._knowledge_sources({"builtins_origin": origin}) == [phrase]
    brief = render_envelope({"ok": True, "result": result}).splitlines()
    assert ("searched: project knowledge applications/projects/one @5a03abac4576 · built-ins: the board's copy on "
            "the serving machine (abababababab)") in brief


@pytest.mark.parametrize("code,sentence", [
    ("work_core_view_session_required", "The board doesn't take agents' PM Center reads yet; it needs an update."),
    ("work_core_view_no_machine", "No machine is serving PM Center for this project right now."),
])
def test_the_boards_refusal_keeps_its_code_in_plain_words(monkeypatch, tmp_path, code, sentence):
    with pytest.raises(DomainError) as refused:
        _run(monkeypatch, tmp_path, refusal=DomainError(code, "board text", status=409))
    assert refused.value.code == code and str(refused.value) == sentence


def test_a_receipt_without_a_request_id_is_refused(monkeypatch, tmp_path):
    with pytest.raises(DomainError) as refused:
        _run(monkeypatch, tmp_path, receipt={"operation": "project.core.view.request", "object": {"state": "requested"}})
    assert refused.value.code == "knowledge_request_unanswered"


def test_the_command_is_registered_and_takes_the_folders_project():
    parser = cli.build_parser() if hasattr(cli, "build_parser") else None
    if parser is not None:
        args = parser.parse_args(["worker", "knowledge", "search", "relay", "idle", "--node", "n"])
        assert (args.action, args.terms, args.node) == ("search", ["relay", "idle"], "n")
    assert "knowledge" in cli.FOLDER_PROJECT_COMMANDS
