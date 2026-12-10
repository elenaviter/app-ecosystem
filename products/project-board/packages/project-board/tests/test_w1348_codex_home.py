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
