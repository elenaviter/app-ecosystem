"""W1068 step 2b: the relay answers Project Core console reads (``core.view``) with the package's viewer.

The viewer here is a tiny fake MCP stdio server written by the test, and ``pm_center`` is a stub module:
the real binary never runs. The Core is a folder in a git clone whose remote moved on after the clone, so the
answer must come from the remote default branch's newest commit, read from a snapshot, not the working tree.
"""

from __future__ import annotations

import re

import asyncio
import logging
import json
import os
import subprocess
import sys
import types
from pathlib import Path
from types import SimpleNamespace
from typing import Any

import pytest

from project_board.client import host_config
from project_board.client import relay as relay_module
from project_board.client import relay_core_view as cv
from project_board.contract.errors import DomainError

PROJECT_ID = "demo-project-0a1b2c3d"
PROJECT_REF = "work:project:" + PROJECT_ID
WORKER = "claude-code-a7b7935d-a064-43ec-937e-2b94f1660b68"
REQUEST_ID = "cv_" + "0123456789abcdef" * 2

FAKE_VIEWER = r'''
import json, os, sys, time
from pathlib import Path

HERE = Path(__file__).resolve().parent
MODE = (HERE / "mode").read_text().strip() if (HERE / "mode").exists() else "answer"
config = json.loads(Path(sys.argv[sys.argv.index("--config") + 1]).read_text())
(HERE / "started").write_text(str(os.getpid()))

def send(message):
    sys.stdout.write(json.dumps(message) + "\n")
    sys.stdout.flush()

for line in sys.stdin:
    message = json.loads(line)
    method = message.get("method")
    if method == "initialize":
        send({"jsonrpc": "2.0", "id": message["id"], "result": {"protocolVersion": "2025-06-18",
              "capabilities": {"tools": {}}, "serverInfo": {"name": "fake-viewer", "version": "0"}}})
    elif method == "tools/call":
        if MODE == "hang":
            time.sleep(60)
        root = Path(config["project_root"])
        wiki = root / "data" / "wiki" / "start.md"
        pins = config.get("source_pins")
        if pins:
            import subprocess
            core = pins["core"]
            text = subprocess.run(["git", "-C", config["repositories"][core["repository"]], "show",
                                   core["commit"] + ":" + core["path"] + "/data/wiki/start.md"],
                                  capture_output=True, text=True).stdout
        else:
            text = wiki.read_text() if wiki.exists() else None
        booting = message["params"]["name"] == "viewer_bootstrap"
        if booting:
            (HERE / "booted").write_text("1")   # W1218: a native read without an index pin reads it first
        send({"jsonrpc": "2.0", "id": message["id"], "result": {
            "content": [{"type": "text", "text": "ok"}],
            "structuredContent": {"tool": message["params"]["name"], "arguments": message["params"]["arguments"],
                                  "wiki": text, "source_pins": pins, "snapshot_root": config.get("snapshot_root"),
                                  "repositories": config.get("repositories"),
                                  "demo": config.get("demo", False), "sources": config.get("sources"),
                                  "tests_visible": config.get("tests_visible"),
                                  "results": config.get("results"),
                                  "project_root": config["project_root"], "package_root": config["package_root"],
                                  **({"index": {"path": "fake-index.json", "sha256": "0" * 64}} if booting else {})},
            "_meta": {"project": "fake"}}})
'''


def _git(*args: str, cwd: Path) -> str:
    return subprocess.run(["git", *args], cwd=str(cwd), check=True, capture_output=True, text=True).stdout.strip()


def _commit(seed: Path, files: dict[str, str], message: str) -> str:
    for relative, text in files.items():
        target = seed / relative
        target.parent.mkdir(parents=True, exist_ok=True)
        target.write_text(text, encoding="utf-8")
    _git("add", "-A", cwd=seed)
    _git("-c", "user.name=t", "-c", "user.email=t@example.com", "commit", "-q", "-m", message, cwd=seed)
    _git("push", "-q", "origin", "HEAD:main", cwd=seed)
    return _git("rev-parse", "HEAD", cwd=seed)


@pytest.fixture()
def core_clone(tmp_path):
    """workspace/applications is a clone; its remote then gets a newer Core the clone has not fetched."""

    remote = tmp_path / "remote.git"
    _git("init", "-q", "--bare", "-b", "main", str(remote), cwd=tmp_path)
    seed = tmp_path / "seed"
    _git("clone", "-q", str(remote), str(seed), cwd=tmp_path)
    _git("checkout", "-q", "-b", "main", cwd=seed)
    _commit(seed, {"core/data/project.yaml": "name: demo\nviewer:\n  tests_visible: true\n",
                   "core/data/wiki/start.md": "old\n", "other/x.txt": "x\n"}, "first")
    workspace = tmp_path / "workspace"
    workspace.mkdir()
    _git("clone", "-q", str(remote), str(workspace / "applications"), cwd=tmp_path)
    # The relay fetches only over HTTPS (W416): the clone's origin is an HTTPS address, mapped back to the local
    # bare repository for the test with url.insteadOf (a file transport, no network, no SSH).
    https = "https://github.com/example/core.git"
    _git("remote", "set-url", "origin", https, cwd=workspace / "applications")
    _git("config", f"url.{remote}.insteadOf", https, cwd=workspace / "applications")
    _REWRITE_TARGETS.add(str(remote))
    newest = _commit(seed, {"core/data/wiki/start.md": "newest\n"}, "second")
    # The working tree is dirty too: it must not matter.
    (workspace / "applications" / "core" / "data" / "wiki" / "start.md").write_text("dirty\n", encoding="utf-8")
    return SimpleNamespace(workspace=workspace, newest=newest)


@pytest.fixture()
def package(tmp_path, monkeypatch):
    """A stub ``pm_center`` whose viewer is the fake MCP server."""

    base = tmp_path / "pcw"
    (base / "package" / "data" / "wiki").mkdir(parents=True)
    (base / "package" / "data" / "project.yaml").write_text("name: project-mgmt\n", encoding="utf-8")
    (base / "package" / "data" / "wiki" / "start.md").write_text("built-in\n", encoding="utf-8")
    # The console fixture Project Core ships from 0.2.2 (W1103): the built-in content, and the sign it can serve.
    fixture = base / "package" / "fixtures" / "console"
    (fixture / "data" / "wiki").mkdir(parents=True)
    (fixture / "data" / "wiki" / "start.md").write_text("built-in\n", encoding="utf-8")
    (fixture / "viewer.json").write_text(json.dumps({"package_root": "../..", "project_root": ".",
                                                     "audiences": ["public"], "prepare_pages": True}), encoding="utf-8")
    (base / "viewer.py").write_text(FAKE_VIEWER, encoding="utf-8")
    viewer = base / "project-viewer"
    viewer.write_text(f'#!/bin/sh\nexec "{sys.executable}" "{base / "viewer.py"}" "$@"\n', encoding="utf-8")
    viewer.chmod(0o755)
    module = types.ModuleType("pm_center")
    module.paths = lambda: {"project_viewer": str(viewer), "package_root": str(base / "package"),  # type: ignore[attr-defined]
                            "ui_root": str(base / "ui"), "knowledge": "", "experiment": ""}
    monkeypatch.setitem(sys.modules, "pm_center", module)
    return base


class FakeField:
    def __init__(self, root: Path, *, location: str | None, attended=(PROJECT_REF,)) -> None:
        self.root = root / "field"
        self.location = location
        self.attended = list(attended)
        self.repository_reads = 0

    def read_project_knowledge(self, project_id):
        if self.location is None:
            return {"known": False}
        return {"known": True, "location": self.location, "release": "", "keeper_host": "", "knowledge_revision": 1}

    def read_project_files(self, project_id, *, worker_name=""):
        return {"files": []}

    def read_project_repositories(self, project_id):
        self.repository_reads += 1
        # The card lists the Core's GitHub repository, so the relay binds its fetch to it (review of #1051).
        return {"repositories": [{"alias": "applications", "url": "https://github.com/example/core.git"}]}

    def read_worker(self, worker_name):
        return {"attended_project_refs": self.attended}


class Board:
    def __init__(self, items) -> None:
        self.items = items
        self.calls: list[dict[str, Any]] = []

    async def action(self, *, object_ref, action, payload):
        self.calls.append({"object_ref": object_ref, "action": action, "payload": payload})
        if action == "control.pull":
            return {"lease_id": "lease-1", "items": self.items}
        return {"applied": True}

    def named(self, action):
        return [call for call in self.calls if call["action"] == action]


def _adapter(client, field, workspace):
    adapter = relay_module.ProblemBoardHostRelayAdapter.__new__(relay_module.ProblemBoardHostRelayAdapter)
    adapter.config = SimpleNamespace(
        project_id=PROJECT_ID, relay_id="relay-one", worker_name=WORKER, worker_alias="agent-one",
        workspace=str(workspace), workspace_layout="", reconcile_ceiling_seconds=30,
        allow_session_resume_view=False, allowed_control_kinds=("journal.read", "mail"), max_control_bytes=65536,
        allowed_peer_workers=("control-plane",))
    adapter.client = client
    adapter.field = field
    adapter.project_profiles = {}
    adapter._transcription_notice = None
    adapter._card_link_notice = None
    adapter._host_settings_notice = None
    adapter._extra_capabilities = None

    async def direct(project_ref, action, payload):
        # W1068: the answer leaves by the Card's direct HTTPS MCP call; the fake board records it the same way, and
        # notes the route so a test can tell it from the Data Bus client.
        client.via_direct = [*getattr(client, "via_direct", []), action]
        return await client.action(object_ref=project_ref, action=action, payload=dict(payload))

    adapter.core_view_direct = direct
    return adapter


_REWRITE_TARGETS: set[str] = set()


@pytest.fixture(autouse=True)
def _fresh_input_store(monkeypatch):
    """The live-channel input store is per process; each test starts with an empty one."""

    monkeypatch.setattr(cv, "INPUT_STORE", cv.InputStore())
    # The fixtures play github.com over HTTPS with a url.insteadOf to a local bare repository (a file transport).
    monkeypatch.setattr(cv, "GIT_ALLOWED_PROTOCOLS", "https:file")
    # The fixture's url.insteadOf target (the local bare repository) stands in for github.com.
    monkeypatch.setattr(cv, "TEST_REWRITE_TARGETS", _REWRITE_TARGETS)  # read live: the clone fixture adds to it


def _input_event(tool, inputs, *, request_id=REQUEST_ID, project_ref=PROJECT_REF):
    """W1068 custody B: the board pushes the input on the live Data Bus channel, never in the control."""

    return {"type": "problem_board.worker.event.v1",
            "data": {"kind": cv.INPUT_EVENT_KIND,
                     "refs": {"request_id": request_id, "project_ref": project_ref},
                     "payload": {"tool": tool, "input": inputs}}}


def _control(tool="knowledge_search", inputs: Any = ..., **payload_fields):
    payload = {"request_id": REQUEST_ID, "tool": tool, **payload_fields}
    control = {"ref": "work:control:command_cv", "object_kind": "control", "project_ref": PROJECT_REF, "work_ref": "",
               "sender": "control-plane", "recipient": WORKER, "kind": "core.view", "payload": payload,
               "created_at": "2026-12-03T00:00:00Z"}
    if inputs is not ...:
        # The control carries only the input's size; the input itself arrives as a push (see _run).
        payload["input_bytes"] = len(json.dumps({"tool": tool, "input": inputs}))
        control["_push"] = _input_event(tool, inputs)
    return control


def _run(tmp_path, workspace, control, *, location="git:applications/core"):
    push = control.pop("_push", None)
    board = Board([control])
    adapter = _adapter(board, FakeField(tmp_path, location=location), workspace)
    if push is not None:
        adapter._on_core_view_input(push)  # noqa: SLF001
    asyncio.run(adapter._pull_controls())  # noqa: SLF001
    return board


# --- answered ------------------------------------------------------------------------------------------------------

def test_an_allowed_read_is_answered_unchanged_at_the_remote_default_branchs_newest_commit(
        tmp_path, package, core_clone, caplog):
    caplog.set_level("INFO", logger="project_board.relay.core_view")
    # The console sends the index pin it read at bootstrap with every read, so its input passes through unchanged.
    console_input = {"query": "headers", "limit": 3, "index": {"path": "i.json", "sha256": "1" * 64}}
    board = _run(tmp_path, core_clone.workspace, _control("knowledge_search", console_input))
    [publish] = board.named("project.core.view.publish")
    assert publish["object_ref"] == PROJECT_REF
    assert set(publish["payload"]) == {"request_id", "answer", "source_commit"}
    assert publish["payload"]["request_id"] == REQUEST_ID
    assert publish["payload"]["source_commit"] == core_clone.newest
    answer = publish["payload"]["answer"]
    # The MCP result as the viewer sent it: content, structuredContent and _meta, nothing added or removed.
    assert set(answer) == {"content", "structuredContent", "_meta"}
    assert answer["_meta"] == {"project": "fake"}
    structured = answer["structuredContent"]
    # A native knowledge tool gets the board's input as its arguments.
    assert structured["arguments"] == console_input
    # Read from the snapshot at the fetched commit: not the stale, dirty working tree.
    assert structured["wiki"] == "newest\n"
    assert structured["demo"] is False and structured["tests_visible"] is True
    snapshot = Path(structured["project_root"])
    assert core_clone.workspace not in snapshot.parents and core_clone.newest in snapshot.parts
    [settle] = board.named("control.acknowledge")
    assert settle["payload"]["result_summary"] == "PM Center view answered."
    assert not board.named("project.core.view.fail")
    [line] = [r.getMessage() for r in caplog.records if "core view outcome=" in r.getMessage()]
    assert "outcome=answered" in line and f"request={REQUEST_ID}" in line and f"commit={core_clone.newest}" in line
    assert "tool=knowledge_search" in line and "headers" not in line and "newest" not in line
    # Where the time goes: the serving worker, each step's milliseconds, and the control's age (operator, 4 Dec 2026).
    assert re.search(r" worker=\S+ steps=input:\d+,location:\d+,viewer:\d+,publish:\d+ age_ms=", line), line


def test_an_operation_tool_gets_request_id_and_input_and_a_version_read_gets_empty_arguments(
        tmp_path, package, core_clone):
    board = _run(tmp_path, core_clone.workspace, _control("experiments_list", {"limit": 5}))
    [publish] = board.named("project.core.view.publish")
    assert publish["payload"]["answer"]["structuredContent"]["arguments"] == {"request_id": REQUEST_ID,
                                                                              "input": {"limit": 5}}
    # The console page's own call, {request_id, input}, reaches the viewer unchanged, so the reply carries the page's
    # request_id (5 Dec 2026: wrapped again under the board's id, every Lab reply "answers another request").
    page = {"request_id": "rmf2k3x-4", "input": {"limit": 5}}
    board = _run(tmp_path, core_clone.workspace, _control("experiments_list", page))
    [publish] = board.named("project.core.view.publish")
    assert publish["payload"]["answer"]["structuredContent"]["arguments"] == page
    # viewer_version takes no input: one that never arrived is not needed.
    board = _run(tmp_path, core_clone.workspace, _control("viewer_version"))
    [publish] = board.named("project.core.view.publish")
    assert publish["payload"]["answer"]["structuredContent"]["arguments"] == {}


# --- refused before anything runs ----------------------------------------------------------------------------------

@pytest.mark.parametrize("tool", ["experiment_create", "viewer_ui", "viewer_projects", "viewer_select_project", "x"])
def test_a_tool_outside_the_read_list_fails_with_a_code_and_never_starts_the_viewer(
        tmp_path, package, core_clone, tool):
    board = _run(tmp_path, core_clone.workspace, _control(tool, {}))
    [fail] = board.named("project.core.view.fail")
    assert fail["object_ref"] == PROJECT_REF
    assert fail["payload"]["code"] == "core_view_tool_refused" and fail["payload"]["request_id"] == REQUEST_ID
    assert not board.named("project.core.view.publish")
    assert not (package / "started").exists()
    [settle] = board.named("control.refuse")
    assert settle["payload"]["result"] == {"core_view": {"refused": "core_view_tool_refused"}}


def test_an_input_that_did_not_arrive_fails_input_unavailable(tmp_path, package, core_clone):
    board = _run(tmp_path, core_clone.workspace, _control("knowledge_search"))
    [fail] = board.named("project.core.view.fail")
    assert fail["payload"]["code"] == "core_view_input_unavailable"
    assert fail["payload"]["reason"] == "The request's details did not reach this machine; open the console again."
    assert not (package / "started").exists()


def test_without_pm_center_installed_the_read_fails_package_missing(tmp_path, core_clone, monkeypatch):
    # W1147, 5 Dec 2026: the person read "Project Core (the pb-project-core package) is not installed in this
    # machine's pb; install it into the interpreter pb runs from and restart the relay." Now one plain sentence with
    # one action; the code says what is missing.
    monkeypatch.setitem(sys.modules, "pm_center", None)  # import raises ImportError
    board = _run(tmp_path, core_clone.workspace, _control("knowledge_search", {"query": "q"}))
    [fail] = board.named("project.core.view.fail")
    assert fail["payload"]["code"] == "core_view_package_missing"
    reason = fail["payload"]["reason"]
    assert reason == cv.UPDATE_REASON == "This machine needs an update to show PM Center. Update pb on it, then try again."
    for word in ("package", "interpreter", "relay", "pm-center", "pm_center", "install", "/"):
        assert word not in reason


def test_an_incomplete_or_old_pm_center_reads_the_same_plain_sentence(tmp_path, core_clone, monkeypatch):
    module = types.ModuleType("pm_center")

    def broken():
        error = RuntimeError("missing")
        error.code = "knowledge_ui_missing"
        raise error

    module.paths = broken
    monkeypatch.setitem(sys.modules, "pm_center", module)
    board = _run(tmp_path, core_clone.workspace, _control("knowledge_search", {"query": "q"}))
    [fail] = board.named("project.core.view.fail")
    assert fail["payload"]["code"] == "core_view_package_incomplete"
    assert fail["payload"]["reason"] == cv.UPDATE_REASON


def test_a_location_this_machine_cannot_read_fails_with_its_state_and_no_path(tmp_path, package, core_clone):
    board = _run(tmp_path, core_clone.workspace, _control("knowledge_search", {"query": "q"}),
                 location="git:kdcube/core")
    [fail] = board.named("project.core.view.fail")
    assert fail["payload"]["code"] == "core_view_core_unavailable"
    assert "not_cloned" in fail["payload"]["reason"] and str(tmp_path) not in fail["payload"]["reason"]
    assert not (package / "started").exists()


# --- no Core location yet: the package's built-in content -----------------------------------------------------------

def test_without_a_core_location_the_packages_console_fixture_answers_as_demo(tmp_path, package, core_clone):
    board = _run(tmp_path, core_clone.workspace, _control("knowledge_search", {"query": "q"}), location="")
    [publish] = board.named("project.core.view.publish")
    structured = publish["payload"]["answer"]["structuredContent"]
    assert structured["demo"] is True and structured["wiki"] == "built-in\n"
    assert Path(structured["project_root"]) == package / "package" / "fixtures" / "console"
    assert publish["payload"]["source_commit"] == ""


def test_the_shipped_console_fixture_carries_its_own_settings(tmp_path, package, core_clone):
    fixture = package / "package" / "fixtures" / "console"
    (fixture / "data" / "wiki" / "start.md").write_text("fixture\n", encoding="utf-8")
    sources = [{"root": "publication", "publication": {"path": "manifest.json", "sha256": "a" * 64}}]
    (fixture / "viewer.json").write_text(json.dumps({
        "package_root": "../..", "project_root": ".", "audiences": ["public"], "allow_unclassified": True,
        "tests_visible": True, "prepare_pages": True, "demo": True, "sources": sources}), encoding="utf-8")
    board = _run(tmp_path, core_clone.workspace, _control("experiments_list", {}), location="")
    structured = board.named("project.core.view.publish")[0]["payload"]["answer"]["structuredContent"]
    assert structured["wiki"] == "fixture\n" and structured["sources"] == sources and structured["demo"] is True
    assert Path(structured["project_root"]) == fixture
    assert Path(structured["package_root"]) == package / "package"


# --- the viewer does not answer ---------------------------------------------------------------------------------------

def test_a_viewer_that_does_not_answer_is_killed_and_the_read_fails_timeout(tmp_path, package, core_clone, monkeypatch):
    (package / "mode").write_text("hang", encoding="utf-8")
    monkeypatch.setattr(cv, "CORE_VIEW_TIMEOUT_SECONDS", 2)
    board = _run(tmp_path, core_clone.workspace, _control("knowledge_search", {"query": "q"}))
    [fail] = board.named("project.core.view.fail")
    assert fail["payload"]["code"] == "core_view_timeout"
    pid = int((package / "started").read_text())
    # The shell wrapper execs python, so the pid is the viewer's own: killed and reaped.
    with pytest.raises(ProcessLookupError):
        os.kill(pid, 0)
    assert not board.named("project.core.view.publish")


def test_a_publish_the_board_refuses_is_logged_and_the_control_refused(tmp_path, package, core_clone, caplog):
    class RefusingBoard(Board):
        async def action(self, *, object_ref, action, payload):
            if action == "project.core.view.publish":
                self.calls.append({"object_ref": object_ref, "action": action, "payload": payload})
                raise DomainError("work_core_view_publish_rejected", "expired")
            return await super().action(object_ref=object_ref, action=action, payload=payload)

    caplog.set_level("INFO", logger="project_board.relay.core_view")
    board = RefusingBoard([_control("viewer_bootstrap")])
    adapter = _adapter(board, FakeField(tmp_path, location="git:applications/core"), core_clone.workspace)
    asyncio.run(adapter._pull_controls())  # noqa: SLF001
    [settle] = board.named("control.refuse")
    assert settle["payload"]["result"] == {"core_view": {"refused": "work_core_view_publish_rejected"}}
    assert any("outcome=refused code=work_core_view_publish_rejected step=publish" in r.getMessage()
               for r in caplog.records)


# --- capability and policy -------------------------------------------------------------------------------------------

def test_core_view_is_advertised_only_with_the_package_and_a_readable_core(tmp_path, package, core_clone, monkeypatch):
    def serves(location):
        return _adapter(Board([]), FakeField(tmp_path, location=location), core_clone.workspace)._serves_core_view()  # noqa: SLF001

    assert serves("git:applications/core") is True
    assert serves("") is False                    # no location: built-ins answer, but no Core is held here
    assert serves(None) is False                  # a board that never sent the section
    assert serves("git:applications/absent") is False   # state missing
    assert serves("git:kdcube/core") is False     # state not_cloned
    monkeypatch.setitem(sys.modules, "pm_center", None)
    assert serves("git:applications/core") is False


def test_a_host_that_allows_journal_views_allows_core_views(tmp_path):
    control = _control("viewer_version")
    open_host = _adapter(Board([]), FakeField(tmp_path, location=""), tmp_path)
    assert open_host._receiver_refusal(control) == ""  # noqa: SLF001
    closed = _adapter(Board([]), FakeField(tmp_path, location=""), tmp_path)
    closed.config.allowed_control_kinds = ("mail", "ping")
    assert closed._receiver_refusal(control) == "receiver_policy_control_kind_denied"  # noqa: SLF001
    assert "core.view" in relay_module.DEFAULT_CONTROL_KINDS
    assert "core.view" in host_config.DEFAULT_CONTROL_KINDS


def test_the_read_list_is_exactly_the_boards():
    assert cv.CORE_VIEW_TOOLS == frozenset({
        "viewer_version", "viewer_bootstrap", "knowledge_snapshot", "knowledge_browse", "knowledge_search",
        "knowledge_read", "knowledge_neighbours", "test_read", "test_history", "experiments_list", "experiment_view",
        "run_view", "artifact_read", "viewer_artifact_chunk",
        # Journals in PM Center (5 Dec 2026), as the board's list names them (applications #1612).
        "journal_search", "journal_read",
        # The changelog in PM Center (W1309), as the board's list names them.
        "changelog_days", "changelog_day", "changelog_picture", "changelog_film",
    })


def test_a_changelog_read_reaches_the_viewer_with_its_arguments_unchanged(tmp_path, package, core_clone):
    """W1309: New Features asks for one day by product and uri; the viewer gets exactly that."""
    asked = {"product": "project-board", "uri": "changelog:project-board/2026/12/09"}
    board = _run(tmp_path, core_clone.workspace, _control("changelog_day", asked))
    [publish] = board.named("project.core.view.publish")
    assert publish["payload"]["answer"]["structuredContent"]["arguments"] == asked


def test_a_changelog_write_or_unknown_tool_is_still_refused():
    """Only the three changelog reads were added: anything else named like them is refused before any run."""
    for tool in ("changelog_write", "changelog_publish", "changelog_days_all"):
        with pytest.raises(cv.CoreViewError) as refused:
            cv.parse_request({"request_id": "cv_0123456789abcdef", "tool": tool})
        assert refused.value.code == "core_view_tool_refused"


def test_a_journal_read_reaches_the_viewer_with_its_arguments_unchanged(tmp_path, package, core_clone):
    """Journals in PM Center: a page of entries by node and page number goes to the viewer as the console asked."""
    asked = {"node": "knowledge:ontology:product-tree/problem-board", "page": 2, "limit": 20}
    board = _run(tmp_path, core_clone.workspace, _control("journal_search", asked))
    [publish] = board.named("project.core.view.publish")
    assert publish["payload"]["answer"]["structuredContent"]["arguments"] == asked



def test_an_ssh_origin_is_refused_and_no_fetch_runs(core_clone, tmp_path):
    """W416: the Core is fetched with the owner's key over HTTPS, never with this machine's SSH key."""
    import asyncio as _asyncio
    from project_board.client import relay_core_view as module

    clone = core_clone.workspace / "applications"
    _git("remote", "set-url", "origin", "git@github.com:example/core.git", cwd=clone)
    with pytest.raises(module.CoreViewError) as refused:
        _asyncio.run(module.git_snapshot(clone=clone, core_path="core", state_root=tmp_path / "state",
                                         project_id="demo"))
    assert refused.value.code == "core_view_origin_not_https"
    assert "connect-project" in str(refused.value)



# --- W1068 custody B: the input arrives on the live channel only, held in memory, taken once ----------------------

def test_the_control_carries_no_input_and_the_pushed_one_is_taken_once(tmp_path, package, core_clone, caplog):
    secret = {"query": "private search words"}
    control = _control("knowledge_search", secret)
    assert "input" not in control["payload"] and control["payload"]["input_bytes"] > 0
    with caplog.at_level(logging.INFO):
        board = _run(tmp_path, core_clone.workspace, control)
    [publish] = board.named("project.core.view.publish")
    assert publish["payload"]["request_id"] == REQUEST_ID
    assert not cv.INPUT_STORE._held, "taken once, nothing left"  # noqa: SLF001
    logged = " ".join(r.getMessage() for r in caplog.records)
    assert "outcome=held" in logged and "outcome=taken" in logged
    assert "private search words" not in logged, "the input is never logged"


def test_a_push_that_arrives_late_is_waited_for_briefly():
    store = cv.InputStore()

    async def scenario():
        async def late():
            await asyncio.sleep(0.2)
            store.put(PROJECT_REF, REQUEST_ID, "knowledge_search", {"q": 1}, 10)

        task = asyncio.create_task(late())
        value = await store.take(PROJECT_REF, REQUEST_ID, "knowledge_search", wait=2.0)
        await task
        return value

    assert asyncio.run(scenario()) == {"q": 1}


def test_a_missing_expired_or_mismatched_input_fails_unavailable_with_a_code(caplog):
    clock = [100.0]
    store = cv.InputStore(ttl=60, clock=lambda: clock[0])
    with caplog.at_level(logging.WARNING), pytest.raises(cv.CoreViewError) as missing:
        asyncio.run(store.take(PROJECT_REF, REQUEST_ID, "knowledge_search", wait=0.1))
    assert missing.value.code == "core_view_input_unavailable"
    store.put(PROJECT_REF, REQUEST_ID, "knowledge_search", {"q": 1}, 10)
    clock[0] += 61
    with pytest.raises(cv.CoreViewError):
        asyncio.run(store.take(PROJECT_REF, REQUEST_ID, "knowledge_search", wait=0))
    store.put(PROJECT_REF, REQUEST_ID, "experiments_list", {"q": 1}, 10)
    with pytest.raises(cv.CoreViewError):
        asyncio.run(store.take(PROJECT_REF, REQUEST_ID, "knowledge_search", wait=0))
    logged = " ".join(r.getMessage() for r in caplog.records)
    for outcome in ("outcome=missing", "outcome=expired", "reason=tool_mismatch"):
        assert outcome in logged, outcome


def test_an_oversize_or_malformed_push_is_refused_and_another_projects_push_is_ignored(tmp_path, core_clone):
    with pytest.raises(cv.CoreViewError) as big:
        cv.input_event(_input_event("knowledge_search", {"q": "x" * (cv.INPUT_MAX_BYTES + 1)}))
    assert big.value.code == "core_view_input_too_large"
    with pytest.raises(cv.CoreViewError) as bad:
        cv.input_event(_input_event("knowledge_search", "not an object"))
    assert bad.value.code == "core_view_input_invalid"
    assert cv.input_event({"data": {"kind": "mail.available", "refs": {}}}) is None
    adapter = _adapter(Board([]), FakeField(tmp_path, location="git:applications/core"), core_clone.workspace)
    adapter._on_core_view_input(_input_event("knowledge_search", {"q": 1}, project_ref="work:project:other"))  # noqa: SLF001
    assert not cv.INPUT_STORE._held  # noqa: SLF001


def test_a_tool_that_takes_no_input_drops_any_held_copy(tmp_path, package, core_clone):
    cv.INPUT_STORE.put(PROJECT_REF, REQUEST_ID, "viewer_version", {"q": 1}, 10)
    board = _run(tmp_path, core_clone.workspace, _control("viewer_version"))
    assert board.named("project.core.view.publish")
    assert not cv.INPUT_STORE._held  # noqa: SLF001



def test_without_a_direct_route_nothing_is_sent_on_the_data_bus(tmp_path, package, core_clone, caplog):
    """W1068 custody review: the Data Bus ingress keeps commands in a retained stream, so an answer never takes it."""

    control = _control("viewer_version")
    board = Board([control])
    adapter = _adapter(board, FakeField(tmp_path, location="git:applications/core"), core_clone.workspace)
    adapter.core_view_direct = None
    with caplog.at_level(logging.WARNING):
        asyncio.run(adapter._pull_controls())  # noqa: SLF001
    assert not board.named("project.core.view.publish") and not board.named("project.core.view.fail")
    assert any("code=core_view_direct_unavailable step=answer" in r.getMessage() for r in caplog.records)


def test_an_unexpected_failure_logs_fixed_metadata_and_no_traceback(tmp_path, package, core_clone, caplog, monkeypatch):
    async def boom(*_args, **_kwargs):
        raise RuntimeError("secret answer text")

    monkeypatch.setattr(cv, "answer_read", boom)
    with caplog.at_level(logging.WARNING):
        board = _run(tmp_path, core_clone.workspace, _control("viewer_version"))
    [fail] = board.named("project.core.view.fail")
    assert fail["payload"]["code"] == "core_view_relay_error"
    text = " ".join(r.getMessage() for r in caplog.records)
    assert "error_type=RuntimeError" in text and "secret answer text" not in text
    assert not any(r.exc_info for r in caplog.records), "no traceback"


def test_the_supervisors_direct_call_uses_the_answered_projects_card(monkeypatch):
    from dataclasses import dataclass

    from project_board.client import cli

    @dataclass(frozen=True)
    class Channel:
        profile: str = "own"

        def profile_for(self, project_ref):
            return {"work:project:beta": "p-beta"}.get(project_ref, self.profile)

    seen = []

    async def fake_direct(*, config, channel, action, object_ref, payload):
        seen.append((channel.profile, action, object_ref, payload))
        return {"ok": True}

    monkeypatch.setattr(cli, "_coordinate_direct", fake_direct)
    supervisor = object.__new__(relay_module.ProblemBoardRelaySupervisor)
    call = supervisor._core_view_direct_call(object(), Channel())  # noqa: SLF001
    asyncio.run(call("work:project:beta", cv.PUBLISH_ACTION, {"request_id": REQUEST_ID}))
    asyncio.run(call("work:project:first", cv.FAIL_ACTION, {"request_id": REQUEST_ID}))
    assert [row[0] for row in seen] == ["p-beta", "own"]
    assert seen[0][1:3] == (cv.PUBLISH_ACTION, "work:project:beta")



def test_an_answer_and_a_failure_leave_only_by_the_direct_route(tmp_path, package, core_clone):
    board = _run(tmp_path, core_clone.workspace, _control("viewer_version"))
    assert board.via_direct == [cv.PUBLISH_ACTION]
    assert [row["action"] for row in board.calls if row["action"].startswith("project.core.view.")] == [cv.PUBLISH_ACTION]
    board = _run(tmp_path, core_clone.workspace, _control("knowledge_search"))
    assert board.via_direct == [cv.FAIL_ACTION]



def test_only_https_is_allowed_at_execution_whatever_a_url_rewrite_says(tmp_path, package, core_clone, monkeypatch):
    """Review of #1051: the transport is enforced by git itself, so an insteadOf to another transport fails."""

    assert cv.GIT_ALLOWED_PROTOCOLS != "https"  # the fixture widened it; the shipped value is https only
    monkeypatch.setattr(cv, "GIT_ALLOWED_PROTOCOLS", "https")
    board = _run(tmp_path, core_clone.workspace, _control("viewer_version"))
    [fail] = board.named("project.core.view.fail")
    assert fail["payload"]["code"] == "core_view_fetch_failed", "the rewritten file transport is refused"


def test_the_shipped_transport_is_https_only():
    # Read the shipped line (a reload would replace the module's classes under the other tests).
    source = Path(cv.__file__).read_text(encoding="utf-8")
    assert '\nGIT_ALLOWED_PROTOCOLS = "https"\n' in source


def test_an_origin_that_is_not_the_cards_repository_is_refused(tmp_path):
    async def run():
        return await cv.git_snapshot(clone=tmp_path, core_path="core", state_root=tmp_path / "state",
                                     project_id="demo", expected_repository="example/core")

    calls = []

    async def fake_git(args, *, cwd, token="", askpass=None, output=True):
        calls.append(args)
        return b"https://github.com/someone-else/core.git\n"

    import pytest as _pytest

    original = cv._git  # noqa: SLF001
    cv._git = fake_git  # noqa: SLF001
    try:
        with _pytest.raises(cv.CoreViewError) as refused:
            asyncio.run(run())
    finally:
        cv._git = original  # noqa: SLF001
    assert refused.value.code == "core_view_origin_mismatch"
    assert calls == [["config", "--get", "remote.origin.url"]], "nothing is fetched"


def test_a_cancelled_git_call_kills_and_reaps_its_child(tmp_path, monkeypatch):
    killed = []

    class Process:
        returncode = None

        async def communicate(self):
            await asyncio.sleep(30)

        def kill(self):
            killed.append("kill")
            self.returncode = -9

        async def wait(self):
            killed.append("wait")
            return -9

    async def spawn(*args, **kwargs):
        return Process()

    monkeypatch.setattr(cv.asyncio, "create_subprocess_exec", spawn)

    async def run():
        task = asyncio.create_task(cv._git(["fetch"], cwd=tmp_path))  # noqa: SLF001
        await asyncio.sleep(0.05)
        task.cancel()
        try:
            await task
        except asyncio.CancelledError:
            return "cancelled"

    assert asyncio.run(run()) == "cancelled"
    assert killed == ["kill", "wait"]



def test_a_rewrite_to_another_destination_is_refused_before_any_fetch(tmp_path, package, core_clone, monkeypatch):
    """Review of #1051 (codex-app): the destination git dials, after url.insteadOf, must be the card's repository."""

    monkeypatch.setattr(cv, "TEST_REWRITE_TARGETS", frozenset())  # the fixture's rewrite now counts as foreign
    board = _run(tmp_path, core_clone.workspace, _control("viewer_version"))
    [fail] = board.named("project.core.view.fail")
    assert fail["payload"]["code"] == "core_view_origin_mismatch"


def test_a_github_origin_the_card_does_not_list_is_never_fetched(tmp_path):
    calls = []

    async def fake_git(args, *, cwd, token="", askpass=None, output=True):
        calls.append(args)
        return b"https://github.com/example/core.git\n"

    original = cv._git  # noqa: SLF001
    cv._git = fake_git  # noqa: SLF001
    try:
        with pytest.raises(cv.CoreViewError) as refused:
            asyncio.run(cv.git_snapshot(clone=tmp_path, core_path="core", state_root=tmp_path / "s", project_id="demo"))
    finally:
        cv._git = original  # noqa: SLF001
    assert refused.value.code == "core_view_origin_unlisted"
    assert calls == [["config", "--get", "remote.origin.url"]]



def test_a_second_rewrite_of_the_verified_address_is_refused_before_any_fetch(tmp_path, package, core_clone):
    """Review of #1051 (codex-app): git must resolve the verified address to itself, so nothing rewrites it again."""

    clone = core_clone.workspace / "applications"
    effective = subprocess.run(["git", "remote", "get-url", "origin"], cwd=clone, check=True,
                               capture_output=True, text=True).stdout.strip()
    _git("config", f"url.{tmp_path / 'elsewhere.git'}.insteadOf", effective, cwd=clone)
    board = _run(tmp_path, core_clone.workspace, _control("viewer_version"))
    [fail] = board.named("project.core.view.fail")
    assert fail["payload"]["code"] == "core_view_origin_mismatch"


def test_one_read_of_the_cards_repositories_binds_the_fetch_and_the_github_key(tmp_path, package, core_clone,
                                                                                monkeypatch):
    """Review of #1051 (codex-app): the key is issued for the same repository the fetch is bound to, from one read;
    the network calls dial the verified address, never the name origin."""

    issued = []
    dialed = []
    real_git = cv._git  # noqa: SLF001

    async def recording_git(args, **kwargs):
        if args[0] in {"ls-remote", "fetch"}:
            dialed.append(list(args))
        return await real_git(args, **kwargs)

    monkeypatch.setattr(cv, "_git", recording_git)

    async def github_key(project_ref, repository):
        issued.append((project_ref, repository))
        return SimpleNamespace(token="")

    board = Board([_control("viewer_version")])
    field = FakeField(tmp_path, location="git:applications/core")
    adapter = _adapter(board, field, core_clone.workspace)
    adapter.client.github_key = github_key
    asyncio.run(adapter._pull_controls())  # noqa: SLF001
    assert board.named("project.core.view.publish")
    assert field.repository_reads == 1
    assert issued == [(PROJECT_REF, "example/core")]
    assert dialed and all("origin" not in call for call in dialed)


def test_an_orphaned_input_expires_on_time_with_no_later_put_or_take(caplog):
    """Review of #1051 (codex-app): an idle process holds a pushed input no longer than its TTL."""

    caplog.set_level("INFO", logger="project_board.relay.core_view")

    async def scenario():
        store = cv.InputStore(ttl=0.05)
        store.put(PROJECT_REF, REQUEST_ID, "knowledge_search", {"query": "secret words"}, 24)
        await asyncio.sleep(0.3)  # nothing else touches the store
        return store

    store = asyncio.run(scenario())
    assert store._held == {} and store._timers == {}  # noqa: SLF001
    assert "outcome=expired code=core_view_input_expired" in caplog.text
    assert "secret words" not in caplog.text


def test_a_taken_or_dropped_input_cancels_its_timer():
    async def scenario():
        store = cv.InputStore(ttl=60)
        store.put(PROJECT_REF, REQUEST_ID, "knowledge_search", {"query": "q"}, 12)
        store.put(PROJECT_REF, "other", "knowledge_search", {"query": "q"}, 12)
        timers = dict(store._timers)  # noqa: SLF001
        await store.take(PROJECT_REF, REQUEST_ID, "knowledge_search", wait=0)
        store.drop(PROJECT_REF, "other")
        return store, timers

    store, timers = asyncio.run(scenario())
    assert len(timers) == 2 and all(timer.cancelled() for timer in timers.values())
    assert store._held == {} and store._timers == {}  # noqa: SLF001


def test_a_console_input_leaves_no_copy_in_the_data_bus_event_queue(tmp_path):
    """Review of #1051 (codex-app): the input hook consumes the push, so the client's generic queue never holds it;
    any other push is still queued for wait_for_event."""

    from app_foundation.data_bus.client import FederatedDataBusClient

    async def scenario():
        client = FederatedDataBusClient.__new__(FederatedDataBusClient)
        client._events = asyncio.Queue(maxsize=8)  # noqa: SLF001
        client._event_hooks = {}  # noqa: SLF001
        adapter = _adapter(Board([]), FakeField(tmp_path, location=None), tmp_path)
        client.set_event_hook("input", adapter._on_core_view_input)  # noqa: SLF001
        client._queue_event(_input_event("knowledge_search", {"query": "q"}))  # noqa: SLF001
        client._queue_event(_input_event("knowledge_search", {"query": "q"}, project_ref="work:project:other-1"))  # noqa: SLF001
        client._queue_event(_input_event("knowledge_search", "not an object"))  # noqa: SLF001 - refused, still consumed
        assert client._events.empty()  # noqa: SLF001
        client._queue_event({"type": "problem_board.worker.event.v1", "data": {"kind": "control.available"}})  # noqa: SLF001
        assert client._events.qsize() == 1  # noqa: SLF001
        return await cv.INPUT_STORE.take(PROJECT_REF, REQUEST_ID, "knowledge_search", wait=0)

    assert asyncio.run(scenario()) == {"query": "q"}


def test_a_stale_timer_never_expires_a_newer_input_for_the_same_read():
    """A timer queued before a re-put (or firing a clock tick early) expires only the entry it was set for."""

    clock = [100.0]
    store = cv.InputStore(ttl=60, clock=lambda: clock[0])
    store.put(PROJECT_REF, REQUEST_ID, "knowledge_search", {"query": "old"}, 12)
    first_until = store._held[(PROJECT_REF, REQUEST_ID)][0]  # noqa: SLF001
    clock[0] = 130.0
    store.put(PROJECT_REF, REQUEST_ID, "knowledge_search", {"query": "new"}, 12)
    store._expire_one((PROJECT_REF, REQUEST_ID), first_until)  # noqa: SLF001
    assert store._held[(PROJECT_REF, REQUEST_ID)][2] == {"query": "new"}  # noqa: SLF001



# --- Project Core 0.2.2: pinned reads (applications #1237, "Read at Git commits") ------------------------------------

def test_pins_are_used_exactly_when_the_package_names_the_capability(monkeypatch):
    module = types.ModuleType("pm_center")
    monkeypatch.setitem(sys.modules, "pm_center", module)
    assert cv.pins_supported() is False  # 0.2.1: no capabilities()
    module.capabilities = lambda: ()  # type: ignore[attr-defined]
    assert cv.pins_supported() is False
    module.capabilities = lambda: ("source_pins",)  # type: ignore[attr-defined]
    assert cv.pins_supported() is True
    module.capabilities = lambda: (_ for _ in ()).throw(RuntimeError("broken"))  # type: ignore[attr-defined]
    assert cv.pins_supported() is False


def test_a_pinned_read_names_the_fetched_commit_and_the_relay_extracts_nothing(tmp_path, package, core_clone,
                                                                               monkeypatch):
    package_module = sys.modules["pm_center"]
    monkeypatch.setattr(package_module, "capabilities", lambda: ("source_pins",), raising=False)
    clone = core_clone.workspace / "applications"
    # A dirty project.yaml in the working tree must not reach the viewer: the settings come from the commit.
    (clone / "core" / "data" / "project.yaml").write_text("viewer:\n  tests_visible: false\n", encoding="utf-8")
    board = _run(tmp_path, core_clone.workspace, _control("knowledge_search", {"query": "q"}))
    [publish] = board.named("project.core.view.publish")
    assert publish["payload"]["source_commit"] == core_clone.newest
    seen = publish["payload"]["answer"]["structuredContent"]
    assert seen["wiki"] == "newest\n"  # read from the pinned commit, not the dirty working tree
    assert seen["tests_visible"] is True
    assert seen["source_pins"] == {"core": {"repository": "applications", "commit": core_clone.newest,
                                            "path": "core"}}
    assert seen["repositories"] == {"applications": str(clone.resolve())}
    assert seen["project_root"] == str((clone / "core").resolve())
    snapshot_root = Path(seen["snapshot_root"])
    assert snapshot_root.is_absolute() and snapshot_root.name == PROJECT_ID
    assert snapshot_root.stat().st_mode & 0o777 == 0o700
    state = snapshot_root.parent.parent
    assert not (state / "snapshots").exists()  # no archive extracted


def test_a_pinned_read_keeps_every_origin_binding(tmp_path, package, core_clone, monkeypatch):
    monkeypatch.setattr(sys.modules["pm_center"], "capabilities", lambda: ("source_pins",), raising=False)
    monkeypatch.setattr(cv, "TEST_REWRITE_TARGETS", frozenset())  # the fixture's rewrite now counts as foreign
    board = _run(tmp_path, core_clone.workspace, _control("viewer_version"))
    [fail] = board.named("project.core.view.fail")
    assert fail["payload"]["code"] == "core_view_origin_mismatch"


def test_without_the_capability_the_archive_route_is_unchanged(tmp_path, package, core_clone):
    board = _run(tmp_path, core_clone.workspace, _control("knowledge_search", {"query": "q"}))
    [publish] = board.named("project.core.view.publish")
    seen = publish["payload"]["answer"]["structuredContent"]
    assert seen["wiki"] == "newest\n" and seen["source_pins"] is None and seen["snapshot_root"] is None


def test_a_pin_label_that_is_not_plain_is_refused_before_any_git_call(tmp_path, monkeypatch):
    calls = []

    async def fake_git(args, **kwargs):
        calls.append(args)
        return b""

    monkeypatch.setattr(cv, "_git", fake_git)
    with pytest.raises(cv.CoreViewError) as refused:
        asyncio.run(cv.git_pin(clone=tmp_path, core_path="core", state_root=tmp_path / "s", project_id="demo",
                               label="../elsewhere"))
    assert refused.value.code == "core_view_location_invalid" and calls == []



def test_a_console_input_pushed_before_its_adapter_registers_is_dropped_not_queued(tmp_path, caplog):
    """Review of #1051 (codex-app, 02:39Z): at startup or reconnect the guard set before connect consumes the
    push; once the project's adapter registers (the real hook), the input is held as usual."""

    from app_foundation.data_bus.client import FederatedDataBusClient

    caplog.set_level("INFO", logger="project_board.relay.core_view")

    async def scenario():
        client = FederatedDataBusClient.__new__(FederatedDataBusClient)
        client._events = asyncio.Queue(maxsize=8)  # noqa: SLF001
        client._event_hooks = {}  # noqa: SLF001
        cv.guard_input_events(client)
        # Before any adapter: dropped with code and size, never queued, never held.
        client._queue_event(_input_event("knowledge_search", {"query": "early words"}))  # noqa: SLF001
        client._queue_event(_input_event("knowledge_search", "not an object"))  # noqa: SLF001
        assert client._events.empty() and cv.INPUT_STORE._held == {}  # noqa: SLF001
        # The adapter registers its real hook on this client (as its constructor does).
        adapter = _adapter(Board([]), FakeField(tmp_path, location=None), tmp_path)
        client.set_event_hook(f"{cv.INPUT_HOOK_PREFIX}{PROJECT_REF}", adapter._on_core_view_input)  # noqa: SLF001
        caplog.clear()
        client._queue_event(_input_event("knowledge_search", {"query": "q"}))  # noqa: SLF001
        assert client._events.empty()  # noqa: SLF001
        assert "core_view_input_unregistered" not in caplog.text
        held = await cv.INPUT_STORE.take(PROJECT_REF, REQUEST_ID, "knowledge_search", wait=0)
        # Any other push still reaches wait_for_event.
        client._queue_event({"type": "problem_board.worker.event.v1", "data": {"kind": "control.available"}})  # noqa: SLF001
        return held, client._events.qsize()  # noqa: SLF001

    held, queued = asyncio.run(scenario())
    assert held == {"query": "q"} and queued == 1


def test_the_guard_logs_each_early_drop_with_its_code_and_never_the_input(caplog):
    from app_foundation.data_bus.client import FederatedDataBusClient

    caplog.set_level("INFO", logger="project_board.relay.core_view")
    client = FederatedDataBusClient.__new__(FederatedDataBusClient)
    client._events = asyncio.Queue(maxsize=8)  # noqa: SLF001
    client._event_hooks = {}  # noqa: SLF001
    cv.guard_input_events(client)
    client._queue_event(_input_event("knowledge_search", {"query": "early words"}))  # noqa: SLF001
    client._queue_event(_input_event("knowledge_search", "not an object"))  # noqa: SLF001
    assert "outcome=dropped code=core_view_input_unregistered" in caplog.text
    assert "outcome=dropped code=core_view_input_invalid" in caplog.text
    assert "early words" not in caplog.text


def test_every_card_socket_is_guarded_before_it_connects():
    """The guard is set in open_bus before bus.connect(), so no event can arrive before it."""

    import inspect

    from project_board.client import cli

    source = inspect.getsource(cli)
    guard = source.index("guard_input_events(bus)")
    connect = source.index("await bus.connect()", guard - 2000)
    assert guard < connect and source.count("await bus.connect()") == 1



def _guarded_client(tmp_path, *, with_adapter):
    from app_foundation.data_bus.client import FederatedDataBusClient

    client = FederatedDataBusClient.__new__(FederatedDataBusClient)
    client._events = asyncio.Queue(maxsize=8)  # noqa: SLF001
    client._event_hooks = {}  # noqa: SLF001
    cv.guard_input_events(client)
    if with_adapter:
        adapter = _adapter(Board([]), FakeField(tmp_path, location=None), tmp_path)
        client.set_event_hook(f"{cv.INPUT_HOOK_PREFIX}{PROJECT_REF}", adapter._on_core_view_input)  # noqa: SLF001
    return client


@pytest.mark.parametrize("with_adapter", [False, True])
def test_an_input_that_cannot_be_measured_is_consumed_and_never_queued(tmp_path, caplog, with_adapter):
    """Review of #1051 (codex-app, 03:06Z): a lone surrogate makes the UTF-8 sizing raise UnicodeEncodeError."""

    caplog.set_level("INFO", logger="project_board.relay.core_view")
    client = _guarded_client(tmp_path, with_adapter=with_adapter)
    client._queue_event(_input_event("knowledge_search", {"query": "bad \ud800 words"}))  # noqa: SLF001
    assert client._events.empty() and cv.INPUT_STORE._held == {}  # noqa: SLF001
    assert "core_view_input_invalid" in caplog.text and "bad" not in caplog.text
    client._queue_event({"type": "problem_board.worker.event.v1", "data": {"kind": "control.available"}})  # noqa: SLF001
    assert client._events.qsize() == 1  # noqa: SLF001


@pytest.mark.parametrize("with_adapter", [False, True])
def test_any_parser_failure_still_consumes_a_console_input(tmp_path, monkeypatch, caplog, with_adapter):
    """A mocked parser failure outside CoreViewError (RecursionError): both hooks still consume the push, and
    neither fails (a failing hook would log a traceback)."""

    caplog.set_level("WARNING")

    def broken(event):
        raise RecursionError("deep")

    monkeypatch.setattr(cv, "input_event", broken)
    client = _guarded_client(tmp_path, with_adapter=with_adapter)
    client._queue_event(_input_event("knowledge_search", {"query": "q"}))  # noqa: SLF001
    assert client._events.empty()  # noqa: SLF001
    assert "hook failed" not in caplog.text and "Traceback" not in caplog.text
    assert all(record.exc_info is None for record in caplog.records)
    client._queue_event({"type": "problem_board.worker.event.v1", "data": {"kind": "control.available"}})  # noqa: SLF001
    assert client._events.qsize() == 1  # noqa: SLF001


def test_is_input_event_never_raises():
    class Hostile(dict):
        def get(self, key, default=None):
            raise RuntimeError("hostile")

    assert cv.is_input_event(_input_event("knowledge_search", {"query": "q"})) is True
    assert cv.is_input_event({"data": {"kind": "control.available"}}) is False
    assert cv.is_input_event(Hostile()) is False and cv.is_input_event(None) is False


def test_a_sizing_failure_is_a_named_invalid_input():
    with pytest.raises(cv.CoreViewError) as refused:
        cv.input_event(_input_event("knowledge_search", {"query": "bad \ud800"}))
    assert refused.value.code == "core_view_input_invalid" and refused.value.__cause__ is None



# --- a Project Core that cannot serve the console (0.2.1: no console fixture) --------------------------------------

def test_a_package_without_the_console_fixture_is_too_old_and_core_view_is_not_advertised(package, caplog):
    """W1068 (found on a live host, 3 Dec): the 0.2.1 viewer refuses the package as a project
    (unsafe_path), so the relay never advertises core-view for it and says why, once."""

    import shutil

    caplog.set_level("INFO", logger="project_board.relay.core_view")
    shutil.rmtree(package / "package" / "fixtures")
    cv._PACKAGE_REFUSALS_LOGGED.clear()  # noqa: SLF001
    with pytest.raises(cv.CoreViewError) as refused:
        cv.package_paths()
    assert refused.value.code == "core_view_package_too_old"
    assert cv.package_available() is False and cv.package_available() is False
    lines = [r.getMessage() for r in caplog.records if "not advertised" in r.getMessage()]
    assert lines == ["Problem Board core view not advertised code=core_view_package_too_old step=package"]


def test_a_console_read_on_a_too_old_package_fails_with_that_code(tmp_path, package, core_clone):
    import shutil

    shutil.rmtree(package / "package" / "fixtures")
    board = _run(tmp_path, core_clone.workspace, _control("viewer_version"), location="")
    [fail] = board.named("project.core.view.fail")
    assert fail["payload"]["code"] == "core_view_package_too_old"
    assert not (package / "started").exists(), "the viewer was never started"



@pytest.mark.parametrize("content", ["[1, 2]", "not json", '"a string"'])
def test_a_console_fixture_that_is_not_a_readable_object_is_too_old_too(package, content):
    """Review of #1062: the capability gate and the built-in source share one check, so they never disagree."""

    (package / "package" / "fixtures" / "console" / "viewer.json").write_text(content, encoding="utf-8")
    assert cv.package_available() is False
    with pytest.raises(cv.CoreViewError) as refused:
        cv.package_paths()
    assert refused.value.code == "core_view_package_too_old"


def test_a_controls_age_is_read_from_its_created_at():
    from datetime import datetime, timezone

    now = datetime(2026, 12, 4, 19, 0, 5, tzinfo=timezone.utc)
    assert cv.control_age_ms("2026-12-04T19:00:00Z", now=now) == 5000
    assert cv.control_age_ms("2026-12-04T19:00:00.500000+00:00", now=now) == 4500
    assert cv.control_age_ms("", now=now) is None
    assert cv.control_age_ms("not a time", now=now) is None


def test_a_burst_of_reads_shares_one_fetch_and_a_stale_one_fetches_again(tmp_path, monkeypatch):
    import asyncio

    calls = []

    async def fake_fetch(**kwargs):
        calls.append(kwargs["project_id"])
        await asyncio.sleep(0.01)
        return "a" * 40, "main"

    monkeypatch.setattr(cv, "_fetch_newest", fake_fetch)
    now = [100.0]
    monkeypatch.setattr(cv, "_clock", lambda: now[0])
    args = dict(clone=tmp_path, core_path="core", state_root=tmp_path, project_id="p1", token=None,
                expected_repository="owner/repo")

    async def burst():
        return await asyncio.gather(*[cv._fetch_newest_for_reads(**args) for _ in range(4)])  # noqa: SLF001

    assert asyncio.run(burst()) == [("a" * 40, "main")] * 4
    assert calls == ["p1"], "four concurrent reads, one fetch"
    now[0] += cv.FETCH_FRESH_SECONDS + 1
    asyncio.run(cv._fetch_newest_for_reads(**args))  # noqa: SLF001
    assert calls == ["p1", "p1"], "after the window, the next read fetches again"


def test_a_failed_fetch_is_never_kept(tmp_path, monkeypatch):
    import asyncio

    outcomes = [cv.CoreViewError("core_view_git_failed", "no", step="snapshot"), ("b" * 40, "main")]

    async def fake_fetch(**kwargs):
        result = outcomes.pop(0)
        if isinstance(result, Exception):
            raise result
        return result

    monkeypatch.setattr(cv, "_fetch_newest", fake_fetch)
    args = dict(clone=tmp_path, core_path="core", state_root=tmp_path, project_id="p1", token=None,
                expected_repository="owner/repo")
    with pytest.raises(cv.CoreViewError):
        asyncio.run(cv._fetch_newest_for_reads(**args))  # noqa: SLF001
    assert asyncio.run(cv._fetch_newest_for_reads(**args)) == ("b" * 40, "main")  # noqa: SLF001


def test_a_failed_fetch_after_the_window_keeps_serving_the_last_good_commit(tmp_path, monkeypatch, caplog):
    import asyncio

    outcomes = [("a" * 40, "main"), cv.CoreViewError("core_view_fetch_failed", "no", step="snapshot"),
                ("b" * 40, "main")]

    async def fake_fetch(**kwargs):
        result = outcomes.pop(0)
        if isinstance(result, Exception):
            raise result
        return result

    monkeypatch.setattr(cv, "_fetch_newest", fake_fetch)
    now = [100.0]
    monkeypatch.setattr(cv, "_clock", lambda: now[0])
    args = dict(clone=tmp_path, core_path="core", state_root=tmp_path, project_id="p1", token=None,
                expected_repository="owner/repo")
    read = lambda: asyncio.run(cv._fetch_newest_for_reads(**args))  # noqa: E731, SLF001
    assert read() == ("a" * 40, "main")
    now[0] += cv.FETCH_FRESH_SECONDS + 1
    with caplog.at_level("WARNING"):
        assert read() == ("a" * 40, "main"), "the network failed: the last good commit keeps serving"
    [line] = [r.getMessage() for r in caplog.records if "core view fetch" in r.getMessage()]
    assert "code=core_view_fetch_failed_serving_last cause=core_view_fetch_failed" in line and "kept_age_ms=31000" in line
    assert read() == ("b" * 40, "main"), "the next read tried again and the new commit replaced it"


def test_a_refusal_about_the_copy_itself_is_never_masked_by_a_kept_commit(tmp_path, monkeypatch):
    import asyncio

    outcomes = [("a" * 40, "main"), cv.CoreViewError("core_view_origin_mismatch", "no", step="snapshot")]

    async def fake_fetch(**kwargs):
        result = outcomes.pop(0)
        if isinstance(result, Exception):
            raise result
        return result

    monkeypatch.setattr(cv, "_fetch_newest", fake_fetch)
    now = [100.0]
    monkeypatch.setattr(cv, "_clock", lambda: now[0])
    args = dict(clone=tmp_path, core_path="core", state_root=tmp_path, project_id="p1", token=None,
                expected_repository="owner/repo")
    asyncio.run(cv._fetch_newest_for_reads(**args))  # noqa: SLF001
    now[0] += cv.FETCH_FRESH_SECONDS + 1
    with pytest.raises(cv.CoreViewError) as refused:
        asyncio.run(cv._fetch_newest_for_reads(**args))  # noqa: SLF001
    assert refused.value.code == "core_view_origin_mismatch"


def test_the_viewer_gets_only_the_pins_it_takes(tmp_path):
    """The viewer decodes its configuration strictly and its pins are core and results only: a linked repository's
    pin ended it at start ("unknown field") and every PM Center read failed (seen 5 Dec 2026)."""

    source = cv.CoreSource(project_root=tmp_path, source_commit="c" * 40, builtin=False, config_base={},
                           source_pins={"core": {"repository": "core", "commit": "c" * 40, "path": "pm"},
                                        "results": {"repository": "core", "commit": "c" * 40, "path": "results"},
                                        "linked": {"repository": "linked", "commit": "d" * 40, "path": ""}},
                           repositories={"core": "/clones/core", "linked": "/clones/linked"},
                           snapshot_root=str(tmp_path / "pins"))
    config = cv.viewer_config(source, tmp_path / "package")
    assert set(config["source_pins"]) == {"core", "results"}
    assert config["repositories"] == {"core": "/clones/core", "linked": "/clones/linked"}


def test_a_project_that_does_not_name_tests_visible_shows_its_tests():
    # W1166: the settings schema's default is true; left unset, the viewer hid every test (Quickstart read 0)
    from project_board.client.relay_core_view import _config_from_settings

    assert _config_from_settings({"name": "demo"})["tests_visible"] is True
    assert _config_from_settings({"viewer": {"sources": []}})["tests_visible"] is True
    assert _config_from_settings({"viewer": {"tests_visible": False}})["tests_visible"] is False
    assert _config_from_settings({"viewer": {"tests_visible": "no"}})["tests_visible"] is True


def test_an_unreadable_capabilities_probe_sends_no_machine_and_says_so_once(monkeypatch, caplog):
    # W1165 review of #1179: an unreadable probe sends no machine description; a guide kept on this machine would then
    # be refused with no hint why, so the probe says it once.
    def broken(_name):
        raise RuntimeError("unreadable")

    monkeypatch.setattr(cv.importlib, "import_module", broken)
    monkeypatch.setattr(cv, "_MACHINE_PROBE_LOGGED", False)
    caplog.set_level(logging.WARNING, logger="project_board.relay.core_view")
    assert cv.machine_supported() is False and cv.machine_supported() is False
    assert caplog.text.count("outcome=unsupported code=capabilities_unreadable step=probe capability=machine") == 1



def test_a_knowledge_read_without_an_index_pin_gets_the_one_the_viewer_serves(tmp_path, package, core_clone):
    """W1218: an agent's pb worker knowledge can't know the index pin; the serving machine reads it with
    viewer_bootstrap in the same viewer session and sends the read with it, as the console does."""
    board = _run(tmp_path, core_clone.workspace, _control("knowledge_search", {"query": "headers", "limit": 3}))
    [publish] = board.named("project.core.view.publish")
    arguments = publish["payload"]["answer"]["structuredContent"]["arguments"]
    assert arguments == {"query": "headers", "limit": 3, "index": {"path": "fake-index.json", "sha256": "0" * 64}}
    assert (package / "booted").exists()


@pytest.mark.parametrize("pin,kept", [
    ({"path": "knowledge-query/abc/manifest.json", "sha256": "a" * 64}, True),
    ({"path": "/etc/manifest.json", "sha256": "a" * 64}, False),
    ({"path": "knowledge-query/../../x.json", "sha256": "a" * 64}, False),
    ({"path": "knowledge-query/abc/manifest.json", "sha256": "short"}, False),
    ({"path": "", "sha256": "a" * 64}, False),
    ("not a pin", False),
])
def test_only_an_index_pin_of_the_viewers_own_shape_is_passed_on(pin, kept):
    """A note on #1323: the pin the bootstrap names is checked before an agent's read carries it."""
    from project_board.client import relay_core_view as rcv

    got = rcv._bootstrap_index({"structuredContent": {"index": pin}})
    assert (got == {"path": pin["path"], "sha256": pin["sha256"]}) if kept else got is None
