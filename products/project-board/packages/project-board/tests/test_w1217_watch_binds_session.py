"""W1217: a session the board started or resumed shows on the board as the running session it is.

8 Dec 2026, Mint: after a board Resume (and on every agent, in fact) the board read the agent's session as "unknown".
The board's model presence comes from a ``model_session`` sample the relay takes of the native session's process,
through the worker's ``model_session_binding``. That binding was written only by ``pb worker listen``, which a board
Run or Resume, or a hand resume, never runs; so there was no current process to sample. The watch every Claude Code
session keeps now binds the session it runs inside.
"""

from __future__ import annotations

from pathlib import Path

import pytest

from project_board.client.io import read_json
from project_board.client.store import SharedFieldStore

WORKER = "claude-code-8bf3f513-fc39-4615-a411-c960586d6875"
SESSION = "8bf3f513-fc39-4615-a411-c960586d6875"


@pytest.fixture
def field(tmp_path: Path) -> SharedFieldStore:
    store = SharedFieldStore(tmp_path / "shared-field")
    store.initialize(field_id="test-field")
    store.register_worker(worker_name=WORKER, runtime_kind="claude-code", capabilities=[], authority_label="synthetic",
                          runtime_session_id=SESSION)
    store.listen_worker(WORKER)              # an old listen, with no process found (the October one)
    return store


def _binding(**over):
    return {"session_id": SESSION, "bound_at": "2026-12-08T01:00:00+00:00", "pid": 1036653, "start": "tok-1", **over}


def _stored(field):
    return read_json(field._worker_path(WORKER)).get("model_session_binding")


def test_a_binding_that_found_the_session_process_replaces_a_missing_or_stale_one(field):
    assert field.refresh_session_binding(WORKER, _binding()) == "updated"
    assert _stored(field)["pid"] == 1036653 and _stored(field)["start"] == "tok-1"
    assert field.refresh_session_binding(WORKER, _binding(bound_at="2026-12-08T01:05:00+00:00")) == "unchanged"
    assert field.refresh_session_binding(WORKER, _binding(pid=2000, start="tok-2")) == "updated"   # a resumed process
    assert _stored(field)["pid"] == 2000


def test_the_listener_is_never_touched(field):
    before = read_json(field._worker_path(WORKER))["listener"]
    field.refresh_session_binding(WORKER, _binding())
    assert read_json(field._worker_path(WORKER))["listener"] == before


@pytest.mark.parametrize(("binding", "outcome"), [
    ({"session_id": SESSION, "bound_at": "x"}, "no_process"),                 # the walk found no runtime process
    (_binding(start=""), "no_process"),
    (_binding(session_id="another-session"), "other_session"),               # never another session's process
])
def test_nothing_is_written_without_this_sessions_process(field, binding, outcome):
    before = _stored(field)
    assert field.refresh_session_binding(WORKER, binding) == outcome
    assert _stored(field) == before


def test_a_suspended_or_retired_worker_is_left_alone(field):
    path = field._worker_path(WORKER)
    row = read_json(path)
    row["pool_status"] = "retired"
    from project_board.client.io import atomic_write_json
    atomic_write_json(path, row)
    assert field.refresh_session_binding(WORKER, _binding()) == "not_active"


def test_the_watch_binds_its_session_at_start_and_a_failure_never_stops_it():
    source = Path(__file__).resolve().parents[1].joinpath("src/project_board/client/cli.py").read_text(encoding="utf-8")
    watch = source[source.index('if args.worker_command == "watch":'):source.index('if args.worker_command == "detach":')]
    assert "field.refresh_session_binding(identity.worker_name, capture_session_binding(" in watch
    assert watch.index("record_watch_attachment") < watch.index("refresh_session_binding") < watch.index("worker_watch_events")
    assert "except Exception as exc:  # noqa: BLE001 - presence is informative; the watch is the wake" in watch
