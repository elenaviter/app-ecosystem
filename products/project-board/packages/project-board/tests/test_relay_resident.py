"""W1082 serving design v3: the resident answers PM Center console reads with no agent session.

The board is a fake ``call``; the viewer is the fake MCP server and ``pm_center`` the stub package from the
core-view tests. github.com is played by a local bare repository through a global ``url.insteadOf`` (a file
transport), because the resident creates its own clones and no agent clone exists to configure.
"""

from __future__ import annotations

import asyncio
import contextlib
import json
import os
import logging
import shutil
import subprocess
from pathlib import Path
from types import SimpleNamespace
from typing import Any

import pytest

from project_board.client import relay_core_view as cv
from project_board.client import relay_resident as rr
from project_board.contract.errors import DomainError
from project_board.contract.resident_view import RESIDENT_VIEW_INPUT_EVENT

from test_relay_core_view import _REWRITE_TARGETS, _commit, _git, package  # noqa: F401 - the stub package fixture

PROJECT_ID = "synthetic-resident-0a1b2c3d"
PROJECT_REF = "work:project:" + PROJECT_ID
HOST = "host-0123456789ab"
REQUEST_ID = "cv_" + "0123456789abcdef" * 2


@pytest.fixture(autouse=True)
def _transport(monkeypatch):
    monkeypatch.setattr(cv, "GIT_ALLOWED_PROTOCOLS", "https:file")
    monkeypatch.setattr(cv, "TEST_REWRITE_TARGETS", _REWRITE_TARGETS)


@pytest.fixture()
def remotes(tmp_path, monkeypatch):
    """Two GitHub repositories played by bare repositories: the Core's and one linked repository."""

    home = tmp_path / "home"
    home.mkdir()
    monkeypatch.setenv("HOME", str(home))
    monkeypatch.delenv("XDG_CONFIG_HOME", raising=False)
    rewrites = []
    made = {}
    for name, files in (("core", {"pm/data/project.yaml": "name: qs\nviewer:\n  tests_visible: true\n",
                                  "pm/data/wiki/start.md": "first\n"}),
                        ("linked", {"README.md": "linked\n"})):
        remote = tmp_path / f"{name}.git"
        _git("init", "-q", "--bare", "-b", "main", str(remote), cwd=tmp_path)
        seed = tmp_path / f"seed-{name}"
        _git("clone", "-q", str(remote), str(seed), cwd=tmp_path)
        _git("checkout", "-q", "-b", "main", cwd=seed)
        commit = _commit(seed, files, "first")
        https = f"https://github.com/example/{name}.git"
        rewrites.append(f'[url "{remote}"]\n\tinsteadOf = {https}\n')
        _REWRITE_TARGETS.add(str(remote))
        made[name] = SimpleNamespace(remote=remote, seed=seed, commit=commit)
    # The resident's own git (relay_core_view._git) reads the global config of this HOME only.
    (home / ".gitconfig").write_text("".join(rewrites), encoding="utf-8")
    return made



@pytest.fixture(autouse=True)
def _no_github_api(monkeypatch):
    """The size read never leaves the test: GitHub reports a small repository."""

    monkeypatch.setattr(rr, "github_repository_bytes", lambda _repository, _key: 1024)


def _answer(revision=3, *, knowledge=None, repositories=None, token="t1"):
    # The board's MCP surface answers under "object" (services/worker_operations.py, dispatch_worker_operation).
    return {"ok": True, "operation": rr.REGISTER_ACTION, "object": {
        "operation": rr.REGISTER_ACTION, "project_ref": PROJECT_REF, "host_id": HOST, "card_revision": revision,
        "lease_seconds": 90, "renew_after_seconds": 30, "lease_expires_at": "2026-12-04T13:00:00Z",
        "renew_token": token,
        "knowledge": knowledge if knowledge is not None else {
            "location": "repo:core/pm", "release": "", "kind": "git", "alias": "core",
            "repository": "example/core", "host": "", "path": "pm"},
        "repositories": repositories if repositories is not None else [
            {"alias": "core", "repository": "example/core", "url": "https://github.com/example/core.git",
             "role": "work"},
            {"alias": "linked", "repository": "example/linked", "url": "https://github.com/example/linked.git",
             "role": "work"}],
        "repositories_revision": 1}}


class Board:
    def __init__(self, answers=None) -> None:
        self.calls: list[tuple[str, dict[str, Any]]] = []
        self.answers = list(answers or [_answer()])

    async def __call__(self, action, payload):
        self.calls.append((action, dict(payload)))
        if action == rr.REGISTER_ACTION:
            answer = self.answers.pop(0) if len(self.answers) > 1 else self.answers[0]
            if isinstance(answer, BaseException):
                raise answer
            return answer
        return {"ok": True, "operation": action, "object": {"state": "answered"}}


def _server(tmp_path, board, **kwargs):
    return rr.ResidentServer(project_ref=PROJECT_REF, host_id=HOST, call=board, token_for=lambda repo: None,
                             state_root=tmp_path / "state", **kwargs)


def _push(tool="knowledge_read", inputs=None, *, revision="3", project_ref=PROJECT_REF, request_id=REQUEST_ID):
    return {"type": "problem_board.worker.event.v1",
            "data": {"schema": "problem_board.worker.event.v1", "kind": RESIDENT_VIEW_INPUT_EVENT,
                     "worker_ref": "", "worker_name": "",
                     "refs": {"request_id": request_id, "project_ref": project_ref, "card_revision": revision},
                     "payload": {"tool": tool, "input": inputs if inputs is not None else {"path": "start"}}}}


# --- configuration ---------------------------------------------------------------------------------------------

def test_residents_file_round_trip(tmp_path):
    config = tmp_path / "relay.json"
    config.write_text("{}", encoding="utf-8")
    assert rr.load_residents(config) == ()
    rr.set_resident(config, project_ref=PROJECT_REF, profile="problem-board-resident-aaaa")
    rr.set_resident(config, project_ref=PROJECT_REF, profile="problem-board-resident-bbbb")
    assert rr.load_residents(config) == (rr.ResidentConfig(PROJECT_REF, "problem-board-resident-bbbb"),)
    assert rr.remove_resident(config, project_ref=PROJECT_REF) is True
    assert rr.load_residents(config) == ()
    with pytest.raises(DomainError) as refused:
        rr.set_resident(config, project_ref="not-a-project-ref", profile="x")
    assert refused.value.code == "work_resident_project_invalid"


def test_profile_name_is_per_host_target_and_project():
    one = rr.resident_profile_name(HOST, "scope", PROJECT_REF)
    assert one.startswith("problem-board-resident-") and one == rr.resident_profile_name(HOST, "scope", PROJECT_REF)
    assert one != rr.resident_profile_name("host-other", "scope", PROJECT_REF)
    assert one != rr.resident_profile_name(HOST, "scope", "work:project:other")


def test_client_metadata_names_no_worker():
    config = SimpleNamespace(bundle_id="problem-board@1-0", target_id="t", host_id=HOST, host_label="spark1",
                             relay_id="relay-" + HOST)
    metadata = rr.resident_client_metadata(config, PROJECT_REF)
    assert metadata["kdcube_authorization_profile"] == "resident"
    assert metadata["kdcube_machine_id"] == HOST and metadata["kdcube_project_ref"] == PROJECT_REF
    assert not any(key in metadata for key in ("kdcube_worker_id", "kdcube_agent_id", "kdcube_agent_session_id"))


# --- the lease --------------------------------------------------------------------------------------------------

def test_register_then_renew_with_the_returned_token(tmp_path):
    board = Board([_answer(token="t1"), _answer(token="t2")])
    server = _server(tmp_path, board)
    first = asyncio.run(server.register())
    assert first.card_revision == 3 and first.renew_after_seconds == 30
    asyncio.run(server.register())
    assert board.calls[0] == (rr.REGISTER_ACTION, {"host_id": HOST, "places": []})
    assert board.calls[1] == (rr.REGISTER_ACTION, {"host_id": HOST, "places": [], "renew_token": "t1"})
    assert server.lease.renew_token == "t2"


def test_a_refusal_clears_the_lease_and_keeps_its_code(tmp_path, caplog):
    conflict = DomainError("work_core_view_resident_conflict", "Another machine serves it.", status=409,
                           details={"lease_expires_at": "2026-12-04T13:00:00Z"})
    board = Board([_answer(), conflict])
    server = _server(tmp_path, board)
    asyncio.run(server.register())
    caplog.set_level(logging.WARNING, logger="project_board.relay.resident")
    with pytest.raises(DomainError):
        asyncio.run(server.register())
    assert server.lease is None and server.last_code == "work_core_view_resident_conflict"
    assert "code=work_core_view_resident_conflict step=register" in caplog.text


def test_run_renews_on_its_own_loop_and_survives_failures(tmp_path):
    board = Board([_answer(token="t1"), RuntimeError("socket"), _answer(token="t2"), _answer(token="t3")])
    waits: list[float] = []

    async def sleep(delay):
        waits.append(delay)
        if len(waits) >= 4:
            raise asyncio.CancelledError

    server = _server(tmp_path, board, sleep=sleep)
    with pytest.raises(asyncio.CancelledError):
        asyncio.run(server.run())
    registers = [payload for action, payload in board.calls if action == rr.REGISTER_ACTION]
    assert len(registers) == 4
    assert all(30.0 <= wait <= 31.0 for wait in waits)
    assert server.lease.renew_token == "t3"


def test_a_renew_that_never_answers_is_abandoned_logged_and_retried(tmp_path, monkeypatch, caplog):
    """Seen 5 Dec 2026: a renew during a board reload never answered and the resident went silent with no lease
    until the relay was restarted. Now a register or renew that does not answer in time fails with its own code, is
    logged each time, and the loop renews again."""

    monkeypatch.setattr(rr, "REGISTER_TIMEOUT_SECONDS", 0.05)
    hung = asyncio.Event()

    class Hanging(Board):
        async def __call__(self, action, payload):
            if action == rr.REGISTER_ACTION and len(self.calls) in (1, 2):
                self.calls.append((action, dict(payload)))
                await hung.wait()   # never set: the board does not answer
            return await super().__call__(action, payload)

    board = Hanging([_answer(token="t1"), _answer(token="t2")])
    waits: list[float] = []

    async def sleep(delay):
        waits.append(delay)
        if len(waits) >= 4:
            raise asyncio.CancelledError

    caplog.set_level(logging.WARNING, logger="project_board.relay.resident")
    server = _server(tmp_path, board, sleep=sleep)
    with pytest.raises(asyncio.CancelledError):
        asyncio.run(server.run())
    registers = [payload for action, payload in board.calls if action == rr.REGISTER_ACTION]
    assert len(registers) == 4
    assert [payload.get("renew_token") for payload in registers] == [None, "t1", "t1", "t1"]
    assert server.lease.renew_token == "t2" and server.last_code == ""
    timeouts = [r.getMessage() for r in caplog.records if rr.REGISTER_TIMEOUT_CODE in r.getMessage()]
    assert len(timeouts) == 2 and all("outcome=failed" in line and "step=register" in line for line in timeouts)
    assert all(30.0 <= wait <= 31.0 for wait in waits)


def test_a_renew_failing_upstream_then_answering_registers_again_without_a_restart(tmp_path, caplog):
    """The reported case: the board was reloading, so the renew failed with an upstream error; the next renew
    answers and the lease is current again, with the failure logged."""

    from connection_hub.caller.errors import UpstreamError

    board = Board([_answer(token="t1"), UpstreamError("upstream_unavailable", "board reloading"), _answer(token="t2")])
    waits: list[float] = []

    async def sleep(delay):
        waits.append(delay)
        if len(waits) >= 3:
            raise asyncio.CancelledError

    caplog.set_level(logging.WARNING, logger="project_board.relay.resident")
    server = _server(tmp_path, board, sleep=sleep)
    with pytest.raises(asyncio.CancelledError):
        asyncio.run(server.run())
    assert len([1 for action, _ in board.calls if action == rr.REGISTER_ACTION]) == 3
    assert server.lease.renew_token == "t2"
    assert any("code=work_resident_register_unavailable" in r.getMessage() and "error=UpstreamError" in r.getMessage()
               for r in caplog.records)


def test_a_stray_cancellation_from_a_call_is_a_failure_not_the_end_of_the_loop(tmp_path, caplog):
    """A transport's own cancel scope leaking a CancelledError out of a call must not end the resident quietly; a
    real Task.cancel still stops it."""

    board = Board([_answer(token="t1"), asyncio.CancelledError(), _answer(token="t2")])
    waits: list[float] = []
    stopped = asyncio.Event()

    async def sleep(delay):
        waits.append(delay)
        if len(waits) >= 3:
            stopped.set()
            await asyncio.Event().wait()   # the test cancels the task here

    async def scenario():
        caplog.set_level(logging.WARNING, logger="project_board.relay.resident")
        server = _server(tmp_path, board, sleep=sleep)
        task = asyncio.ensure_future(server.run())
        await asyncio.wait_for(stopped.wait(), timeout=5)
        task.cancel()
        with pytest.raises(asyncio.CancelledError):
            await task
        return server

    import sys
    server = asyncio.run(scenario())
    if sys.version_info < (3, 11):
        pytest.skip("before 3.11 a stray cancellation cannot be told from Task.cancel")
    assert len([1 for action, _ in board.calls if action == rr.REGISTER_ACTION]) == 3
    assert server.lease.renew_token == "t2"
    assert any("error=CancelledError" in r.getMessage() for r in caplog.records)


def test_repeated_serving_host_mismatch_backs_off_to_ten_minutes_and_resets(tmp_path, caplog):
    """W1082: a machine PM Center moved away from asks every 10 minutes after three mismatches in a row, logs the
    back-off once, and returns to 30 s as soon as the board answers anything else."""
    mismatch = lambda: DomainError(rr.MISMATCH_CODE, "Another machine serves it.", status=409)  # noqa: E731
    board = Board([mismatch(), mismatch(), mismatch(), mismatch(), _answer(token="t1"), mismatch()])
    waits: list[float] = []

    async def sleep(delay):
        waits.append(delay)
        if len(waits) >= 6:
            raise asyncio.CancelledError

    caplog.set_level(logging.WARNING, logger="project_board.relay.resident")
    server = _server(tmp_path, board, sleep=sleep)
    with pytest.raises(asyncio.CancelledError):
        asyncio.run(server.run())
    rounded = [int(wait) for wait in waits]
    assert rounded == [30, 30, 600, 600, 30, 30]
    assert server.mismatches == 1
    assert caplog.text.count("outcome=backoff") == 1
    assert f"code={rr.MISMATCH_CODE}" in caplog.text and "retry_s=600" in caplog.text


def test_an_approval_wakes_a_resident_out_of_its_mismatch_back_off(tmp_path):
    """W1082: when a project admin approves this machine, the relay wakes its resident, which registers at once and
    takes serving, instead of waiting out the ten-minute back-off."""
    mismatch = lambda: DomainError(rr.MISMATCH_CODE, "Another machine serves it.", status=409)  # noqa: E731
    board = Board([mismatch(), mismatch(), mismatch(), _answer(token="t1")])
    waits: list[float] = []
    asleep = []

    async def scenario():
        long_wait = asyncio.Event()

        async def sleep(delay):
            waits.append(delay)
            if delay >= rr.MISMATCH_BACKOFF_SECONDS:
                long_wait.set()
                await asyncio.sleep(3600)   # only a wake ends this one
            elif len(waits) > 3:
                raise asyncio.CancelledError

        server = _server(tmp_path, board, sleep=sleep)
        runner = asyncio.ensure_future(server.run())
        await asyncio.wait_for(long_wait.wait(), 5)
        asleep.append(server.mismatches)
        server.wake()
        with pytest.raises(asyncio.CancelledError):
            await asyncio.wait_for(runner, 5)
        return server

    server = asyncio.run(scenario())
    assert asleep == [3] and [int(wait) for wait in waits][:3] == [30, 30, 600]
    assert server.lease.renew_token == "t1" and server.mismatches == 0
    assert len([1 for action, _ in board.calls if action == rr.REGISTER_ACTION]) == 4


def test_a_wake_during_a_registration_is_kept_for_the_next_pause(tmp_path):
    board = Board([_answer(token="t1"), _answer(token="t2")])
    waits: list[float] = []

    async def sleep(delay):
        waits.append(delay)
        raise asyncio.CancelledError

    server = _server(tmp_path, board, sleep=sleep)
    server.wake()   # arrived while the first registration ran: the pause is skipped once
    with pytest.raises(asyncio.CancelledError):
        asyncio.run(server.run())
    assert len([1 for action, _ in board.calls if action == rr.REGISTER_ACTION]) == 2 and len(waits) == 1


def test_the_runner_wakes_only_a_resident_it_runs(tmp_path):
    runner = rr.ResidentRunner(connector=None, direct=None)
    assert runner.wake("work:project:demo-0a1b2c3d") is False
    server = _server(tmp_path, Board([]))
    runner.servers[server.project_ref] = server
    server.mismatches = 5
    assert runner.wake(server.project_ref) is True and server.mismatches == 0


def test_another_refusal_resets_the_mismatch_count(tmp_path):
    mismatch = lambda: DomainError(rr.MISMATCH_CODE, "Another machine serves it.", status=409)  # noqa: E731
    conflict = DomainError("work_core_view_resident_conflict", "Another machine serves it.", status=409)
    board = Board([mismatch(), mismatch(), conflict, mismatch(), mismatch()])
    waits: list[float] = []

    async def sleep(delay):
        waits.append(delay)
        if len(waits) >= 5:
            raise asyncio.CancelledError

    server = _server(tmp_path, board, sleep=sleep)
    with pytest.raises(asyncio.CancelledError):
        asyncio.run(server.run())
    assert [int(wait) for wait in waits] == [30, 30, 30, 30, 30]


def test_a_standby_machine_waits_quietly_keeps_no_lease_and_serves_when_the_board_admits_it(tmp_path):
    """W1146: "serving standby" is a quiet five-minute wait, never counted as a mismatch, and it drops the lease (a
    stand-in handed back stops serving). When the board admits it, the resident serves again."""

    standby = lambda: DomainError(rr.STANDBY_CODE, "The chosen machine serves.", status=409)  # noqa: E731
    board = Board([_answer(token="t1"), standby(), standby(), standby(), standby(), _answer(token="t2")])
    waits: list[float] = []

    async def sleep(delay):
        waits.append(delay)
        if len(waits) >= 6:
            raise asyncio.CancelledError

    server = _server(tmp_path, board, sleep=sleep)
    with pytest.raises(asyncio.CancelledError):
        asyncio.run(server.run())
    assert [int(wait) for wait in waits][1:5] == [300, 300, 300, 300]
    assert server.mismatches == 0 and server.standby is False and server.lease.renew_token == "t2"


def test_a_standby_refusal_drops_the_lease_it_held(tmp_path):
    server = _server(tmp_path, Board([_answer(token="t1"),
                                      DomainError(rr.STANDBY_CODE, "The chosen machine serves.", status=409)]))
    asyncio.run(server.register())
    assert server.lease is not None
    with pytest.raises(DomainError):
        asyncio.run(server.register())
    assert server.lease is None and server.last_code == rr.STANDBY_CODE


def test_each_stand_by_period_logs_once_even_after_another_refusal(tmp_path, caplog):
    standby = lambda: DomainError(rr.STANDBY_CODE, "The chosen machine serves.", status=409)  # noqa: E731
    conflict = DomainError("work_core_view_resident_conflict", "Another machine serves it.", status=409)
    board = Board([standby(), standby(), conflict, standby()])
    waits: list[float] = []

    async def sleep(delay):
        waits.append(delay)
        if len(waits) >= 4:
            raise asyncio.CancelledError

    server = _server(tmp_path, board, sleep=sleep)
    with caplog.at_level("INFO"), pytest.raises(asyncio.CancelledError):
        asyncio.run(server.run())
    assert caplog.text.count("outcome=standby") == 2 and [int(w) for w in waits] == [300, 300, 30, 300]


def test_register_answer_without_token_is_refused(tmp_path):
    broken = _answer()
    broken["object"].pop("renew_token")
    server = _server(tmp_path, Board([broken]))
    with pytest.raises(DomainError) as refused:
        asyncio.run(server.register())
    assert refused.value.code == "work_resident_register_answer_invalid"


# --- the push ---------------------------------------------------------------------------------------------------

def test_parse_input_reads_the_board_frame():
    parsed = rr.parse_input(_push())
    assert parsed == rr.ResidentInput(project_ref=PROJECT_REF, request_id=REQUEST_ID, tool="knowledge_read",
                                      input={"path": "start"}, size=parsed.size, card_revision=3)
    assert rr.parse_input({"data": {"kind": "core.view.input"}}) is None
    assert rr.parse_input("not a mapping") is None


@pytest.mark.parametrize("change, code", [
    (lambda e: e["data"]["refs"].update(request_id="nope"), "core_view_input_invalid"),
    (lambda e: e["data"]["payload"].update(input=["x"]), "core_view_input_invalid"),
    (lambda e: e["data"]["payload"].update(input={"q": "x" * 17000}), "core_view_input_too_large"),
])
def test_parse_input_refuses_malformed_pushes(change, code):
    event = _push()
    change(event)
    with pytest.raises(cv.CoreViewError) as refused:
        rr.parse_input(event)
    assert refused.value.code == code


def test_hook_consumes_only_its_projects_reads(tmp_path):
    server = _server(tmp_path, Board())
    started: list[Any] = []
    server._spawn = lambda coroutine: (started.append(coroutine), coroutine.close())  # type: ignore[method-assign]
    assert server.on_input({"data": {"kind": "state.changed"}}) is False
    assert server.on_input(_push(project_ref="work:project:other")) is False
    assert server.on_input(_push()) is True
    assert len(started) == 1


# --- W1154: a machine's folders, for PM Center's content ------------------------------------------------------

def test_a_folder_request_is_answered_without_a_serving_lease(tmp_path):
    board = Board()
    root = (tmp_path / "projects").resolve()
    (root / "steuer").mkdir(parents=True)
    server = _server(tmp_path, board, allowed_roots=(str(root),))
    server.standby = True   # a stand-by machine answers too: it is the person's pick, not a console read

    answered, code = asyncio.run(server.folders(rr.parse_input(
        _push(rr.MACHINE_FOLDERS_TOOL, {"op": "list", "folder": str(root)}))))

    assert (answered, code) == (True, "")
    assert [action for action, _ in board.calls] == [cv.PUBLISH_ACTION]   # no registration first
    payload = board.calls[-1][1]
    assert payload["request_id"] == REQUEST_ID
    assert payload["answer"]["structuredContent"]["folders"] == [{"name": "steuer", "path": str(root / "steuer")}]


def test_a_folder_is_made_for_the_project_and_a_refusal_is_one_code(tmp_path, caplog):
    board = Board()
    root = (tmp_path / "projects").resolve()
    root.mkdir()
    server = _server(tmp_path, board, allowed_roots=(str(root),))

    made = asyncio.run(server.folders(rr.parse_input(
        _push(rr.MACHINE_FOLDERS_TOOL, {"op": "create", "folder": str(root), "name": "steuer"}))))
    assert made == (True, "") and (root / "steuer").is_dir()
    assert board.calls[-1][1]["answer"]["structuredContent"] == {"path": str(root / "steuer"), "created": True}

    with caplog.at_level(logging.INFO, logger=rr.LOGGER.name):
        refused = asyncio.run(server.folders(rr.parse_input(
            _push(rr.MACHINE_FOLDERS_TOOL, {"op": "list", "folder": str(tmp_path)}))))
    assert refused == (False, "work_machine_folder_outside_roots")
    action, payload = board.calls[-1]
    assert action == cv.FAIL_ACTION and payload["code"] == "work_machine_folder_outside_roots"
    assert str(tmp_path) not in caplog.text   # codes and counts in the log, never a path

    assert asyncio.run(server.folders(rr.parse_input(_push(rr.MACHINE_FOLDERS_TOOL, {"op": "delete"})))) == \
        (False, "work_machine_folder_op_invalid")


def test_the_hook_starts_a_folder_request_outside_the_read_queue(tmp_path):
    server = _server(tmp_path, Board())
    started: list[Any] = []
    server._spawn = lambda coroutine: (started.append(coroutine.__qualname__), coroutine.close())  # type: ignore[method-assign]
    assert server.on_input(_push(rr.MACHINE_FOLDERS_TOOL, {"op": "list"})) is True
    assert started == ["ResidentServer._counted_folders"]
    # Counted before any task starts: a burst in the same moment meets the cap at the fifth request.
    for _ in range(rr.MAX_FOLDER_REQUESTS):
        server.on_input(_push(rr.MACHINE_FOLDERS_TOOL, {"op": "list"}))
    assert started.count("ResidentServer._counted_folders") == rr.MAX_FOLDER_REQUESTS
    assert started[-1] == "ResidentServer._fail"   # the fifth of the burst is refused busy


# --- one read, end to end --------------------------------------------------------------------------------------

def test_a_read_is_answered_from_the_residents_own_clones(tmp_path, remotes, package):
    board = Board()
    server = _server(tmp_path, board)
    asyncio.run(server.register())
    answered, code = asyncio.run(server.serve(rr.parse_input(_push())))
    assert (answered, code) == (True, "")
    action, payload = board.calls[-1]
    assert action == cv.PUBLISH_ACTION and payload["request_id"] == REQUEST_ID
    assert payload["source_commit"] == remotes["core"].commit
    structured = payload["answer"]["structuredContent"]
    assert structured["wiki"] == "first\n"
    assert structured["source_pins"]["core"] == {"repository": "core", "commit": remotes["core"].commit,
                                                 "path": "pm"}
    # The viewer takes only core and results pins (it refuses any other key at start); a linked repository is read
    # from its clone in ``repositories``.
    assert set(structured["source_pins"]) == {"core"}
    clones = tmp_path / "state" / PROJECT_ID / "clones"
    assert structured["repositories"] == {"core": str((clones / "core").resolve()),
                                          "linked": str((clones / "linked").resolve())}
    assert structured["tests_visible"] is True


def _local(clone, key):
    out = subprocess.run(["git", "config", "--local", "--get", key], cwd=clone, capture_output=True, text=True)
    return out.stdout.strip()


def test_each_clone_gets_the_residents_commit_identity_so_a_run_can_commit(tmp_path, remotes, package, caplog):
    # Dry run 2 (5 Dec 2026): the viewer's commit in the results clone failed with "Author identity unknown".
    board = Board()
    email = "1+bot@users.noreply.github.com"
    server = _server(tmp_path, board, identity_for=lambda repository: ("machine resident", email))
    asyncio.run(server.register())
    with caplog.at_level(logging.INFO, logger=rr.LOGGER.name):
        assert asyncio.run(server.serve(rr.parse_input(_push()))) == (True, "")
    clones = tmp_path / "state" / PROJECT_ID / "clones"
    for label in ("core", "linked"):
        assert (_local(clones / label, "user.name"), _local(clones / label, "user.email")) == \
            ("machine resident", email)
    assert "outcome=set code=- step=identity label=core" in caplog.text
    assert email not in caplog.text   # codes and labels in the log, never the email


def test_a_clone_without_a_known_identity_still_serves_and_says_so(tmp_path, remotes, package, caplog):
    board = Board()
    server = _server(tmp_path, board, identity_for=lambda repository: ("machine resident", ""))
    asyncio.run(server.register())
    with caplog.at_level(logging.INFO, logger=rr.LOGGER.name):
        assert asyncio.run(server.serve(rr.parse_input(_push()))) == (True, "")
    assert _local(tmp_path / "state" / PROJECT_ID / "clones" / "core", "user.email") == ""
    assert "code=resident_commit_identity_unknown step=identity label=core" in caplog.text


def test_a_re_created_clone_gets_its_identity_again(tmp_path, remotes, package):
    # Review of #1157: _forget drops the label's identity record too, so a fresh clone is not left without one.
    email = "1+bot@users.noreply.github.com"
    server = _server(tmp_path, Board(), identity_for=lambda repository: ("machine resident", email))
    asyncio.run(server.register())
    assert asyncio.run(server.serve(rr.parse_input(_push()))) == (True, "")
    core = tmp_path / "state" / PROJECT_ID / "clones" / "core"
    shutil.rmtree(core)   # as the size cap or a removal from outside does
    server._clones._forget("core")
    assert asyncio.run(server.serve(rr.parse_input(_push()))) == (True, "")
    assert (core / ".git").is_dir() and _local(core, "user.email") == email


def test_a_local_results_home_is_made_once_with_the_identity(tmp_path, remotes, package, caplog):
    # The project names its results home as a label no card repository has (the Lab's lab-results): the serving
    # machine keeps it in a local git folder of its own, never fetched, and it gets the identity too.
    _commit(remotes["core"].seed, {"pm/data/project.yaml": "name: qs\nviewer:\n  tests_visible: true\n"
                                   "experiments:\n  results:\n    repository: lab-results\n    path: qs\n"}, "results")
    email = "1+bot@users.noreply.github.com"
    board = Board()
    server = _server(tmp_path, board, identity_for=lambda repository: ("machine resident", email))
    asyncio.run(server.register())
    with caplog.at_level(logging.INFO, logger=rr.LOGGER.name):
        assert asyncio.run(server.serve(rr.parse_input(_push()))) == (True, "")
        assert asyncio.run(server.serve(rr.parse_input(_push()))) == (True, "")
    home = tmp_path / "state" / PROJECT_ID / "results" / "lab-results"
    assert (home / ".git").is_dir()
    assert _local(home, "remote.origin.url") == ""   # local only: no remote, never fetched
    assert (_local(home, "user.name"), _local(home, "user.email")) == ("machine resident", email)
    assert caplog.text.count("outcome=created code=- step=results") == 1
    structured = board.calls[-1][1]["answer"]["structuredContent"]
    assert structured["repositories"]["lab-results"] == str(home.resolve())   # handed to the viewer by its label
    assert email not in caplog.text


def test_a_results_label_a_card_repository_has_is_its_clone_not_a_local_folder():
    settings = {"experiments": {"results": {"repository": "linked", "path": "qs"}}}
    assert rr._local_results_label(settings, {"core", "linked"}) == ""
    assert rr._local_results_label(settings, {"core"}) == "linked"
    assert rr._local_results_label({"experiments": {"results": {"repository": "../x"}}}, set()) == ""
    assert rr._local_results_label({}, set()) == ""


def test_a_newer_card_revision_renews_before_reading(tmp_path, remotes, package):
    board = Board([_answer(revision=3), _answer(revision=4, token="t2")])
    server = _server(tmp_path, board)
    asyncio.run(server.register())
    answered, _ = asyncio.run(server.serve(rr.parse_input(_push(revision="4"))))
    assert answered
    actions = [action for action, _ in board.calls]
    assert actions == [rr.REGISTER_ACTION, rr.REGISTER_ACTION, cv.PUBLISH_ACTION]
    assert server.lease.card_revision == 4


def _no_network(**_kwargs):
    raise AssertionError("a read made a network call")


def test_a_read_never_fetches_once_a_clone_has_commits_and_the_sync_refreshes_it(tmp_path, remotes, package, caplog):
    # P1, 5 Dec 2026: the first read after a quiet minute waited for the project's and every linked repository's
    # fetch (9 to 15 s). Now a read never fetches a clone fetched before; the resident's loop refreshes it.
    board = Board()
    clock = [1000.0]
    server = _server(tmp_path, board)
    server._clones = rr.ResidentClones(server.state_root, clock=lambda: clock[0])
    caplog.set_level(logging.INFO, logger="project_board.relay.resident")

    async def walk() -> list[str]:
        await server.register()
        await server.serve(rr.parse_input(_push()))                # the first read clones and waits: the only one
        commits = [board.calls[-1][1]["source_commit"]]
        newer = _commit(remotes["core"].seed, {"pm/data/wiki/start.md": "second\n"}, "second")
        clock[0] += 3600
        real = rr.relay_core_view._fetch_newest
        rr.relay_core_view._fetch_newest = _no_network
        try:
            await asyncio.gather(server.serve(rr.parse_input(_push())), server.serve(rr.parse_input(_push())))
            commits += [board.calls[-2][1]["source_commit"], board.calls[-1][1]["source_commit"]]
        finally:
            rr.relay_core_view._fetch_newest = real
        server.sync_soon()
        running = server._sync
        server.sync_soon()                                          # one sync at a time
        assert server._sync is running
        await running
        rr.relay_core_view._fetch_newest = _no_network
        try:
            await server.serve(rr.parse_input(_push()))
            commits.append(board.calls[-1][1]["source_commit"])
        finally:
            rr.relay_core_view._fetch_newest = real
        return commits + [newer]

    *commits, newer = asyncio.run(walk())
    first = remotes["core"].commit
    assert commits == [first, first, first, newer]
    assert "outcome=refreshed code=- step=refresh label=core" in caplog.text
    assert "outcome=refreshed code=- step=refresh label=linked" in caplog.text


def test_the_sync_fetches_each_clone_at_most_once_a_minute(tmp_path, remotes, package):
    board = Board()
    clock = [1000.0]
    server = _server(tmp_path, board)
    server._clones = rr.ResidentClones(server.state_root, clock=lambda: clock[0])
    fetched: list[str] = []

    async def walk() -> None:
        await server.register()
        await server.serve(rr.parse_input(_push()))
        real = rr.relay_core_view._fetch_newest

        async def counted(**kwargs):
            fetched.append(kwargs["expected_repository"])
            return await real(**kwargs)

        rr.relay_core_view._fetch_newest = counted
        try:
            await server._clones.sync(server.project_id, server.token_for)   # within the minute: nothing due
            assert fetched == []
            clock[0] += 61
            await server._clones.sync(server.project_id, server.token_for)
        finally:
            rr.relay_core_view._fetch_newest = real

    asyncio.run(walk())
    assert len(fetched) == 2 and len(set(fetched)) == 2, fetched   # the Core's repository and the linked one, once


def test_a_restarted_resident_reads_its_clones_without_fetching(tmp_path, remotes, package):
    board = Board()
    server = _server(tmp_path, board)
    asyncio.run(server.register())
    asyncio.run(server.serve(rr.parse_input(_push())))
    first = board.calls[-1][1]["source_commit"]
    _commit(remotes["core"].seed, {"pm/data/wiki/start.md": "second\n"}, "second")
    again = _server(tmp_path, board)                                # a new resident on the same state: a restart
    real = rr.relay_core_view._fetch_newest
    rr.relay_core_view._fetch_newest = _no_network
    try:
        asyncio.run(again.register())
        assert asyncio.run(again.serve(rr.parse_input(_push()))) == (True, "")
    finally:
        rr.relay_core_view._fetch_newest = real
    assert board.calls[-1][1]["source_commit"] == first


def test_a_failed_sync_is_logged_and_reads_keep_the_last_commit(tmp_path, remotes, package, caplog):
    board = Board()
    clock = [1000.0]
    server = _server(tmp_path, board)
    server._clones = rr.ResidentClones(server.state_root, clock=lambda: clock[0])
    caplog.set_level(logging.INFO, logger="project_board.relay.resident")

    async def walk() -> tuple[bool, str]:
        await server.register()
        await server.serve(rr.parse_input(_push()))
        clock[0] += 61
        real = rr.relay_core_view._fetch_newest

        async def refused(**_kwargs):
            raise cv.CoreViewError("core_view_fetch_failed", "no network", step="snapshot")

        rr.relay_core_view._fetch_newest = refused
        try:
            await server._clones.sync(server.project_id, server.token_for)
        finally:
            rr.relay_core_view._fetch_newest = real
        rr.relay_core_view._fetch_newest = _no_network
        try:
            return await server.serve(rr.parse_input(_push()))
        finally:
            rr.relay_core_view._fetch_newest = real

    assert asyncio.run(walk()) == (True, "")
    assert board.calls[-1][1]["source_commit"] == remotes["core"].commit
    assert "outcome=failed code=core_view_fetch_failed step=refresh label=core" in caplog.text


def test_an_unreachable_linked_repository_marks_only_itself(tmp_path, remotes, package, caplog):
    repositories = _answer()["object"]["repositories"] + [
        {"alias": "gone", "repository": "example/gone", "url": "https://github.com/example/gone.git",
         "role": "work"}]
    board = Board([_answer(repositories=repositories)])
    server = _server(tmp_path, board)
    asyncio.run(server.register())
    caplog.set_level(logging.WARNING, logger="project_board.relay.resident")
    answered, _ = asyncio.run(server.serve(rr.parse_input(_push())))
    assert answered
    assert "gone" not in board.calls[-1][1]["answer"]["structuredContent"]["repositories"]
    assert "step=linked" in caplog.text and "label=gone" in caplog.text


def test_an_oversize_clone_is_refused_and_removed(tmp_path, remotes, package):
    board = Board()
    server = _server(tmp_path, board)
    server._clones = rr.ResidentClones(server.state_root, max_bytes=1)
    asyncio.run(server.register())
    answered, code = asyncio.run(server.serve(rr.parse_input(_push())))
    assert (answered, code) == (False, "core_view_clone_too_large")
    assert board.calls[-1][0] == cv.FAIL_ACTION and board.calls[-1][1]["code"] == "core_view_clone_too_large"
    assert not (server.state_root / "clones" / "core").exists()


def test_no_knowledge_location_serves_the_built_in_content(tmp_path, package):
    board = Board([_answer(knowledge={}, repositories=[])])
    server = _server(tmp_path, board)
    asyncio.run(server.register())
    answered, _ = asyncio.run(server.serve(rr.parse_input(_push(tool="viewer_bootstrap", inputs={}))))
    assert answered
    assert board.calls[-1][1]["answer"]["structuredContent"]["demo"] is True


def test_a_host_folder_outside_the_approved_roots_is_refused(tmp_path, package):
    folder = tmp_path / "elsewhere" / "pm"
    (folder / "data").mkdir(parents=True)
    board = Board([_answer(knowledge={"kind": "host", "location": "host:pm", "host": HOST, "path": str(folder)})])
    server = _server(tmp_path, board, allowed_roots=(str(tmp_path / "approved"),))
    asyncio.run(server.register())
    answered, code = asyncio.run(server.serve(rr.parse_input(_push())))
    assert (answered, code) == (False, "core_view_location_outside_roots")


def test_host_project_writes_journal_under_its_data_folder(tmp_path):
    folder = tmp_path / "pm"
    (folder / "data").mkdir(parents=True)
    (folder / "data/project.yaml").write_text("journals:\n- path: data/journals\n", encoding="utf-8")
    knowledge = {"kind": "host", "location": f"host:{HOST}:{folder}", "host": HOST, "path": str(folder)}
    board = Board([_answer(knowledge=knowledge, repositories=[])])
    server = _server(tmp_path, board, allowed_roots=(str(folder),))
    value = {"mode": "new", "title": "Review notes", "text": "Reviewed locally.",
             "node": "knowledge:ontology:product-tree/client", "feature": "fixture", "author": "agent"}
    read = rr.parse_input(_push(tool="journal_write", inputs=value))

    assert asyncio.run(server.journal_write(read)) == (True, "")
    result = board.calls[-1][1]["answer"]["structuredContent"]
    assert result["host"] == HOST
    entry = folder / result["path"]
    assert entry.is_relative_to(folder / "data/journals")
    assert "Reviewed locally." in entry.read_text(encoding="utf-8")


def test_a_tool_outside_the_read_list_is_refused_without_reading(tmp_path):
    board = Board()
    server = _server(tmp_path, board)
    answered, code = asyncio.run(server.serve(rr.parse_input(_push(tool="knowledge_write"))))
    assert (answered, code) == (False, "core_view_tool_refused")
    assert [action for action, _ in board.calls] == [cv.FAIL_ACTION]


def test_logs_carry_codes_never_inputs_or_answers(tmp_path, remotes, package, caplog):
    caplog.set_level(logging.DEBUG)
    board = Board()
    server = _server(tmp_path, board)
    asyncio.run(server.register())
    asyncio.run(server.serve(rr.parse_input(_push(inputs={"path": "secret-search-text"}))))
    assert "secret-search-text" not in caplog.text and "first\n" not in caplog.text
    assert str(tmp_path) not in caplog.text


# --- the supervisor's part --------------------------------------------------------------------------------------

def test_runner_uses_owner_link_generation_and_explicit_checks_to_retry_issuance(tmp_path, monkeypatch):
    attempted = []

    class Client:
        async def github_key(self, project_ref, repository):
            attempted.append((project_ref, repository))
            raise rr.DomainError("github_not_linked", "Missing link.")

        def set_event_hook(self, key, hook):
            pass

    @contextlib.asynccontextmanager
    async def connector(host, channel, *, replacement_epoch):
        yield Client()

    class ProbingServer:
        hook_key = "test"

        def __init__(self, *, token_for, **kwargs):
            self.token_for = token_for
            self.lease = SimpleNamespace(github_owner_key="owner-a", github_linked=None,
                                         github_link_generation=None, github_check=0)

        async def run(self):
            async def missing(repository):
                with pytest.raises(cv.CoreViewError) as error:
                    await self.token_for(repository)()
                assert error.value.code == "github_not_linked"

            await asyncio.gather(missing("example/core"), missing("example/linked"))
            self.lease.github_linked = False
            self.lease.github_link_generation = 4
            await missing("example/core")  # A newer unlinked revision grants no attempt.
            self.lease.github_linked = True
            await asyncio.gather(missing("example/core"), missing("example/linked"))
            self.lease.github_check = 1
            await asyncio.gather(missing("example/core"), missing("example/linked"))
            self.lease.github_owner_key = "owner-b"
            self.lease.github_linked = None
            self.lease.github_link_generation = None
            await missing("example/core")  # The other owner's refusal grants no state here.
            raise asyncio.CancelledError

        async def close(self):
            pass

    monkeypatch.setattr(rr, "ResidentServer", ProbingServer)
    runner = rr.ResidentRunner(connector=connector, direct=None)
    with pytest.raises(asyncio.CancelledError):
        asyncio.run(runner._run_one(SimpleNamespace(host_id=HOST),
                                    rr.ResidentConfig(PROJECT_REF, "resident-test"), tmp_path))
    assert attempted == [(PROJECT_REF, "example/core")] * 4


@pytest.mark.parametrize("recovery", ["linked", "explicit", "explicit_timeout"])
def test_cold_runner_keeps_persisted_github_refusal_until_authorized_recovery(tmp_path, monkeypatch, recovery):
    missing = {"owner_key": "owner-a", "generation": 3, "linked": False, "check": 7}
    recovered = (dict(missing, generation=4, linked=True) if recovery == "linked" else dict(missing, check=8))
    attempted = []

    def answer(token, state):
        result = _answer(token=token)
        result["object"]["github_link"] = state
        return result

    first = Board([answer("persisted", missing)])
    asyncio.run(_server(tmp_path, first).register())
    board = Board([answer("t2", missing), answer("t3", recovered)])

    class Client:
        async def github_key(self, project_ref, repository):
            attempted.append((project_ref, repository))
            if recovery == "explicit_timeout":
                raise TimeoutError
            return SimpleNamespace(token="stub-token")

        def set_event_hook(self, key, hook):
            pass

    @contextlib.asynccontextmanager
    async def connector(host, channel, *, replacement_epoch):
        yield Client()

    async def direct(host, channel, action, project_ref, payload):
        return await board(action, payload)

    class ProbingServer(rr.ResidentServer):
        async def run(self):
            await self.register()
            assert board.calls[-1][1]["renew_token"] == "persisted"
            assert "places" not in board.calls[-1][1]  # Keep the existing Board refusal.
            token = self.token_for("example/core")
            with pytest.raises(cv.CoreViewError) as error:
                await token()
            assert error.value.code == "github_not_linked"
            assert not attempted
            await self.register()
            if recovery == "explicit_timeout":
                with pytest.raises(cv.CoreViewError) as timeout:
                    await token()
                assert timeout.value.code == "github_not_linked"
                assert isinstance(timeout.value.__cause__, TimeoutError)
                for _ in range(2):
                    with pytest.raises(cv.CoreViewError) as blocked:
                        await token()
                    assert blocked.value.code == "github_not_linked"
            else:
                assert await token() == "stub-token"
            raise asyncio.CancelledError

    # Surface assertion errors directly instead of letting the supervisor reconnect.
    async def run_once(server):
        try:
            await probe(server)
        except AssertionError as exc:
            pytest.fail(str(exc))

    probe = ProbingServer.run
    ProbingServer.run = run_once
    monkeypatch.setattr(rr, "ResidentServer", ProbingServer)
    runner = rr.ResidentRunner(connector=connector, direct=direct)
    with pytest.raises(asyncio.CancelledError):
        asyncio.run(runner._run_one(SimpleNamespace(host_id=HOST),
                                    rr.ResidentConfig(PROJECT_REF, "resident-test"), tmp_path / "state"))
    assert attempted == [(PROJECT_REF, "example/core")]


def test_authoritative_unlinked_lease_is_distinct_from_an_omitted_link_state():
    answer = _answer()
    assert rr.ResidentLease.from_answer(answer).github_linked is None
    answer["object"]["github_link"] = {"owner_key": "owner-a", "generation": 3, "linked": False}
    assert rr.ResidentLease.from_answer(answer).github_linked is False


def test_runner_names_the_clones_identity_from_the_key_the_card_issues(tmp_path, remotes, package):
    config = tmp_path / "relay.json"
    config.write_text("{}", encoding="utf-8")
    rr.set_resident(config, project_ref=PROJECT_REF, profile="problem-board-resident-aaaa")
    board = Board()
    hooks: dict[str, Any] = {}
    email = "2+bot@users.noreply.github.com"

    class Client:
        async def github_key(self, project_ref, repository):
            assert project_ref == PROJECT_REF
            return SimpleNamespace(token="", commit_email=email)   # the test remotes need no key

        def set_event_hook(self, key, hook):
            if hook is not None:
                hooks[key] = hook

    @contextlib.asynccontextmanager
    async def connector(host, channel, *, replacement_epoch):
        yield Client()

    async def direct(host, channel, action, project_ref, payload):
        return await board(action, payload)

    async def scenario():
        runner = rr.ResidentRunner(connector=connector, direct=direct, sleep=lambda _d: asyncio.sleep(0))
        runner.reconcile(SimpleNamespace(host_id=HOST, host_label="Workshop", allowed_roots=()), config,
                         tmp_path / "state")
        for _ in range(200):
            if hooks:
                break
            await asyncio.sleep(0.01)
        assert hooks[f"{rr.INPUT_HOOK_PREFIX}{PROJECT_REF}"](_push()) is True
        for _ in range(500):
            if any(action == cv.PUBLISH_ACTION for action, _ in board.calls):
                break
            await asyncio.sleep(0.01)
        await runner.aclose()

    asyncio.run(scenario())
    core = tmp_path / "state" / PROJECT_ID / "clones" / "core"
    assert (_local(core, "user.name"), _local(core, "user.email")) == ("Workshop resident", email)


def test_runner_serves_with_zero_agent_sessions_and_after_a_restart(tmp_path, remotes, package):
    """The added v3 proof, in process: a resident with no worker registers, serves a pushed read, and after its
    Card session drops it registers again and serves the next read."""

    config = tmp_path / "relay.json"
    config.write_text("{}", encoding="utf-8")
    rr.set_resident(config, project_ref=PROJECT_REF, profile="problem-board-resident-aaaa")
    board = Board()
    hooks: dict[str, Any] = {}
    sessions = {"opened": 0}
    drop = asyncio.Event()

    class Client:
        github_key = None

        def set_event_hook(self, key, hook):
            if hook is None:
                hooks.pop(key, None)
            else:
                hooks[key] = hook

    @contextlib.asynccontextmanager
    async def connector(host, channel, *, replacement_epoch):
        assert channel.profile == "problem-board-resident-aaaa" and channel.worker_name.startswith("resident-")
        sessions["opened"] += 1
        task = asyncio.current_task()

        async def watch():
            await drop.wait()
            drop.clear()
            task.cancel()

        watcher = asyncio.ensure_future(watch())
        try:
            yield Client()
        finally:
            watcher.cancel()

    async def direct(host, channel, action, project_ref, payload):
        assert project_ref == PROJECT_REF
        return await board(action, payload)

    async def no_wait(_delay):
        await asyncio.sleep(0)

    async def scenario():
        runner = rr.ResidentRunner(connector=connector, direct=direct, sleep=no_wait)
        host = SimpleNamespace(host_id=HOST, allowed_roots=())
        runner.reconcile(host, config, tmp_path / "state")
        for _ in range(200):
            if hooks:
                break
            await asyncio.sleep(0.01)
        hook = hooks[f"{rr.INPUT_HOOK_PREFIX}{PROJECT_REF}"]
        assert hook(_push()) is True
        for _ in range(500):
            if any(action == cv.PUBLISH_ACTION for action, _ in board.calls):
                break
            await asyncio.sleep(0.01)
        await runner.aclose()

    asyncio.run(scenario())
    actions = [action for action, _ in board.calls]
    assert actions[0] == rr.REGISTER_ACTION and cv.PUBLISH_ACTION in actions
    assert sessions["opened"] >= 1


def test_runner_makes_its_governed_calls_on_one_kept_session(tmp_path, remotes, package, caplog):
    """p1, 5 Dec 2026: with a kept session the resident's register and publish go down one governed session (no
    session per answer), the outcome line carries each step's milliseconds, and the session closes with the Card
    session."""

    caplog.set_level(logging.INFO)
    config = tmp_path / "relay.json"
    config.write_text("{}", encoding="utf-8")
    rr.set_resident(config, project_ref=PROJECT_REF, profile="problem-board-resident-aaaa")
    board = Board()
    hooks: dict[str, Any] = {}
    kept_log: list[str] = []

    class Client:
        github_key = None

        def set_event_hook(self, key, hook):
            if hook is None:
                hooks.pop(key, None)
            else:
                hooks[key] = hook

    @contextlib.asynccontextmanager
    async def connector(host, channel, *, replacement_epoch):
        yield Client()

    class Kept:
        def __init__(self):
            kept_log.append("opened")

        async def action(self, *, object_ref, action, payload):
            assert object_ref == PROJECT_REF
            kept_log.append(action)
            return await board(action, payload)

        async def aclose(self):
            kept_log.append("closed")

    async def direct(*_args):
        raise AssertionError("a per-call session was opened")

    async def scenario():
        runner = rr.ResidentRunner(connector=connector, direct=direct, direct_session=lambda host, channel: Kept())
        runner.reconcile(SimpleNamespace(host_id=HOST, allowed_roots=()), config, tmp_path / "state")
        for _ in range(200):
            if hooks:
                break
            await asyncio.sleep(0.01)
        assert hooks[f"{rr.INPUT_HOOK_PREFIX}{PROJECT_REF}"](_push()) is True
        for _ in range(500):
            if cv.PUBLISH_ACTION in kept_log:
                break
            await asyncio.sleep(0.01)
        await runner.aclose()

    asyncio.run(scenario())
    assert kept_log[0] == "opened" and kept_log.count("opened") == 1
    assert kept_log[1] == rr.REGISTER_ACTION and cv.PUBLISH_ACTION in kept_log and kept_log[-1] == "closed"
    answered = [r.getMessage() for r in caplog.records if "outcome=answered" in r.getMessage()]
    assert answered and all(f"{name}:" in answered[0] for name in ("location", "viewer", "publish")), answered


def test_runner_stops_a_resident_removed_from_the_file(tmp_path):
    config = tmp_path / "relay.json"
    config.write_text("{}", encoding="utf-8")
    rr.set_resident(config, project_ref=PROJECT_REF, profile="p")
    opened = asyncio.Event()

    @contextlib.asynccontextmanager
    async def connector(host, channel, *, replacement_epoch):
        opened.set()
        await asyncio.Event().wait()
        yield None

    async def scenario():
        runner = rr.ResidentRunner(connector=connector, direct=None)  # type: ignore[arg-type]
        host = SimpleNamespace(host_id=HOST, allowed_roots=())
        runner.reconcile(host, config, tmp_path / "state")
        await asyncio.wait_for(opened.wait(), 2)
        rr.remove_resident(config, project_ref=PROJECT_REF)
        runner.reconcile(host, config, tmp_path / "state")
        await asyncio.sleep(0)
        assert runner._tasks == {}
        await runner.aclose()

    asyncio.run(scenario())



@pytest.mark.parametrize("where", ["connect", "register"])
def test_a_revoked_resident_card_stops_serving_and_is_forgotten_once(tmp_path, caplog, where):
    # W1165 (claude-e-main's condition 3): deleting a project revokes its resident Card; the relay stops serving the
    # project and forgets its resident once, logged, with no retry loop (it used to retry every 30 s forever).
    config = tmp_path / "relay.json"
    config.write_text("{}", encoding="utf-8")
    rr.set_resident(config, project_ref=PROJECT_REF, profile="p")
    revoked = DomainError("delegated_card_revoked", "The Card is revoked.", status=401)
    hooks, ended, slept = [], [], []

    class Client:
        github_key = None

        def set_event_hook(self, key, hook):
            hooks.append(key)

    @contextlib.asynccontextmanager
    async def connector(host, channel, *, replacement_epoch):
        if where == "connect":
            raise RuntimeError("connect failed") from revoked
        yield Client()

    async def direct(host, channel, action, project_ref, payload):
        raise revoked

    async def on_card_ended(host, resident):
        ended.append(resident.project_ref)
        rr.remove_resident(config, project_ref=resident.project_ref)

    async def sleep(delay):
        slept.append(delay)

    async def scenario():
        runner = rr.ResidentRunner(connector=connector, direct=direct, sleep=sleep, on_card_ended=on_card_ended)
        host = SimpleNamespace(host_id=HOST, allowed_roots=())
        runner.reconcile(host, config, tmp_path / "state")
        [task] = runner._tasks.values()
        await asyncio.wait_for(task, 2)
        assert ended == [PROJECT_REF] and slept == []
        assert rr.load_residents(config) == ()
        assert PROJECT_REF not in runner.servers
        # Even if the file still named it, this relay never starts it again.
        rr.set_resident(config, project_ref=PROJECT_REF, profile="p")
        runner.reconcile(host, config, tmp_path / "state")
        assert runner._tasks == {} and ended == [PROJECT_REF]
        await runner.aclose()

    with caplog.at_level(logging.WARNING):
        asyncio.run(scenario())
    assert "outcome=forgotten code=work_resident_card_revoked" in caplog.text
    assert "reason=delegated_card_revoked forgotten=True" in caplog.text
    if where == "register":
        assert "outcome=stopped code=work_resident_card_revoked step=register" in caplog.text
    assert "step=connect" not in caplog.text


def test_a_refused_refresh_stops_the_resident_but_keeps_it_for_a_reconnect(tmp_path, caplog):
    # claude-e-main's review of #1197: a refused refresh means reconnect, not revoked (authorization.py,
    # _PERMANENT_STATES): the Card can still be live. The resident stops retrying and keeps its row and profile, and an
    # authorize (which writes residents.json again) starts it again.
    config = tmp_path / "relay.json"
    config.write_text("{}", encoding="utf-8")
    rr.set_resident(config, project_ref=PROJECT_REF, profile="p")
    refused = DomainError("delegated_card_refresh_refused", "Reconnect this machine.", status=401)
    connects, ended, slept = [], [], []

    @contextlib.asynccontextmanager
    async def connector(host, channel, *, replacement_epoch):
        connects.append(replacement_epoch)
        raise RuntimeError("connect failed") from refused
        yield None

    async def on_card_ended(host, resident):
        ended.append(resident.project_ref)

    async def sleep(delay):
        slept.append(delay)

    async def scenario():
        runner = rr.ResidentRunner(connector=connector, direct=None, sleep=sleep, on_card_ended=on_card_ended)
        host = SimpleNamespace(host_id=HOST, allowed_roots=())
        runner.reconcile(host, config, tmp_path / "state")
        await asyncio.wait_for(list(runner._tasks.values())[0], 2)
        assert ended == [] and slept == [] and connects == [1]
        assert [row.project_ref for row in rr.load_residents(config)] == [PROJECT_REF]
        # Not started again while nothing changed.
        runner.reconcile(host, config, tmp_path / "state")
        assert runner._tasks == {}
        # A reconnect writes residents.json again: the resident starts again.
        os.utime(rr.residents_path(config), ns=(1, 1))
        runner.reconcile(host, config, tmp_path / "state")
        [task] = runner._tasks.values()
        await asyncio.wait_for(task, 2)
        assert connects == [1, 1] and ended == []
        await runner.aclose()

    with caplog.at_level(logging.WARNING):
        asyncio.run(scenario())
    assert "outcome=stopped code=work_resident_card_reconnect_needed step=connect" in caplog.text
    assert "reason=delegated_card_refresh_refused" in caplog.text
    assert "work_resident_card_revoked" not in caplog.text and "outcome=forgotten" not in caplog.text


def test_an_oversized_repository_is_refused_before_anything_is_fetched(tmp_path, monkeypatch):
    fetched = []

    async def never(**_kwargs):
        fetched.append(True)
        raise AssertionError("fetched")

    monkeypatch.setattr(rr.relay_core_view, "_fetch_newest", never)
    clones = rr.ResidentClones(tmp_path, measure=lambda _r, _k: rr.CLONE_MAX_BYTES + 1)

    async def token():
        return "synthetic-key"

    with pytest.raises(rr.relay_core_view.CoreViewError) as refused:
        asyncio.run(clones.fetch(label="core", repository="owner/big", core_path="", project_id="p", token=token))
    assert refused.value.code == "core_view_clone_too_large" and fetched == []
    assert not (tmp_path / "clones" / "core").exists()


def test_a_disk_that_cannot_hold_the_repository_is_refused_before_fetching(tmp_path, monkeypatch):
    async def never(**_kwargs):
        raise AssertionError("fetched")

    monkeypatch.setattr(rr.relay_core_view, "_fetch_newest", never)
    clones = rr.ResidentClones(tmp_path, measure=lambda _r, _k: None, free_bytes=lambda _p: 10)

    async def token():
        return "synthetic-key"

    with pytest.raises(rr.relay_core_view.CoreViewError) as refused:
        asyncio.run(clones.fetch(label="core", repository="owner/repo", core_path="", project_id="p", token=token))
    assert refused.value.code == "core_view_disk_low"


def test_linked_repositories_fetch_side_by_side_at_most_two_at_a_time(tmp_path, remotes, package):
    repositories = _answer()["object"]["repositories"] + [
        {"alias": f"extra{i}", "repository": f"example/extra{i}", "url": f"https://github.com/example/extra{i}.git",
         "role": "work"} for i in range(4)]
    board = Board([_answer(repositories=repositories)])
    server = _server(tmp_path, board)
    asyncio.run(server.register())
    real = rr.ResidentClones(server.state_root)
    running = {"now": 0, "most": 0}

    core_alias = _answer()["object"]["knowledge"]["alias"]

    class Overlap:
        async def fetch(self, *, label, **kwargs):
            if label == core_alias:
                return await real.fetch(label=label, **kwargs)
            running["now"] += 1
            running["most"] = max(running["most"], running["now"])
            for _ in range(20):  # hold the slot until a second fetch is seen, or a bounded wait passes
                if running["most"] >= rr.LINKED_FETCH_CONCURRENCY:
                    break
                await asyncio.sleep(0.01)
            await asyncio.sleep(0.01)
            running["now"] -= 1
            raise rr.relay_core_view.CoreViewError("core_view_repository_unreachable", "Synthetic.", step="snapshot")

    server._clones = Overlap()
    answered, _ = asyncio.run(server.serve(rr.parse_input(_push())))
    assert answered
    assert running["most"] == rr.LINKED_FETCH_CONCURRENCY


@pytest.mark.parametrize("envelope", ["object", "result", "replay", "relayed"])
def test_the_register_answer_is_read_from_the_boards_real_envelopes(envelope):
    """Live, 5 Dec 00:51Z: the board's MCP surface answers {"ok", "operation", "object"}, and the client read only
    "result", so every register was refused as work_resident_register_answer_invalid and no lease was kept."""
    body = dict(_answer()["object"])
    if envelope == "object":
        answer = {"ok": True, "operation": rr.REGISTER_ACTION, "object": body}
    elif envelope == "result":
        answer = {"ok": True, "operation": rr.REGISTER_ACTION, "result": body}
    elif envelope == "relayed":  # the board's envelope inside a relay's own result
        answer = {"ok": True, "result": {"ok": True, "operation": rr.REGISTER_ACTION, "object": body}}
    else:  # a replayed request: the stored outcome plus its receipt, still under "object"
        answer = {"ok": True, "operation": rr.REGISTER_ACTION,
                  "object": {**body, "receipt_replay": {"state": "applied", "settled_at": ""}}}
    lease = rr.ResidentLease.from_answer(answer)
    assert lease.card_revision == 3 and lease.renew_token == "t1" and lease.host_id == HOST


def test_a_refusal_under_the_envelope_keeps_its_code():
    with pytest.raises(DomainError) as refused:
        rr.ResidentLease.from_answer({"ok": False, "operation": rr.REGISTER_ACTION,
                                      "error": {"code": "work_core_view_resident_conflict", "message": "busy",
                                                "status": 409}})
    assert refused.value.code == "work_core_view_resident_conflict"


# --- every pushed read logs and ends (seen 5 Dec 2026: a read reached the resident and left no line at all) ---

def test_a_pushed_read_logs_received_and_another_projects_read_logs_ignored(tmp_path, caplog):
    caplog.set_level(logging.INFO, logger="project_board.relay.resident")
    server = _server(tmp_path, Board())
    started: list[str] = []

    async def serve(read):
        started.append(read.request_id)
        return True, ""

    server.serve = serve

    async def scenario():
        assert server.on_input(_push()) is True
        assert server.on_input(_push(project_ref="work:project:another-0a1b2c3d")) is False
        await asyncio.gather(*list(server._reads))

    asyncio.run(scenario())
    assert started == [REQUEST_ID]
    lines = [r.getMessage() for r in caplog.records]
    assert any("outcome=received" in line and REQUEST_ID in line and "tool=knowledge_read" in line for line in lines)
    assert any("outcome=ignored" in line and "core_view_input_other_project" in line for line in lines)


def test_a_read_that_cannot_finish_fails_at_its_deadline_naming_its_step(tmp_path, package, monkeypatch, caplog):
    """A read stuck waiting (here for a viewer slot) ends at the deadline with its own code and step, and the board is
    told, instead of staying silent until the page gives up."""

    monkeypatch.setattr(rr, "READ_DEADLINE_SECONDS", 0.5)
    caplog.set_level(logging.INFO)
    board = Board([_answer(knowledge={})])
    server = _server(tmp_path, board)
    server._slots = asyncio.Semaphore(0)   # every slot taken
    read = rr.parse_input(_push())
    ok, code = asyncio.run(server.serve(read))
    assert (ok, code) == (False, rr.READ_TIMEOUT_CODE)
    fails = [payload for action, payload in board.calls if action == cv.FAIL_ACTION]
    assert fails and fails[0]["code"] == rr.READ_TIMEOUT_CODE and fails[0]["request_id"] == REQUEST_ID
    assert any(rr.READ_TIMEOUT_CODE in r.getMessage() and "step=slot" in r.getMessage() for r in caplog.records)


def test_a_governed_call_that_never_answers_is_a_named_failure(tmp_path, monkeypatch):
    monkeypatch.setattr(rr, "CALL_TIMEOUT_SECONDS", 0.05)

    async def hanging(action, payload):
        await asyncio.Event().wait()

    server = _server(tmp_path, hanging)
    with pytest.raises(cv.CoreViewError) as failed:
        asyncio.run(server._governed(cv.PUBLISH_ACTION, {"request_id": REQUEST_ID}, "publish"))
    assert failed.value.code == "core_view_call_timeout" and failed.value.step == "publish"


def test_a_clone_removed_at_the_cap_by_the_sync_is_never_read_from_memory(tmp_path, remotes, package, caplog):
    # Review of #1139: the sync removed a clone that grew past the cap but its commit stayed known, so reads answered
    # from a deleted folder. Now the label is forgotten with its folder and the next read gets the cap's own code.
    board = Board()
    clock = [1000.0]
    server = _server(tmp_path, board)
    server._clones = rr.ResidentClones(server.state_root, clock=lambda: clock[0])
    caplog.set_level(logging.INFO, logger="project_board.relay.resident")

    async def walk() -> tuple[bool, str]:
        await server.register()
        assert await server.serve(rr.parse_input(_push())) == (True, "")
        server._clones._max_bytes = 1                              # the repository has grown past the cap
        clock[0] += 61
        await server._clones.sync(server.project_id, server.token_for)
        return await server.serve(rr.parse_input(_push()))

    assert asyncio.run(walk()) == (False, "core_view_clone_too_large")
    assert board.calls[-1][0] == cv.FAIL_ACTION and board.calls[-1][1]["code"] == "core_view_clone_too_large"
    assert "outcome=failed code=core_view_clone_too_large step=refresh label=core" in caplog.text
    assert not (server.state_root / "clones" / "core").exists()


def test_a_clone_folder_removed_from_outside_is_read_as_a_first_fetch(tmp_path, remotes, package):
    board = Board()
    server = _server(tmp_path, board)
    asyncio.run(server.register())
    asyncio.run(server.serve(rr.parse_input(_push())))
    shutil.rmtree(server.state_root / "clones" / "core")
    newer = _commit(remotes["core"].seed, {"pm/data/wiki/start.md": "second\n"}, "second")
    assert asyncio.run(server.serve(rr.parse_input(_push()))) == (True, "")
    assert board.calls[-1][1]["source_commit"] == newer


def test_the_resident_warms_each_new_commit_once_in_the_background(tmp_path, remotes, package, caplog):
    # Lab P1, 5 Dec 2026: the first read at a new commit waited 13 s for the viewer to build that commit's snapshot.
    # The resident's loop now reads once itself after each sync, only when the commit is new.
    board = Board()
    clock = [1000.0]
    server = _server(tmp_path, board)
    server._clones = rr.ResidentClones(server.state_root, clock=lambda: clock[0])
    caplog.set_level(logging.INFO, logger="project_board.relay.resident")
    warmed: list[tuple[str, str]] = []
    newer: list[str] = []
    real = rr.relay_core_view.answer_read

    async def recorded(request, source, paths, **kwargs):
        if request.request_id.startswith("warm-"):
            warmed.append((request.tool, source.source_commit))
        return await real(request, source, paths, **kwargs)

    pruned: list[str] = []
    real_prune = rr.prune_pins

    async def walk() -> None:
        await server.register()
        rr.relay_core_view.answer_read = recorded
        rr.prune_pins = lambda root, *a, **k: pruned.append(str(root))   # type: ignore[assignment]
        try:
            server.sync_soon()
            await server._sync                                       # the first pass clones and warms
            clock[0] += 61
            server.sync_soon()
            await server._sync                                       # nothing new: no second warm
            newer.append(_commit(remotes["core"].seed, {"pm/data/wiki/start.md": "second\n"}, "second"))
            clock[0] += 61
            server.sync_soon()
            await server._sync                                       # a new commit: warmed once more
        finally:
            rr.relay_core_view.answer_read = real
            rr.prune_pins = real_prune

    asyncio.run(walk())
    assert [tool for tool, _ in warmed] == ["viewer_bootstrap", "viewer_bootstrap"]
    assert len(pruned) == 2   # each warm prunes older pins, as a person's read does
    assert warmed[0][1] == remotes["core"].commit and warmed[1][1] == newer[0]
    assert caplog.text.count("outcome=warmed code=- step=warm") == 2


def test_a_new_viewer_build_at_the_same_commit_is_warmed_again(tmp_path, remotes, package, monkeypatch, caplog):
    # W1166, 6 Dec 2026: pm-center was installed in place (no relay restart, no new commit). The viewer names its
    # snapshots by its build, so the next read found none, and the warm, keyed by the commit only, never ran again.
    board = Board()
    clock = [1000.0]
    server = _server(tmp_path, board)
    server._clones = rr.ResidentClones(server.state_root, clock=lambda: clock[0])
    caplog.set_level(logging.INFO, logger="project_board.relay.resident")
    warmed: list[str] = []

    async def recorded(request, source, paths, **kwargs):
        warmed.append(source.source_commit)
        return {"isError": False, "structuredContent": {}}

    monkeypatch.setattr(rr.relay_core_view, "answer_read", recorded)
    monkeypatch.setattr(rr, "prune_pins", lambda *a, **k: None)
    viewer = package / "project-viewer"

    async def walk() -> None:
        await server.register()
        server.sync_soon()
        await server._sync                                           # the first pass warms
        clock[0] += 61
        server.sync_soon()
        await server._sync                                           # nothing changed: no second warm
        (package / "package" / "release.yaml").write_text("ref: 2026.12.06.0906\n", encoding="utf-8")
        os.utime(viewer, ns=(viewer.stat().st_atime_ns, viewer.stat().st_mtime_ns + 1_000_000_000))  # installed again
        clock[0] += 61
        server.sync_soon()
        await server._sync                                           # the same commit, a new build: warmed again

    asyncio.run(walk())
    assert len(warmed) == 2 and warmed[0] == warmed[1]
    assert caplog.text.count("outcome=warmed code=- step=warm") == 2
    assert "build=-" not in caplog.text


def test_the_warm_has_its_own_time_limit_not_the_reads(tmp_path, remotes, package, monkeypatch):
    # 8 Dec 2026: a full rebuild after the index conversion took 22 s; two warms before it were killed at the read's
    # 30 s. The warm, which no person waits for, gets WARM_TIMEOUT_SECONDS; a person's read keeps the read's limit.
    board = Board()
    server = _server(tmp_path, board)
    server._clones = rr.ResidentClones(server.state_root, clock=lambda: 1000.0)
    limits: list[object] = []

    async def recorded(request, source, paths, **kwargs):
        limits.append(kwargs.get("timeout"))
        return {"isError": False, "structuredContent": {}}

    monkeypatch.setattr(rr.relay_core_view, "answer_read", recorded)
    monkeypatch.setattr(rr, "prune_pins", lambda *a, **k: None)

    async def walk() -> None:
        await server.register()
        server.sync_soon()
        await server._sync

    asyncio.run(walk())
    assert limits == [rr.relay_core_view.WARM_TIMEOUT_SECONDS]
    assert rr.relay_core_view.WARM_TIMEOUT_SECONDS > rr.relay_core_view.CORE_VIEW_TIMEOUT_SECONDS


def test_a_failed_warm_is_logged_and_the_next_pass_tries_again(tmp_path, remotes, package, caplog):
    board = Board()
    server = _server(tmp_path, board)
    caplog.set_level(logging.INFO, logger="project_board.relay.resident")
    real = rr.relay_core_view.answer_read
    calls = [0]

    async def failing(request, source, paths, **kwargs):
        calls[0] += 1
        raise cv.CoreViewError("core_view_viewer_start_failed", "no viewer", step="viewer")

    async def walk() -> None:
        await server.register()
        rr.relay_core_view.answer_read = failing
        try:
            await server.warm()
            await server.warm()
        finally:
            rr.relay_core_view.answer_read = real

    asyncio.run(walk())
    assert calls[0] == 2
    assert caplog.text.count("outcome=failed code=core_view_viewer_start_failed step=warm") == 2
    assert server._warmed == ""


def test_several_people_are_answered_at_once_and_a_slow_read_holds_up_no_one(tmp_path, package):
    # Operator, 5 Dec 2026: "make sure that client servs this all async. and that multiple users can send request and
    # be served". Three slow viewer runs never hold up a fourth.
    board = Board([_answer(knowledge={})])
    server = _server(tmp_path, board)
    release = asyncio.Event()
    answered: list[str] = []
    real = rr.relay_core_view.answer_read

    async def viewer(request, source, paths, **kwargs):
        if request.request_id.startswith("cv_51"):
            await release.wait()
        answered.append(request.request_id)
        return {"structuredContent": {"ok": True}}

    async def walk() -> None:
        await server.register()
        rr.relay_core_view.answer_read = viewer
        try:
            slow = [asyncio.ensure_future(server.serve(rr.parse_input(_push(request_id=f"cv_5100000{n}"))))
                    for n in range(3)]
            fast = await asyncio.wait_for(server.serve(rr.parse_input(_push(request_id="cv_fa570001"))), timeout=5)
            assert fast == (True, "")
            assert answered == ["cv_fa570001"]   # answered while the three slow reads still run
            release.set()
            assert [await task for task in slow] == [(True, "")] * 3
        finally:
            rr.relay_core_view.answer_read = real

    asyncio.run(walk())
    assert rr.MAX_CONCURRENT_READS >= 4


def test_a_read_at_a_new_commit_keeps_the_warmed_one_until_the_new_one_is_warm(tmp_path, remotes, package, caplog):
    # 5 Dec 2026, 14:33Z: a merge moved main, the read waited for the viewer to start at the new commit (43 s). The read
    # now uses the commit warmed last while the new one warms in the background; the read after uses the new one.
    board = Board()
    clock = [1000.0]
    server = _server(tmp_path, board)
    server._clones = rr.ResidentClones(server.state_root, clock=lambda: clock[0])
    caplog.set_level(logging.INFO, logger="project_board.relay.resident")
    read_at: list[str] = []
    warm_at: list[str] = []
    real = rr.relay_core_view.answer_read

    async def viewer(request, source, paths, **kwargs):
        (warm_at if request.request_id.startswith("warm-") else read_at).append(source.source_commit)
        return {"structuredContent": {"ok": True}}

    async def walk() -> str:
        await server.register()
        rr.relay_core_view.answer_read = viewer
        try:
            server.sync_soon()
            await server._sync                                     # first commit cloned and warmed
            second = _commit(remotes["core"].seed, {"pm/data/wiki/start.md": "second\n"}, "second")
            clock[0] += 61
            await server._clones.sync(server.project_id, server.token_for)   # the sync moves the clone, no warm yet
            assert await server.serve(rr.parse_input(_push(request_id="cv_00000001"))) == (True, "")
            assert server._warming is not None
            await server._warming                                  # the new commit warms in the background
            assert await server.serve(rr.parse_input(_push(request_id="cv_00000002"))) == (True, "")
            return second
        finally:
            rr.relay_core_view.answer_read = real

    second = asyncio.run(walk())
    first = remotes["core"].commit
    assert read_at == [first, second]          # r-1 kept the warmed commit, r-2 reads the new one
    assert warm_at == [first, second]
    assert "outcome=kept code=- step=location" in caplog.text


def test_a_new_card_location_is_never_answered_from_the_old_one(tmp_path, remotes, package):
    server = _server(tmp_path, Board())
    old = rr.relay_core_view.CoreSource(project_root=tmp_path, source_commit="a" * 40, builtin=False, config_base={},
                                        source_pins={}, repositories={}, snapshot_root=str(tmp_path))
    new = rr.relay_core_view.CoreSource(project_root=tmp_path, source_commit="b" * 40, builtin=False, config_base={},
                                        source_pins={}, repositories={}, snapshot_root=str(tmp_path))

    async def walk() -> None:
        await server.register()
        server._served, server._served_key, server._warmed = old, "another location", rr.warm_key(old)
        assert server._settled(new) is new          # the card names another location: no stale answer
        server._served_key = server._location_key()
        server.warm_soon = lambda: None             # type: ignore[method-assign]
        assert server._settled(new) is old          # same location: the warmed commit until the new one is warm

    asyncio.run(walk())


def test_a_renewal_whose_call_ignores_its_cancel_still_times_out_and_the_loop_retries(tmp_path, monkeypatch, caplog):
    # dev-main, 5 Dec 2026: a renewal failed and nothing retried for 2.5 minutes. A transport that does not let go of
    # its call when cancelled must not hold the loop past the register timeout.
    monkeypatch.setattr(rr, "REGISTER_TIMEOUT_SECONDS", 0.05)
    caplog.set_level(logging.INFO, logger="project_board.relay.resident")
    calls = [0]

    async def stubborn(action, payload):
        calls[0] += 1
        if calls[0] == 1:
            try:
                await asyncio.sleep(30)
            except asyncio.CancelledError:
                await asyncio.sleep(30)   # ignores the first cancel, as a shielded transport does
        return _answer()

    pauses: list[float] = []

    async def sleep(seconds):
        pauses.append(seconds)
        if len(pauses) >= 2:
            raise asyncio.CancelledError
        await asyncio.sleep(0)

    server = _server(tmp_path, stubborn, sleep=sleep)

    async def walk() -> None:
        with pytest.raises(asyncio.CancelledError):
            await asyncio.wait_for(server.run(), timeout=5)

    asyncio.run(walk())
    assert calls[0] == 2                       # the hung renewal was left behind and the loop tried again
    assert "code=work_resident_register_timeout" in caplog.text
    assert "outcome=recovered code=- step=register" in caplog.text
    assert "after=work_resident_register_timeout" in caplog.text


def test_a_restarted_relay_renews_its_own_lease_instead_of_waiting_it_out(tmp_path):
    # dev-main, 5 Dec 2026: a restart registered only after a 90 s conflict with its own previous lease.
    first = Board([_answer(token="t1")])
    asyncio.run(_server(tmp_path, first).register())
    lease_file = tmp_path / "state" / PROJECT_REF.split(":", 2)[2] / rr.LEASE_FILE
    assert lease_file.exists() and oct(lease_file.stat().st_mode & 0o777) == "0o600"
    again = Board([_answer(token="t2")])
    asyncio.run(_server(tmp_path, again).register())     # a new process, the same relay state
    [(_, payload)] = [call for call in again.calls if call[0] == rr.REGISTER_ACTION]
    assert payload["renew_token"] == "t1"
    assert "t2" in lease_file.read_text()


def test_a_refused_registration_forgets_the_kept_token(tmp_path):
    board = Board([_answer(token="t1")])
    server = _server(tmp_path, board)
    asyncio.run(server.register())
    board.answers = [DomainError("work_core_view_resident_conflict", "held", status=409)]
    with pytest.raises(DomainError):
        asyncio.run(server.register())
    assert not (tmp_path / "state" / PROJECT_REF.split(":", 2)[2] / rr.LEASE_FILE).exists()


_RESULTS_SETTINGS = ("name: qs\nviewer:\n  tests_visible: true\n"
                     "experiments:\n  results:\n    repository: lab-results\n    path: qs\n")
_RUN = {"kind": "history", "items": 107, "done": 60, "median_hours": 1.9}   # dry run 2's result, in short


def _results_server(tmp_path, remotes, board, email="1+bot@users.noreply.github.com"):
    _commit(remotes["core"].seed, {"pm/data/project.yaml": _RESULTS_SETTINGS}, "results home")
    server = _server(tmp_path, board, identity_for=lambda repository: ("machine resident", email))
    asyncio.run(server.register())
    return server, tmp_path / "state" / PROJECT_ID / "results" / "lab-results"


def test_an_empty_results_home_shows_no_runs_as_a_plain_state(tmp_path, remotes, package, caplog):
    # W1123 gap 2: no commit in the results folder yet: nothing is pinned, the read is answered, and the log says so.
    board = Board()
    server, home = _results_server(tmp_path, remotes, board)
    with caplog.at_level(logging.INFO, logger=rr.LOGGER.name):
        assert asyncio.run(server.serve(rr.parse_input(_push()))) == (True, "")
    structured = board.calls[-1][1]["answer"]["structuredContent"]
    assert set(structured["source_pins"]) == {"core"} and structured["results"] is None
    assert "outcome=none code=core_view_results_empty step=results" in caplog.text


def test_a_committed_run_is_pinned_so_the_read_only_lab_shows_it(tmp_path, remotes, package, caplog):
    # W1123 gap 2: once a Run committed its records in the results folder, the serving machine's read-only viewer
    # gets the folder's newest commit as its results pin, with the matching results home (push off: no remote).
    board = Board()
    server, home = _results_server(tmp_path, remotes, board)
    assert asyncio.run(server.serve(rr.parse_input(_push()))) == (True, "")   # makes the folder
    (home / "qs" / "runs").mkdir(parents=True)
    (home / "qs" / "runs" / "result.json").write_text(json.dumps(_RUN), encoding="utf-8")
    _git("add", "qs", cwd=home)
    _git("commit", "-q", "-m", "run", cwd=home)   # the folder's own identity, as the Run's commit uses it
    head = _git("rev-parse", "HEAD", cwd=home)
    with caplog.at_level(logging.INFO, logger=rr.LOGGER.name):
        assert asyncio.run(server.serve(rr.parse_input(_push()))) == (True, "")
    structured = board.calls[-1][1]["answer"]["structuredContent"]
    assert structured["source_pins"]["results"] == {"repository": "lab-results", "commit": head, "path": "qs"}
    assert structured["results"] == {"checkout": str(home.resolve()), "path": "qs", "push": False}
    assert structured["repositories"]["lab-results"] == str(home.resolve())
    assert f"outcome=pinned code=- step=results project={PROJECT_REF} label=lab-results commit={head[:12]}" \
        in caplog.text


def test_results_home_names_the_folder_and_the_run_live_argument(tmp_path, remotes, package, caplog):
    # Route A of W1123: the agent running a Lab Run on the serving machine passes this folder to run-live.
    config = tmp_path / "relay.json"
    rr.set_resident(config, project_ref=PROJECT_REF, profile="problem-board-resident-aaaa")
    field_root = tmp_path / "field"   # the resident's state is <field_root>/../core-view/residents
    board = Board()
    server = rr.ResidentServer(project_ref=PROJECT_REF, host_id=HOST, call=board, token_for=lambda repo: None,
                               identity_for=lambda repository: ("machine resident", "1+bot@users.noreply.github.com"),
                               state_root=tmp_path / "core-view" / "residents")
    _commit(remotes["core"].seed, {"pm/data/project.yaml": _RESULTS_SETTINGS}, "results home")
    asyncio.run(server.register())
    with pytest.raises(DomainError) as refused:
        rr.results_home(config, field_root, PROJECT_REF)
    assert refused.value.code == "resident_results_home_not_ready"
    assert asyncio.run(server.serve(rr.parse_input(_push()))) == (True, "")
    with caplog.at_level(logging.INFO, logger=rr.LOGGER.name):
        answer = rr.results_home(config, field_root, PROJECT_REF)
    home = tmp_path / "core-view" / "residents" / PROJECT_ID / "results" / "lab-results"
    assert answer["folder"] == str(home.resolve()) and answer["label"] == "lab-results" and answer["kind"] == "local"
    assert answer["run_live_argument"] == f"--repository lab-results={home.resolve()}"
    assert answer["runs"] == "none yet" and answer["path"] == "qs"
    assert "outcome=answered code=- step=results-home" in caplog.text
    assert "1+bot@users.noreply.github.com" not in caplog.text + json.dumps(answer)


def test_results_home_refuses_plainly(tmp_path, remotes, package):
    config = tmp_path / "relay.json"
    field_root = tmp_path / "field"
    with pytest.raises(DomainError) as refused:
        rr.results_home(config, field_root, PROJECT_REF)
    assert refused.value.code == "resident_results_home_not_served"
    rr.set_resident(config, project_ref=PROJECT_REF, profile="problem-board-resident-aaaa")
    # The project names no results home: the record says unset and the command says so.
    board = Board()
    server = rr.ResidentServer(project_ref=PROJECT_REF, host_id=HOST, call=board, token_for=lambda repo: None,
                               state_root=tmp_path / "core-view" / "residents")
    asyncio.run(server.register())
    assert asyncio.run(server.serve(rr.parse_input(_push()))) == (True, "")
    with pytest.raises(DomainError) as refused:
        rr.results_home(config, field_root, PROJECT_REF)
    assert refused.value.code == "resident_results_home_unset"
    # A results home whose folder has no commit identity (no key issued yet) is refused before a Run would fail.
    _commit(remotes["core"].seed, {"pm/data/project.yaml": _RESULTS_SETTINGS}, "results home")
    shutil.rmtree(tmp_path / "core-view")
    server = rr.ResidentServer(project_ref=PROJECT_REF, host_id=HOST, call=board, token_for=lambda repo: None,
                               state_root=tmp_path / "core-view" / "residents")
    asyncio.run(server.register())
    assert asyncio.run(server.serve(rr.parse_input(_push()))) == (True, "")
    with pytest.raises(DomainError) as refused:
        rr.results_home(config, field_root, PROJECT_REF)
    assert refused.value.code == "resident_results_home_identity_unknown"


def test_a_results_label_a_card_repository_has_is_pinned_at_its_fetched_commit():
    assert rr._results_setting({"experiments": {"results": {"repository": "linked", "path": "qs/",
                                                             "branch": "lab"}}}) == ("linked", "qs", "lab")
    assert rr._results_setting({"experiments": {"results": {"repository": "linked", "path": "../x"}}}) == ("", "", "")
    assert rr._results_setting({"experiments": {"results": {"repository": "lab-results"}}}) == (
        "lab-results", ".", "")


def test_three_reads_at_an_unprepared_commit_build_nothing_and_start_one_warm(tmp_path, remotes, package):
    # The operator, 5 Dec 2026: "the read must always only read."; "suppose 3 reads landed and each found out update
    # is needed. 3 jobs spawned to do this? mad!" (W1166). Each read asks the viewer to read only; none builds; the
    # three not-ready answers start one background build between them.
    board = Board()
    server = _server(tmp_path, board)
    reads: list[bool] = []
    warms: list[str] = []
    real_answer, real_supported = rr.relay_core_view.answer_read, rr.relay_core_view.reuse_only_supported
    not_ready = {"isError": True, "content": [{"type": "text", "text": "PM Center is getting ready."}],
                 "structuredContent": {"code": "core_view_snapshot_not_ready", "reason": "PM Center is getting ready."}}

    async def viewer(request, source, paths, **kwargs):
        if request.request_id.startswith("warm-"):
            warms.append(source.source_commit)
            await asyncio.sleep(0.05)   # the one build takes a while; the reads land meanwhile
            return {"content": [], "structuredContent": {"ok": True}}
        reads.append(bool(kwargs.get("reuse_only")))
        return dict(not_ready)

    async def walk() -> list[tuple[bool, str]]:
        await server.register()
        rr.relay_core_view.answer_read = viewer
        rr.relay_core_view.reuse_only_supported = lambda: True
        try:
            results = await asyncio.gather(*(server.serve(rr.parse_input(_push())) for _ in range(3)))
            while server._warming is not None and not server._warming.done():
                await server._warming
            return list(results)
        finally:
            rr.relay_core_view.answer_read = real_answer
            rr.relay_core_view.reuse_only_supported = real_supported

    results = asyncio.run(walk())
    assert reads == [True, True, True]               # every person's read only reads
    assert len(warms) == 1                           # one build for the three, at the newest commit
    assert all(ok for ok, _ in results)              # each read was answered (with the not-ready sentence)
    assert all(call[1]["answer"]["structuredContent"]["code"] == "core_view_snapshot_not_ready"
               for call in board.calls if call[0] == rr.relay_core_view.PUBLISH_ACTION)


def test_while_the_warm_fails_a_read_is_not_told_it_is_getting_ready(tmp_path, remotes, package):
    # Review of #1684: a read-only read would answer "getting ready" for ever if the warm keeps failing (a stale
    # index, say). While the last warm failed, a read goes without the flag and shows the real reason.
    board = Board()
    server = _server(tmp_path, board)
    reads: list[bool] = []
    real_answer, real_supported = rr.relay_core_view.answer_read, rr.relay_core_view.reuse_only_supported

    async def viewer(request, source, paths, **kwargs):
        if request.request_id.startswith("warm-"):
            raise rr.relay_core_view.CoreViewError("core_index_stale", "The committed index is stale.", step="viewer")
        reads.append(bool(kwargs.get("reuse_only")))
        return {"content": [], "structuredContent": {"ok": True}}

    async def walk() -> None:
        await server.register()
        rr.relay_core_view.answer_read = viewer
        rr.relay_core_view.reuse_only_supported = lambda: True
        try:
            await server.serve(rr.parse_input(_push()))      # no warm has run: read only
            await server.warm()                              # the warm fails
            await server.serve(rr.parse_input(_push()))      # so the next read goes without the flag
        finally:
            rr.relay_core_view.answer_read = real_answer
            rr.relay_core_view.reuse_only_supported = real_supported

    asyncio.run(walk())
    assert reads == [True, False]
    assert server._warm_failed == "core_index_stale"


def test_a_warm_answered_with_a_refusal_is_a_failed_warm(tmp_path, remotes, package):
    # Review of #1166: a viewer that serves a refusal (a stale committed index) answers isError without raising. That
    # warm prepared nothing, so it must count as failed: reads then show the viewer's own reason, not "getting ready".
    board = Board()
    server = _server(tmp_path, board)
    reads: list[bool] = []
    stale = {"isError": True, "content": [{"type": "text", "text": "The committed index needs updating."}],
             "structuredContent": {"code": "core_index_stale", "reason": "stale"}}
    real_answer, real_supported = rr.relay_core_view.answer_read, rr.relay_core_view.reuse_only_supported

    async def viewer(request, source, paths, **kwargs):
        if not request.request_id.startswith("warm-"):
            reads.append(bool(kwargs.get("reuse_only")))
        return dict(stale)

    async def walk() -> None:
        await server.register()
        rr.relay_core_view.answer_read = viewer
        rr.relay_core_view.reuse_only_supported = lambda: True
        try:
            await server.warm()
            await server.serve(rr.parse_input(_push()))
        finally:
            rr.relay_core_view.answer_read = real_answer
            rr.relay_core_view.reuse_only_supported = real_supported

    asyncio.run(walk())
    assert server._warm_failed == "core_index_stale"
    assert server._warmed == ""                       # nothing counts as warmed
    assert reads == [False]                           # the read goes without the flag
    published = [call[1]["answer"] for call in board.calls if call[0] == rr.relay_core_view.PUBLISH_ACTION]
    assert published and published[-1]["structuredContent"]["code"] == "core_index_stale"


def test_a_guide_kept_on_this_machine_is_warmed_again_when_its_index_changes(tmp_path, remotes, package, monkeypatch,
                                                                             caplog):
    # W1165: a project can keep PM Center's guide (its built-in origin) in a folder on the serving machine. That folder
    # has no commit, and the viewer names its snapshot by the folder's index manifest. So the resident sends the
    # viewer this machine's own description, and warms again when that manifest changes, with no new commit.
    approved = tmp_path / "approved"
    origin = approved / "guide"
    (origin / "builtins-index").mkdir(parents=True)
    manifest = origin / "builtins-index" / "manifest.json"
    manifest.write_text('{"files": {"wiki/start.md": "a"}}', encoding="utf-8")
    _commit(remotes["core"].seed, {"pm/data/project.yaml": (
        f"name: qs\nviewer:\n  tests_visible: true\nbuiltins:\n  host: {HOST}\n  path: {origin}\n")}, "link the guide")
    monkeypatch.setattr(rr.relay_core_view, "machine_supported", lambda: True)
    board = Board()
    clock = [1000.0]
    server = _server(tmp_path, board, allowed_roots=(str(approved),))
    server._clones = rr.ResidentClones(server.state_root, clock=lambda: clock[0])
    caplog.set_level(logging.INFO, logger="project_board.relay.resident")
    warmed: list[tuple[str, str, dict[str, Any]]] = []

    async def recorded(request, source, paths, **kwargs):
        warmed.append((source.source_commit, source.machine_digest, dict(source.config_base.get("machine") or {})))
        return {"isError": False, "structuredContent": {}}

    monkeypatch.setattr(rr.relay_core_view, "answer_read", recorded)
    monkeypatch.setattr(rr, "prune_pins", lambda *a, **k: None)

    async def walk() -> None:
        await server.register()
        server.sync_soon()
        await server._sync                                           # the first pass warms
        clock[0] += 61
        server.sync_soon()
        await server._sync                                           # nothing changed: no second warm
        manifest.write_text('{"files": {"wiki/start.md": "b"}}', encoding="utf-8")   # the guide reindexed there
        clock[0] += 61
        server.sync_soon()
        await server._sync                                           # the same commit, a new manifest: warmed again

    asyncio.run(walk())
    assert len(warmed) == 2
    assert warmed[0][0] == warmed[1][0]
    assert warmed[0][1].startswith("builtins:") and warmed[1][1].startswith("builtins:") and warmed[0][1] != warmed[1][1]
    assert warmed[0][2] == {"host": HOST, "home": str(Path.home()), "allowed": [str(approved)]}
    assert caplog.text.count("outcome=warmed code=- step=warm") == 2


def test_a_guide_on_another_machine_or_outside_the_approved_folders_is_named_without_reading_it(tmp_path):
    server = _server(tmp_path, Board(), allowed_roots=(str(tmp_path / "approved"),))
    outside = tmp_path / "elsewhere"
    (outside / "builtins-index").mkdir(parents=True)
    (outside / "builtins-index" / "manifest.json").write_text("{}", encoding="utf-8")
    assert server._machine_places_digest({"builtins": {"host": "another-host", "path": str(outside)}}) == ""
    assert server._machine_places_digest({"builtins": {"host": HOST, "path": str(outside)}}) == "outside"
    assert server._machine_places_digest({"builtins": {"repository": "core", "path": "pm/data"}}) == ""
    (tmp_path / "approved" / "guide").mkdir(parents=True)
    assert server._machine_places_digest({"builtins": {"host": HOST, "path": str(tmp_path / "approved" / "guide")}}) \
        == "missing"


def test_the_background_pass_indexes_a_guide_kept_on_this_machine_only_when_the_program_can(tmp_path, monkeypatch,
                                                                                             caplog):
    # W1165 4b: before it warms, the resident brings the index of a built-in origin kept on this machine current. It
    # does so only inside an approved folder, and only with a knowledge program that indexes an origin
    # (builtins_origin); otherwise it says why and the warm goes on.
    approved = tmp_path / "approved"
    origin = approved / "guide"
    origin.mkdir(parents=True)
    server = _server(tmp_path, Board(), allowed_roots=(str(approved),))
    caplog.set_level(logging.INFO, logger="project_board.relay.resident")
    seen: list[tuple[list[Any], str, str]] = []
    hosts: list[str] = []

    async def recorded(places, *, program, package_root, cache_root=None, project_ref="", host="", run=None):
        seen.append(([(p.kind, p.folder) for p in places], program, package_root))
        hosts.append(host)
        return {}

    monkeypatch.setattr(rr.machine_index, "index_places", recorded)
    monkeypatch.setattr(rr.relay_core_view, "package_paths",
                        lambda: {"knowledge": "/bin/knowledge", "package_root": "/pkg"})
    settings = {"builtins": {"host": HOST, "path": str(origin)}}

    monkeypatch.setattr(rr.relay_core_view, "builtins_origin_supported", lambda: False)
    asyncio.run(server._index_machine_places(settings))
    assert seen == [] and "outcome=skipped code=builtins_origin_unsupported step=index" in caplog.text

    monkeypatch.setattr(rr.relay_core_view, "builtins_origin_supported", lambda: True)
    asyncio.run(server._index_machine_places(settings))
    assert seen == [([("builtins", origin)], "/bin/knowledge", "/pkg")]

    seen.clear()
    asyncio.run(server._index_machine_places({"builtins": {"host": HOST, "path": str(tmp_path / "elsewhere")}}))
    asyncio.run(server._index_machine_places({"builtins": {"host": "another-host", "path": str(origin)}}))
    assert seen == []                                                # outside the approved folders, or another machine

    content = approved / "project"
    asyncio.run(server._index_machine_places({}, content=content))   # a host: Core's own folder
    assert seen == [([("content", content)], "/bin/knowledge", "/pkg")]

    # W1162: this machine names itself to the writer only when the program takes --host (index_host)
    hosts.clear()
    monkeypatch.setattr(rr.relay_core_view, "index_host_supported", lambda: False)
    asyncio.run(server._index_machine_places({}, content=content))
    monkeypatch.setattr(rr.relay_core_view, "index_host_supported", lambda: True)
    asyncio.run(server._index_machine_places({}, content=content))
    assert hosts == ["", server.host_id]


# W1165 PR 5, condition 2 (agreed on W1165): the places this machine refused, said on its register, codes only.
# The shared vector: the same input and digest are in the board's tests (test_w1165_place_refusals.py), so the two
# sides fingerprint the stored location the same way.
SHARED_LOCATION = "host:spark1:~/steuer/content"
SHARED_FINGERPRINT = "0192bc869cd35d62153e0a5f8e21681525604f18b40c57118c28603ae1133750"


def _host_answer(folder, *, location=None, token="t1"):
    location = location or f"host:{HOST}:{folder}"
    return _answer(knowledge={"location": location, "release": "", "kind": "host", "alias": "", "repository": "",
                              "host": HOST, "path": str(folder)}, token=token)


def test_the_fingerprint_is_of_the_stored_location_exactly():
    row = rr.refused_place("content", "core_view_location_outside_roots", SHARED_LOCATION)
    assert row == {"place": "content", "code": "location_outside_allowed_roots", "fingerprint": SHARED_FINGERPRINT}


@pytest.mark.parametrize("code,mapped", [
    ("core_view_location_outside_roots", "location_outside_allowed_roots"),
    ("location_outside_allowed_roots", "location_outside_allowed_roots"),
    ("core_view_core_unavailable", "location_missing"),
    ("location_missing", "location_missing"),
    ("core_view_location_invalid", ""),
    ("core_view_warm_refused", ""),
    ("github_not_linked", "github_not_linked"),
])
def test_this_residents_codes_map_onto_the_board_allowlist(code, mapped):
    assert rr.place_code(code) == mapped
    assert (rr.refused_place("content", code, "x") is None) == (not mapped)


def test_missing_github_link_is_reported_for_the_current_git_place(tmp_path, monkeypatch, caplog):
    answer = _answer()
    answer["object"]["knowledge"]["location"] = "git:core/pm"
    board = Board([answer])
    server = _server(tmp_path, board)

    async def missing_link(*, index_machine):
        raise cv.CoreViewError("github_not_linked", "Missing link.", step="snapshot")

    monkeypatch.setattr(server, "source", missing_link)
    asyncio.run(server.register())
    location = server.lease.knowledge["location"]
    assert location.startswith("git:")
    asyncio.run(server.warm())
    asyncio.run(server.warm())
    assert server.places == [rr.refused_place("content", "github_not_linked", location)]
    assert server._woken.is_set()
    asyncio.run(server.register())
    assert board.calls[-1][1]["places"] == server.places
    assert sum("code=github_not_linked step=warm" in r.getMessage() for r in caplog.records) == 1


def test_a_content_folder_outside_the_approved_roots_is_reported_and_registers_again_at_once(tmp_path, caplog):
    allowed, outside = tmp_path / "allowed", tmp_path / "outside"
    allowed.mkdir(), outside.mkdir()
    board = Board([_host_answer(outside)])
    server = _server(tmp_path, board, allowed_roots=(str(allowed),))
    caplog.set_level(logging.INFO, logger=rr.LOGGER.name)
    asyncio.run(server.register())
    location = f"host:{HOST}:{outside}"
    assert server.places == [rr.refused_place("content", "core_view_location_outside_roots", location)]
    assert server._woken.is_set()                                   # the next register carries it, now
    asyncio.run(server.register())
    assert board.calls[-1][1]["places"] == [rr.refused_place("content", "location_outside_allowed_roots", location)]
    logged = [r.getMessage() for r in caplog.records if "outcome=places" in r.getMessage()]
    assert len(logged) == 1 and "refused=content:location_outside_allowed_roots" in logged[0]
    assert str(outside) not in logged[0]


def test_a_missing_folder_is_reported_and_a_fix_clears_it(tmp_path):
    allowed = tmp_path / "allowed"
    allowed.mkdir()
    missing = allowed / "steuer"
    board = Board([_host_answer(missing, token="t1"), _host_answer(allowed, token="t2")])
    server = _server(tmp_path, board, allowed_roots=(str(allowed),))
    asyncio.run(server.register())
    assert [row["code"] for row in server.places] == ["location_missing"]
    server._woken.clear()
    asyncio.run(server.register())                                   # the person chose a folder it has
    assert server.places == [] and server._woken.is_set()


def test_a_git_core_reports_no_content_place_and_an_unchanged_location_is_not_rechecked(tmp_path, monkeypatch):
    board = Board([_answer()])
    server = _server(tmp_path, board)
    checks = []
    original = server._content_refusal

    def counted(knowledge):
        checks.append(dict(knowledge))
        return original(knowledge)

    monkeypatch.setattr(server, "_content_refusal", counted)
    asyncio.run(server.register())
    asyncio.run(server.register())
    assert server.places == [] and len(checks) == 1


def test_a_built_in_origin_outside_the_approved_roots_or_missing_is_a_refused_place(tmp_path):
    allowed = tmp_path / "allowed"
    allowed.mkdir()
    server = _server(tmp_path, Board(), allowed_roots=(str(allowed),))
    outside = server._builtins_refusal({"builtins": {"host": HOST, "path": str(tmp_path / "elsewhere")}})
    missing = server._builtins_refusal({"builtins": {"host": HOST, "path": str(allowed / "none")}})
    assert (outside["place"], outside["code"]) == ("builtins", "location_outside_allowed_roots")
    assert (missing["place"], missing["code"]) == ("builtins", "location_missing")
    assert server._builtins_refusal({"builtins": {"host": HOST, "path": str(allowed)}}) is None
    assert server._builtins_refusal({"builtins": {"host": "another-host", "path": "/x"}}) is None
    server._note_place("builtins", outside)
    server._note_place("content", rr.refused_place("content", "location_missing", "host:a:/x"))
    assert [row["place"] for row in server.places] == ["content", "builtins"]


def test_a_project_folder_kept_on_this_machine_is_warmed_by_its_index_with_a_snapshot_folder(tmp_path, package,
                                                                                             monkeypatch):
    # W1165: a host: Core has no commit. The resident gives the viewer a snapshot folder of its own for the layout it
    # derives from the folder's committed index (never the person's folder), reads reuse-only, and warms the folder,
    # keyed by its index manifest: once, then again when the index changes.
    approved = tmp_path / "approved"
    folder = approved / "pm"
    (folder / "data" / "index").mkdir(parents=True)
    manifest = folder / "data" / "index" / "manifest.json"
    manifest.write_text('{"v": 1}', encoding="utf-8")
    board = Board([_host_answer(folder)])
    server = _server(tmp_path, board, allowed_roots=(str(approved),))
    warmed: list[str] = []

    async def recorded(request, source, paths, **kwargs):
        warmed.append(source.machine_digest)
        return {"isError": False, "structuredContent": {}}

    monkeypatch.setattr(rr.relay_core_view, "answer_read", recorded)
    monkeypatch.setattr(rr, "prune_pins", lambda *a, **k: None)

    async def walk() -> rr.relay_core_view.CoreSource:
        await server.register()
        source = await server.source()
        await server.warm()                                          # the first warm
        await server.warm()                                          # nothing changed: no second
        manifest.write_text('{"v": 2}', encoding="utf-8")             # the folder reindexed
        await server.warm()                                          # warmed again
        return source

    source = asyncio.run(walk())
    assert source.source_commit == "" and source.snapshot_root == str((server.state_root / "pins").resolve())
    assert source.machine_digest.startswith("content:")
    assert len(warmed) == 2 and warmed[0] != warmed[1]
    config = rr.relay_core_view.viewer_config(source, Path(package / "package"), reuse_only=True)
    assert config["snapshot_root"] == source.snapshot_root and config["snapshot_reuse_only"] is True
    assert "source_pins" not in config
    assert str(folder) not in source.snapshot_root                    # the layout is never in the person's folder


def test_a_machine_folder_is_read_from_the_generation_the_resident_warmed(tmp_path, package, monkeypatch):
    # W1165 background index: with a package that keeps a folder's index in the serving machine's own folder, the
    # source names that folder and the generation "current" names; the warm is keyed by that generation's manifest,
    # and while a newer generation waits for its warm a read stays on the one warmed last.
    approved = tmp_path / "approved"
    folder = approved / "pm"
    (folder / "data").mkdir(parents=True)
    board = Board([_host_answer(folder)])
    server = _server(tmp_path, board, allowed_roots=(str(approved),))
    monkeypatch.setattr(rr.relay_core_view, "index_out_supported", lambda: True)
    warmed: list[str] = []

    async def recorded(request, source, paths, **kwargs):
        warmed.append(source.config_base.get("index_generation", ""))
        return {"isError": False, "structuredContent": {}}

    monkeypatch.setattr(rr.relay_core_view, "answer_read", recorded)
    monkeypatch.setattr(rr, "prune_pins", lambda *a, **k: None)

    def generation(name: str, manifest: str) -> None:
        out = server.state_root / "index" / "content"
        (out / name).mkdir(parents=True, exist_ok=True)
        (out / name / "manifest.json").write_text(manifest, encoding="utf-8")
        (out / "current").write_text(name + "\n", encoding="utf-8")

    async def walk():
        await server.register()
        first = await server.source()
        generation("gen-aaaaaaaaaaaaaaaa", '{"v": 1}')
        await server.warm()
        named = await server.source()
        generation("gen-bbbbbbbbbbbbbbbb", '{"v": 2}')              # the next build, not warmed yet
        settled = server._settled(await server.source())
        return first, named, settled

    first, named, settled = asyncio.run(walk())
    out = (server.state_root / "index" / "content").resolve()
    assert first.config_base["index_out"] == str(out) and "index_generation" not in first.config_base
    assert first.machine_digest.startswith("content:none")
    assert named.config_base["index_generation"] == "gen-aaaaaaaaaaaaaaaa"
    assert warmed == ["gen-aaaaaaaaaaaaaaaa"]
    assert settled.config_base["index_generation"] == "gen-aaaaaaaaaaaaaaaa", "a read stays on the warmed generation"
    assert str(folder) not in str(out)
    config = rr.relay_core_view.viewer_config(settled, Path(package / "package"), reuse_only=True)
    assert config["index_out"] == str(out) and config["index_generation"] == "gen-aaaaaaaaaaaaaaaa"
    assert config["snapshot_reuse_only"] is True


def test_a_new_projects_first_pages_are_written_once_into_an_approved_folder_and_reported(tmp_path, package,
                                                                                          monkeypatch, caplog):
    # W1174 part 1: while the board's lease carries onboarding values, the background pass runs knowledge onboard for
    # the content folder, resolved with links followed and inside the approved roots; the next register reports it.
    caplog.set_level(logging.INFO, logger=rr.LOGGER.name)
    approved = tmp_path / "approved"
    approved.mkdir()
    folder = approved / "fresh"                        # not there yet: onboarding makes it
    values = {"name": "fresh", "title": "Fresh", "goal": "Count the saved rows.", "namespace": "knowledge"}
    answer = _host_answer(folder)
    answer["object"]["onboarding"] = values
    board = Board([answer])
    server = _server(tmp_path, board, allowed_roots=(str(approved),))
    monkeypatch.setattr(rr.relay_core_view, "onboard_supported", lambda: True)
    monkeypatch.setattr(rr.relay_core_view, "package_paths", lambda: {"knowledge": "knowledge", "package_root": "/pkg"})
    ran: list[list[str]] = []

    def program(args, **kwargs):
        ran.append(list(args))
        target = Path(args[args.index("--folder") + 1])
        (target / "data").mkdir(parents=True)
        return subprocess.CompletedProcess(args, 0, stdout='{"record_type": "project_initialization"}\n', stderr="")

    server.run_program = program

    async def walk():
        await server.register()
        await server.source(index_machine=True)
        await server.register()

    asyncio.run(walk())
    assert len(ran) == 1 and ran[0][1] == "onboard" and ran[0][ran[0].index("--folder") + 1] == str(folder.resolve())
    for flag, value in (("--name", "fresh"), ("--title", "Fresh"), ("--summary", "Fresh"),
                        ("--namespace", "knowledge")):
        assert ran[0][ran[0].index(flag) + 1] == value
    registers = [payload for action, payload in board.calls if action == rr.REGISTER_ACTION]
    assert registers[-1]["onboarding"] == {"state": "written"}
    assert "onboarding" not in registers[0]
    assert server._onboarding_report is None, "delivered"
    assert "outcome=written code=- step=onboard" in caplog.text and str(folder) not in caplog.text


def test_onboarding_refuses_a_folder_outside_the_roots_and_reports_the_programs_code(tmp_path, package, monkeypatch):
    approved, elsewhere = tmp_path / "approved", tmp_path / "elsewhere"
    approved.mkdir(), elsewhere.mkdir()
    (approved / "escape").symlink_to(elsewhere, target_is_directory=True)
    values = {"name": "fresh", "title": "Fresh", "goal": "", "namespace": "knowledge"}
    monkeypatch.setattr(rr.relay_core_view, "onboard_supported", lambda: True)
    monkeypatch.setattr(rr.relay_core_view, "package_paths", lambda: {"knowledge": "knowledge", "package_root": "/pkg"})
    server = _server(tmp_path, Board(), allowed_roots=(str(approved),))
    ran: list[list[str]] = []
    server.run_program = lambda args, **kwargs: ran.append(list(args))
    # a link inside the roots that leads out of them is resolved, and refused before the program runs
    assert server._onboard_folder(str(approved / "escape" / "new"), values) == "onboarding_folder_outside_roots"
    assert server._onboard_folder(str(approved), values) == "onboarding_folder_outside_roots", "never a root itself"
    assert server._onboard_folder(str(approved / "x"), {**values, "name": "Not A Slug"}) == "onboarding_value_invalid"
    assert ran == []

    def refusing(args, **kwargs):
        return subprocess.CompletedProcess(args, 1, stdout='{"code": "onboarding_folder_not_empty"}\n', stderr="")

    server.run_program = refusing
    assert server._onboard_folder(str(approved / "busy"), values) == "onboarding_folder_not_empty"

    def garbled(args, **kwargs):
        return subprocess.CompletedProcess(args, 1, stdout='{"code": "Not a code /home/x"}\n', stderr="")

    server.run_program = garbled
    assert server._onboard_folder(str(approved / "busy"), values) == "onboarding_failed"


def test_a_refused_folder_is_tried_again_only_after_ten_minutes(tmp_path, package, monkeypatch):
    monkeypatch.setattr(rr.relay_core_view, "onboard_supported", lambda: True)
    server = _server(tmp_path, Board(), allowed_roots=(str(tmp_path),))
    calls = []
    monkeypatch.setattr(server, "_onboard_folder", lambda raw, values: calls.append(raw) or "onboarding_folder_not_empty")
    clock = [1000.0]
    monkeypatch.setattr(rr.time, "monotonic", lambda: clock[0])
    values = {"name": "fresh"}
    asyncio.run(server._onboard("x", values))
    asyncio.run(server._onboard("x", values))
    clock[0] += rr.ONBOARDING_RETRY_SECONDS + 1
    asyncio.run(server._onboard("x", values))
    assert calls == ["x", "x"]
    assert server._onboarding_report == {"state": "refused", "code": "onboarding_folder_not_empty"}


def test_a_superseded_process_waits_with_its_own_token_and_never_registers_afresh(tmp_path, caplog):
    """W1228 (claude-test's review of kdcube/applications #1998): a newer process of this Card took the lease over.
    This one keeps presenting its own token, so it can't take the lease back (no flap), and doesn't touch the kept
    file, which is the newer process's now."""
    board = Board([_answer(token="t1")])
    server = _server(tmp_path, board)
    asyncio.run(server.register())
    lease_file = tmp_path / "state" / PROJECT_REF.split(":", 2)[2] / rr.LEASE_FILE
    lease_file.write_text('{"renew_token": "newer"}')          # the newer process renewed and kept its token
    superseded = DomainError(rr.SUPERSEDED_CODE, "A newer process serves.", status=409)
    board.answers = [superseded, superseded]
    with caplog.at_level(logging.INFO, logger=rr.LOGGER.name):
        for _ in range(2):
            with pytest.raises(DomainError):
                asyncio.run(server.register())
    tokens = [payload.get("renew_token") for action, payload in board.calls if action == rr.REGISTER_ACTION]
    assert tokens[1:] == ["t1", "t1"]                           # its own token both times, never a fresh one
    assert server.lease is None and server.superseded == "t1"
    assert "newer" in lease_file.read_text()                     # neither read nor cleared
    assert caplog.text.count("outcome=superseded") == 1          # said once per stand-by period
    board.answers = [_answer(token="t3")]                        # the newer one is gone: its lease lapsed
    asyncio.run(server.register())
    assert server.superseded == "" and "t3" in lease_file.read_text()
