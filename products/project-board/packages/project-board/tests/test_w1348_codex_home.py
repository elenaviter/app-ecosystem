import asyncio
import json
from types import SimpleNamespace
from unittest.mock import Mock

from project_board.client import limit_state, relay

SESSION = "01a08da1-ee31-70a2-bf8d-8a08d55bdcf7"


def test_relay_reports_model_and_usage_from_the_bound_codex_home(tmp_path, monkeypatch):
    home = tmp_path / "account"
    day = home / "sessions" / "2026" / "12" / "10"
    day.mkdir(parents=True)
    at = "2026-12-10T12:00:00Z"
    events = [
        {"type": "turn_context", "payload": {"model": "gpt-6", "effort": "high"}},
        {"type": "event_msg", "payload": {"type": "token_count", "rate_limits": {
            "primary": {"used_percent": 20, "window_minutes": 300},
            "secondary": {"used_percent": 40, "window_minutes": 10080},
        }}},
    ]
    rollout = day / f"rollout-2026-12-10T12-00-00-{SESSION}.jsonl"
    rollout.write_text("".join(json.dumps({**event, "timestamp": at}) + "\n" for event in events))
    monkeypatch.setattr(limit_state, "CODEX_SESSIONS_ROOT", tmp_path / "default")
    monkeypatch.setattr(relay, "utc_now", lambda: at)
    monkeypatch.setattr(relay, "read_host_login", lambda _: None)
    adapter = SimpleNamespace(
        config=SimpleNamespace(worker_name="worker", runtime_kind="codex", runtime_session_id=SESSION),
        field=Mock(),
    )
    adapter.field.worker_listener_session.return_value = {"session_id": SESSION, "state": "listening"}
    adapter.field.runtime_model.return_value = None
    adapter.field.runtime_limit_state.return_value = None
    adapter.field.worker_board_record.return_value = {}
    adapter.field.wake_hold.return_value = None
    adapter.field.read_worker.return_value = {
        "model_session_binding": {"session_id": SESSION, "codex_home": str(home)},
    }

    [row] = relay.ProblemBoardHostRelayAdapter._listener_sessions(adapter)
    assert row["runtime_model"]["model"] == "gpt-6"
    assert [window["used_percent"] for window in row["limit_state"]["windows"]] == [20, 40]

    adapter.field.read_worker.return_value["model_session_binding"]["session_id"] = "another-session"
    [unbound] = relay.ProblemBoardHostRelayAdapter._listener_sessions(adapter)
    assert "runtime_model" not in unbound
    assert "limit_state" not in unbound


def _write_usage(root, session, percent):
    day = root / "2026" / "10" / "01"
    day.mkdir(parents=True)
    (day / f"rollout-2026-10-01T00-40-00-{session}.jsonl").write_text(json.dumps({
        "timestamp": "2026-10-01T00:41:10Z",
        "type": "event_msg",
        "payload": {"type": "token_count", "rate_limits": {
            "primary": {"used_percent": percent, "window_minutes": 300},
            "secondary": {"used_percent": percent + 1, "window_minutes": 10080},
        }},
    }) + "\n")


def test_supervisor_reads_the_bound_rollout_for_wakes_and_quota_merge(tmp_path, monkeypatch):
    from test_w438_quota_redemption import _held, NOW

    real_limit = relay.codex_limit_state
    real_session_limit = relay.session_with_limit_state
    host, identity, channel, field, supervisor, _ = _held(tmp_path, monkeypatch)
    monkeypatch.setattr(relay, "codex_limit_state", real_limit)
    monkeypatch.setattr(relay, "session_with_limit_state", real_session_limit)
    session = identity.runtime_session_id
    home = tmp_path / "account"
    default = tmp_path / "default"
    _write_usage(home / "sessions", session, 20)
    _write_usage(default, session, 60)
    monkeypatch.setattr(limit_state, "CODEX_SESSIONS_ROOT", default)

    binding = {"session_id": session, "codex_home": str(home)}
    read_worker = type(field).read_worker

    def read_bound_worker(store, name):
        return {**read_worker(store, name), "model_session_binding": binding}

    monkeypatch.setattr(type(field), "read_worker", read_bound_worker)
    supervisor._codex_quota_refresh_at[identity.worker_name] = float("inf")
    merge = Mock(side_effect=lambda state, *_args, **_kwargs: state)
    monkeypatch.setattr(relay, "merge_codex_quota", merge)
    held = {"kind": "rate_limited"}

    for expected in ([20, 21], [60, 61]):
        quota, error = asyncio.run(supervisor._refresh_codex_quota(field, channel, held, now=NOW))
        assert not error
        assert [window["used_percent"] for window in quota["windows"]] == expected

        async def capture_wake_read(_field, _channel, state, *, now):
            wake_reads.append(state)
            return state, ""

        wake_reads = []
        with monkeypatch.context() as patch:
            patch.setattr(supervisor, "_refresh_codex_quota", capture_wake_read)
            asyncio.run(supervisor._notify_available_input(host, channel))
        assert len(wake_reads) == 1
        assert [window["used_percent"] for window in wake_reads[0]["windows"]] == expected
        binding["session_id"] = "another-session"
