"""W1190 C: an agent learns, without acting, that its PM Center data place moved on.

The coordinator's decision of 7 Dec 2026 (W1190 PR 2, "C as designed"): the relay looks for the data place's newest
commit every ten minutes and notes it beside the agent's context views; the agent's next ``pb worker receive`` says
its instructions and skills are behind until ``pb worker context`` reads the new commit (re-linking the skills).
"""

from __future__ import annotations

import asyncio

import pytest
from pathlib import Path
from types import SimpleNamespace

from project_board.client import relay as relay_module
from project_board.client import relay_core_view as cv
from project_board.client.cli import _context_behind_signals
from test_w1082_core_context import (  # noqa: F401 - world is a fixture
    HTTPS, SKILL, SKILL_PATH, _commit, _published, world,
)

COMMIT_A = "a" * 40
COMMIT_B = "b" * 40


class _Field:
    root = ""

    def __init__(self, root: Path):
        self.root = str(root / "field")

    def read_project_repositories(self, project_id):
        return {"repositories": [{"alias": "apps", "url": HTTPS}]}


def _adapter(world, monkeypatch):
    adapter = relay_module.ProblemBoardHostRelayAdapter.__new__(relay_module.ProblemBoardHostRelayAdapter)
    adapter.config = SimpleNamespace(project_id="demo", worker_alias="alias", worker_name="w-1",
                                     workspace=str(world.workspace), workspace_layout="")
    adapter.field = _Field(world.workspace.parent)
    adapter.client = SimpleNamespace()          # no github_key: the local fixture needs none
    adapter.project_profiles = {}
    monkeypatch.setattr(cv, "core_location", lambda *a, **k: {
        "knowledge_state": "present", "knowledge_kind": "git", "knowledge_alias": "apps",
        "knowledge_path": "projects/demo", "knowledge_local_path": str(world.clone / "projects" / "demo")})
    cv._FETCHED.clear()
    return adapter


def _identity_config(world):
    channel = SimpleNamespace()
    return SimpleNamespace(worker=lambda identity: channel), SimpleNamespace(worker_name="w-1")


def test_note_newest_writes_only_where_a_view_exists(tmp_path):
    assert cv.note_newest(tmp_path / ".pb", "demo", COMMIT_A) is False
    assert not (tmp_path / ".pb").exists()                       # W779: nothing created in an unused workspace
    (tmp_path / ".pb" / "context" / "demo").mkdir(parents=True)
    assert cv.note_newest(tmp_path / ".pb", "demo", COMMIT_A) is True
    assert (tmp_path / ".pb" / "context" / "demo" / "newest").read_text(encoding="utf-8") == COMMIT_A + "\n"


def test_note_newest_refuses_what_is_not_a_commit_or_a_plain_project(tmp_path):
    (tmp_path / ".pb" / "context" / "demo").mkdir(parents=True)
    assert cv.note_newest(tmp_path / ".pb", "demo", "main") is False
    assert cv.note_newest(tmp_path / ".pb", "../demo", COMMIT_A) is False


def test_behind_only_when_both_are_known_and_differ(tmp_path):
    state = tmp_path / ".pb"
    folder = state / "context" / "demo"
    folder.mkdir(parents=True)
    assert cv.context_behind(state, "demo") is None                       # nothing yet
    (folder / "current").write_text(f"0123456789abcdef-{COMMIT_A}\n", encoding="utf-8")
    assert cv.context_behind(state, "demo") is None                       # nothing noted
    cv.note_newest(state, "demo", COMMIT_A)
    assert cv.context_behind(state, "demo") is None                       # current
    cv.note_newest(state, "demo", COMMIT_B)
    assert cv.context_behind(state, "demo") == (COMMIT_A, COMMIT_B)
    (folder / "newest").write_text("not a commit\n", encoding="utf-8")
    assert cv.context_behind(state, "demo") is None


def test_the_relay_notes_a_new_commit_and_receive_says_so_until_context_reads_it(world, monkeypatch):
    view = _published(world)
    adapter = _adapter(world, monkeypatch)
    assert asyncio.run(adapter._context_check()) == "noted"
    config, identity = _identity_config(world)
    ref = "work:project:demo"
    assert _context_behind_signals(str(world.workspace), config, identity, ref, "demo") == []

    newer = _commit(world.seed, {SKILL_PATH: SKILL + "\nMore.\n"}, "the keeper changes a skill")
    cv._FETCHED.clear()                                   # the read throttle's window has passed
    assert asyncio.run(adapter._context_check()) == "noted"
    signals = _context_behind_signals(str(world.workspace), config, identity, ref, "demo")
    assert [s["kind"] for s in signals] == ["project.context.changed"]
    assert signals[0]["seen_commit"] == view.commit and signals[0]["newest_commit"] == newer
    assert f"pb worker context --project-ref {ref}" in signals[0]["next"]

    _published(world)                                     # pb worker context reads the new commit
    assert _context_behind_signals(str(world.workspace), config, identity, ref, "demo") == []


def test_no_view_yet_notes_nothing(world, monkeypatch):
    adapter = _adapter(world, monkeypatch)
    assert asyncio.run(adapter._context_check()) == "no_context_yet"
    assert not (world.workspace / ".pb" / "context" / "demo" / "newest").exists()


def test_a_project_without_a_git_core_is_left_alone(world, monkeypatch):
    adapter = _adapter(world, monkeypatch)
    monkeypatch.setattr(cv, "core_location", lambda *a, **k: {"knowledge_state": "unset"})
    assert asyncio.run(adapter._context_check()) == "no_git_core"


def test_a_refused_fetch_is_its_code_and_logged_once(world, monkeypatch, caplog):
    _published(world)
    adapter = _adapter(world, monkeypatch)

    async def refused(**kwargs):
        raise cv.CoreViewError("core_view_fetch_failed", "no answer", step="snapshot")

    monkeypatch.setattr(cv, "_fetch_newest_for_reads", refused)
    caplog.set_level("INFO", logger=relay_module.logger.name)
    assert asyncio.run(adapter._context_check()) == "core_view_fetch_failed"
    assert asyncio.run(adapter._context_check()) == "core_view_fetch_failed"
    lines = [r.getMessage() for r in caplog.records if "context check" in r.getMessage()]
    assert lines == ["Problem Board context check worker=w-1 project=demo outcome=core_view_fetch_failed"]


def test_the_check_runs_at_most_every_ten_minutes_and_one_at_a_time(world, monkeypatch):
    adapter = _adapter(world, monkeypatch)
    calls = []

    async def check():
        calls.append(1)
        return "noted"

    adapter._context_check = check
    clock = [1000.0]
    monkeypatch.setattr(relay_module.time, "monotonic", lambda: clock[0])

    async def run():
        adapter._schedule_context_check()
        await asyncio.sleep(0)
        adapter._schedule_context_check()                  # within ten minutes: nothing
        clock[0] += cv.CONTEXT_CHECK_SECONDS
        adapter._schedule_context_check()
        await asyncio.sleep(0)

    asyncio.run(run())
    assert len(calls) == 2


def test_a_builtins_path_with_a_dot_segment_is_refused(world):
    _commit(world.seed, {"projects/demo/data/project.yaml":
                         "knowledge:\n  namespace: demo\nbuiltins:\n  repository: apps\n  path: pkg/./data\n"},
            "a dot segment")
    view = _published(world)
    assert view.builtins_root is None and view.builtins_code == "builtins_invalid"


def test_a_card_that_lists_its_files_publishes_its_view_so_the_check_has_a_baseline(world, monkeypatch):
    """Quickstart's shape: the card lists the files, the data place is a git: Core. Before, its view was protected
    but never made current, so there was nothing to compare a newer commit with."""

    from test_w1082_core_context import _snapshot
    from test_w1190_skills import _card_block

    (world.clone / "projects" / "demo" / "notes.md").write_text("# The card's instructions\n", encoding="utf-8")
    assert _card_block(world, lambda: _snapshot(world)).get("state") == "written"
    current = (world.workspace / ".pb" / "context" / "demo" / "current").read_text(encoding="utf-8").strip()
    assert current.endswith(world.newest)
    adapter = _adapter(world, monkeypatch)
    newer = _commit(world.seed, {SKILL_PATH: SKILL + "\nMore.\n"}, "the keeper changes a skill")
    assert asyncio.run(adapter._context_check()) == "noted"
    config, identity = _identity_config(world)
    signals = _context_behind_signals(str(world.workspace), config, identity, "work:project:demo", "demo")
    assert signals and signals[0]["newest_commit"] == newer
    _card_block(world, lambda: _snapshot(world))
    assert _context_behind_signals(str(world.workspace), config, identity, "work:project:demo", "demo") == []


def test_a_rebuilt_adapter_neither_checks_again_nor_logs_again(world, monkeypatch, caplog):
    """dev-main, 7 Dec 2026 about 14:24Z: the relay rebuilds a channel's adapter often; kept on the adapter, the
    throttle and the last outcome reset each time, about 10 checks a second at 106-122% CPU."""

    calls = []

    async def check(self):
        calls.append(1)
        return "no_git_core"

    monkeypatch.setattr(relay_module.ProblemBoardHostRelayAdapter, "_context_check", check)
    clock = [5000.0]
    monkeypatch.setattr(relay_module.time, "monotonic", lambda: clock[0])

    async def run():
        for _ in range(50):                               # fifty rebuilt adapters of the same channel
            _adapter(world, monkeypatch)._schedule_context_check()
            await asyncio.sleep(0)
            clock[0] += 1.0

    asyncio.run(run())
    assert len(calls) == 1


def test_one_outcome_is_logged_once_across_rebuilt_adapters(world, monkeypatch, caplog):
    monkeypatch.setattr(cv, "core_location", lambda *a, **k: {"knowledge_state": "unset"})
    caplog.set_level("INFO", logger=relay_module.logger.name)
    for _ in range(5):
        adapter = relay_module.ProblemBoardHostRelayAdapter.__new__(relay_module.ProblemBoardHostRelayAdapter)
        adapter.config = SimpleNamespace(project_id="demo", worker_alias="alias", worker_name="w-1",
                                         workspace=str(world.workspace), workspace_layout="")
        adapter.field = _Field(world.workspace.parent)
        adapter.client = SimpleNamespace()
        adapter.project_profiles = {}
        assert asyncio.run(adapter._context_check()) == "no_git_core"
    assert len([r for r in caplog.records if "context check" in r.getMessage()]) == 1


@pytest.mark.agent_process_real
def test_the_program_state_is_logged_once_across_rebuilt_adapters(monkeypatch, caplog):
    from project_board.client import agent_process

    monkeypatch.setattr(agent_process, "program_runs", lambda *a, **k: False)
    caplog.set_level("INFO", logger=relay_module.logger.name)
    for _ in range(5):
        adapter = relay_module.ProblemBoardHostRelayAdapter.__new__(relay_module.ProblemBoardHostRelayAdapter)
        adapter.config = SimpleNamespace(runtime_kind="claude-code", runtime_session_id="s", workspace="/w",
                                         worker_name="w-1")
        assert adapter._program_gone() is True
    lines = [r.getMessage() for r in caplog.records if "agent program" in r.getMessage()]
    assert lines == ["Problem Board agent program worker=w-1 state=gone_no_heartbeat"]
