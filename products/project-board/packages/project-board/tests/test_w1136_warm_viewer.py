"""W1136: the relay keeps a warm Project Core viewer per (project, commit).

Every console read used to start a new viewer that rebuilt everything (about 20 s on dev-main, against a 30 s
timeout) for a read that takes milliseconds. The relay now starts one viewer per (project, commit), sends later
reads to it as further MCP ``tools/call``, closes it when idle, when its project's commit moves, or at the host cap,
and turns the package's committed-index refusal into a visible failure that names the files.
"""

from __future__ import annotations

import asyncio
import logging
import os
from pathlib import Path

import pytest

from project_board.client import relay_core_view as cv

from test_relay_core_view import (  # noqa: F401 - fixtures and helpers shared with the end-to-end tests
    PROJECT_REF,
    _control,
    _fresh_input_store,
    _fresh_viewers,
    _run,
    core_clone,
    package,
)

REQUEST = cv.CoreViewRequest(request_id="cv_" + "ab" * 16, tool="knowledge_search", input={"query": "q"})


def _source(root: Path, commit: str) -> cv.CoreSource:
    root.mkdir(parents=True, exist_ok=True)
    return cv.CoreSource(project_root=root, source_commit=commit, builtin=False, config_base={"audiences": ["public"]})


def _starts(package: Path) -> list[int]:
    path = package / "starts"
    return [int(line) for line in path.read_text().split()] if path.exists() else []


def _alive(pid: int) -> bool:
    try:
        os.kill(pid, 0)
    except ProcessLookupError:
        return False
    # A killed child that is not yet reaped still answers kill(0); its state says it is gone.
    try:
        with open(f"/proc/{pid}/stat") as stat:
            return stat.read().split()[2] != "Z"
    except OSError:
        return False


def _viewer_lines(caplog) -> list[str]:
    return [r.getMessage() for r in caplog.records if "core view viewer event=" in r.getMessage()]


def test_a_second_read_at_the_same_commit_reuses_the_warm_viewer(tmp_path, package, caplog):
    caplog.set_level(logging.INFO, logger="project_board.relay.core_view")
    paths = cv.package_paths()
    source = _source(tmp_path / "snap-1", "a" * 40)

    async def two_reads():
        first = await cv.answer_read(REQUEST, source, paths, state_root=tmp_path / "state", project=PROJECT_REF)
        second = await cv.answer_read(REQUEST, source, paths, state_root=tmp_path / "state", project=PROJECT_REF)
        await cv.VIEWERS.aclose_all("test_end")
        return first, second

    first, second = asyncio.run(two_reads())
    assert first["structuredContent"]["tool"] == second["structuredContent"]["tool"] == "knowledge_search"
    assert len(_starts(package)) == 1
    lines = _viewer_lines(caplog)
    assert any("event=start code=-" in line and f"project={PROJECT_REF}" in line for line in lines)
    assert any("event=reuse code=-" in line for line in lines)


def test_a_moved_commit_starts_a_new_viewer_and_closes_the_old_one(tmp_path, package, caplog, _fresh_viewers):
    caplog.set_level(logging.INFO, logger="project_board.relay.core_view")
    paths = cv.package_paths()

    async def reads():
        await cv.answer_read(REQUEST, _source(tmp_path / "snap-1", "a" * 40), paths, state_root=tmp_path / "state",
                             project=PROJECT_REF)
        await cv.answer_read(REQUEST, _source(tmp_path / "snap-2", "b" * 40), paths, state_root=tmp_path / "state",
                             project=PROJECT_REF)
        await asyncio.sleep(0.2)  # the old viewer is reaped in the background
        assert len(_fresh_viewers) == 1
        await _fresh_viewers.aclose_all("test_end")

    asyncio.run(reads())
    old, new = _starts(package)
    assert old != new and not _alive(old)
    assert any("event=close" in line and "reason=commit_moved" in line for line in _viewer_lines(caplog))


def test_an_idle_viewer_closes_after_its_idle_time(tmp_path, package, caplog, monkeypatch):
    caplog.set_level(logging.INFO, logger="project_board.relay.core_view")
    now = [1000.0]
    pool = cv.ViewerPool(clock=lambda: now[0])
    monkeypatch.setattr(cv, "VIEWERS", pool)
    paths = cv.package_paths()

    async def read_then_idle():
        await cv.answer_read(REQUEST, _source(tmp_path / "snap-1", "a" * 40), paths, state_root=tmp_path / "state",
                             project=PROJECT_REF)
        assert len(pool) == 1
        now[0] += cv.VIEWER_IDLE_SECONDS - 1
        pool.sweep()
        assert len(pool) == 1          # not yet idle long enough
        now[0] += 1
        pool.sweep()
        await asyncio.sleep(0.2)

    asyncio.run(read_then_idle())
    [pid] = _starts(package)
    assert len(pool) == 0 and not _alive(pid)
    assert any("event=close" in line and "reason=idle" in line for line in _viewer_lines(caplog))
    assert not list((tmp_path / "state").glob("viewer-*.json"))  # its config file goes with it


def test_the_host_cap_closes_the_oldest_idle_viewer_first(tmp_path, package, caplog, monkeypatch):
    caplog.set_level(logging.INFO, logger="project_board.relay.core_view")
    clock = [0.0]
    pool = cv.ViewerPool(max_viewers=2, clock=lambda: clock[0])
    monkeypatch.setattr(cv, "VIEWERS", pool)
    paths = cv.package_paths()

    async def three_projects():
        for index, project in enumerate(("work:project:one", "work:project:two", "work:project:three")):
            clock[0] = float(index)
            await cv.answer_read(REQUEST, _source(tmp_path / f"snap-{index}", "c" * 40), paths,
                                 state_root=tmp_path / "state", project=project)
        await asyncio.sleep(0.2)
        first, second, third = _starts(package)
        assert not _alive(first) and _alive(second) and _alive(third)
        assert len(pool) == 2
        await pool.aclose_all("test_end")

    asyncio.run(three_projects())
    assert any("reason=host_cap" in line and "project=work:project:one" in line for line in _viewer_lines(caplog))


@pytest.mark.parametrize("mode", ["stale", "stale_text"])
def test_a_stale_committed_index_is_a_visible_refusal_naming_the_files(tmp_path, package, mode, _fresh_viewers,
                                                                        caplog):
    caplog.set_level(logging.INFO, logger="project_board.relay.core_view")
    (package / "mode").write_text(mode, encoding="utf-8")
    paths = cv.package_paths()
    source = _source(tmp_path / "snap-1", "a" * 40)

    async def read_twice():
        errors = []
        for _ in range(2):
            with pytest.raises(cv.CoreViewError) as refused:
                await cv.answer_read(REQUEST, source, paths, state_root=tmp_path / "state", project=PROJECT_REF)
            errors.append(refused.value)
        warm = len(_fresh_viewers)
        await _fresh_viewers.aclose_all("test_end")
        return errors, warm

    (first, second), warm = asyncio.run(read_twice())
    assert first.code == second.code == "core_index_stale" and first.step == "index"
    if mode == "stale":
        # The relative files are named; an absolute or escaping path never reaches the reason.
        assert "data/wiki/project/a.md, data/skills/b.md and 3 more." in first.reason
        assert "/abs" not in first.reason and ".." not in first.reason
    # Not a timeout and not a dead viewer: it stays warm and answers the same at this commit.
    assert len(_starts(package)) == 1 and warm == 1
    assert any("event=refused code=core_index_stale" in line for line in _viewer_lines(caplog))


def test_a_stale_index_reaches_the_board_as_a_failed_read_with_its_code(tmp_path, package, core_clone):
    (package / "mode").write_text("stale", encoding="utf-8")
    board = _run(tmp_path, core_clone.workspace, _control("knowledge_search", {"query": "q"}))
    [fail] = board.named("project.core.view.fail")
    assert fail["payload"]["code"] == "core_index_stale"
    assert "data/wiki/project/a.md" in fail["payload"]["reason"]
    assert not board.named("project.core.view.publish")


def test_a_missing_index_and_ordinary_tool_errors():
    missing = cv.index_refusal({"isError": True, "structuredContent": {"code": "core_index_missing"}})
    assert missing is not None and missing.code == "core_index_missing"
    fmt = cv.index_refusal({"isError": True, "structuredContent": {"code": "core_index_stale", "reason": "format",
                                                                   "files": []}})
    assert fmt is not None and "older format" in fmt.reason
    # Any other refusal is the viewer's own answer: published unchanged, as before.
    assert cv.index_refusal({"isError": True, "content": [{"type": "text", "text": "Tool could not ..."}]}) is None
    assert cv.index_refusal({"structuredContent": {"code": "core_index_stale"}}) is None


def test_the_timeout_is_ninety_seconds():
    assert cv.CORE_VIEW_TIMEOUT_SECONDS == 90


def test_a_warm_viewer_ends_with_the_event_loop_that_started_it(tmp_path, package, _fresh_viewers, caplog):
    """The relay's loop ending (a restart in one process, or asyncio.run's end) closes and reaps its viewers."""

    caplog.set_level(logging.INFO, logger="project_board.relay.core_view")
    asyncio.run(cv.answer_read(REQUEST, _source(tmp_path / "snap-1", "a" * 40), cv.package_paths(),
                               state_root=tmp_path / "state", project=PROJECT_REF))
    [pid] = _starts(package)
    assert len(_fresh_viewers) == 0 and not _alive(pid)
    assert any("reason=loop_shutdown" in line for line in _viewer_lines(caplog))


# --- W1082: a viewer's own refusal names its code to the log and the page ----------------------------------------

@pytest.mark.parametrize("result,code", [
    ({"isError": True, "structuredContent": {"code": "viewer_index_unavailable"}}, "viewer_index_unavailable"),
    ({"isError": True, "content": [{"type": "text", "text":
      "Tool could not produce a valid result: project_unavailable: Project p cannot be served"}]}, "project_unavailable"),
    ({"isError": True, "structuredContent": {"code": "Not A Code"}, "content": [{"type": "text", "text": "x"}]},
     "viewer_refused"),
    ({"isError": True, "content": [{"type": "text", "text": "something else"}]}, "viewer_refused"),
])
def test_the_refusal_code_comes_from_the_structure_then_the_text(result, code):
    assert cv.refusal_code(result) == code


def test_a_viewer_refusal_is_published_with_its_code_and_logged(tmp_path, package, core_clone, caplog):
    caplog.set_level(logging.INFO, logger="project_board.relay.core_view")
    (package / "mode").write_text("refuse", encoding="utf-8")
    board = _run(tmp_path, core_clone.workspace, _control("knowledge_search", {"query": "q"}))
    [publish] = board.named("project.core.view.publish")
    answer = publish["payload"]["answer"]
    assert answer["isError"] is True
    assert answer["_meta"] == {"project": "fake", "refusal_code": "viewer_index_unavailable"}
    assert answer["content"][0]["text"].startswith("Tool could not produce a valid result:")  # otherwise unchanged
    assert any("event=refused code=viewer_index_unavailable" in line and "reason=tool" in line
               for line in _viewer_lines(caplog))


def test_a_viewer_that_ends_at_start_logs_its_exit_and_last_stderr_lines(tmp_path, caplog):
    """Seen 5 Dec 2026: the viewer ended at start and the log said only reason=initialize. Now its exit status and
    its last stderr lines are logged, with anything shaped like a credential masked."""

    import time as _time

    executable = tmp_path / "viewer"
    executable.write_text("#!/bin/sh\necho 'json: unknown field \"linked\"' >&2\necho 'token=abc123secret' >&2\n"
                          "exit 3\n", encoding="utf-8")
    executable.chmod(0o755)
    caplog.set_level(logging.WARNING)
    pool = cv.ViewerPool()

    async def start() -> None:
        await pool._start(("work:project:x", "c" * 40, "k" * 8), executable=str(executable), config={},
                          project="work:project:x", commit="c" * 40, cwd=tmp_path / "cwd",
                          deadline=_time.monotonic() + 10)

    with pytest.raises(Exception):
        asyncio.run(start())
    lines = [r.getMessage() for r in caplog.records if "viewer stderr" in r.getMessage()]
    assert len(lines) == 1
    assert "exit=3" in lines[0] and 'json: unknown field "linked"' in lines[0]
    assert "abc123secret" not in lines[0] and "[masked]" in lines[0]
