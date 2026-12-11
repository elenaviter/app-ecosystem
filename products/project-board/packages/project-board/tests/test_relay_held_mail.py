"""Mail queued while the host relay is paused for a rate limit says so, with the time.

Before, the relay's drain returned nothing while the host was quiet (up to an
hour) and the sender saw a plain "queued", the same as an ordinary send
(overload map, gap 1).
"""

from __future__ import annotations

import inspect
import json
from pathlib import Path

from project_board.client import cli
from project_board.client.relay_pacing import PACING_FILENAME, RelayPacing, host_relay_hold

NOW = 1_800_000_000.0


def _config(tmp_path: Path) -> Path:
    config = tmp_path / "relay.yaml"
    config.write_text("{}", encoding="utf-8")
    return config


def test_no_pacing_file_or_no_pause_holds_nothing(tmp_path: Path) -> None:
    config = _config(tmp_path)
    assert host_relay_hold(config, now=NOW) is None
    (tmp_path / PACING_FILENAME).write_text(json.dumps({"host_quiet_until": NOW - 5}), encoding="utf-8")
    assert host_relay_hold(config, now=NOW) is None


def test_a_paused_host_names_the_end_and_the_wait(tmp_path: Path) -> None:
    config = _config(tmp_path)
    pacing = RelayPacing(tmp_path / PACING_FILENAME, clock=lambda: NOW)
    refusal = RuntimeError("rate limited")
    refusal.details = {"status": 429, "retry_after_seconds": 1_200}  # type: ignore[attr-defined]
    assert pacing.observe(refusal) is True, "the relay itself writes the pause"
    hold = host_relay_hold(config, now=NOW)
    assert hold is not None
    assert hold["retry_after_seconds"] == 1_200
    assert hold["held_until"].startswith("2027-01-15T08:")


def test_a_broken_or_absurd_pacing_file_holds_nothing(tmp_path: Path) -> None:
    config = _config(tmp_path)
    path = tmp_path / PACING_FILENAME
    path.write_text("not json", encoding="utf-8")
    assert host_relay_hold(config, now=NOW) is None
    path.write_text(json.dumps({"host_quiet_until": NOW + 10 * 24 * 3600}), encoding="utf-8")
    assert host_relay_hold(config, now=NOW) is None, "past the relay's own cap is not believed"
    path.write_text(json.dumps(["a list"]), encoding="utf-8")
    assert host_relay_hold(config, now=NOW) is None


def test_a_queued_send_carries_the_hold_and_tells_the_sender_not_to_resend() -> None:
    source = inspect.getsource(cli._worker_command)
    assert "hold = host_relay_hold(path) if channel is not None else None" in source
    assert 'if hold is not None and result.get("delivery_status") == "queued":' in source
    assert "It is sent then by itself; " in source
    assert "do not send it again." in source
