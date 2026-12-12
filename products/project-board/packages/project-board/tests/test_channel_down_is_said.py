"""receive and watch say when this session's channel can't carry mail, never only "OK, items 0".

On 12 Dec 2026 a credential store that stopped answering left three agents' channels reconnecting for about five hours.
Every receive printed OK and "items 0", the same as a healthy empty inbox, and the watch stayed quiet; the outage showed
only when a coordinate call was refused. Now receive names the channel's state, reason and next attempt and exits 3,
and the watch emits one event when the channel goes down and one when it is back.
"""

from __future__ import annotations

import itertools
from pathlib import Path

from project_board.client import cli, relay_pacing as pacing, worker_watch
from project_board.client.render import render_envelope
from project_board.client.store import SharedFieldStore
from project_board.contract.worker_identity import WorkerSessionIdentity

from relay_helpers import make_host

REASON = "oauth_credential_custody_timeout"


def _fail(host, identity) -> None:
    state = pacing.RelayPacing(Path(host.path).parent / pacing.PACING_FILENAME, rng=lambda: 1.0)
    state.record_failure(identity.worker_name, REASON)


def _registered(tmp_path, monkeypatch):
    host, identity, channel = make_host(tmp_path)
    field = SharedFieldStore(host.field_root)
    field.initialize(field_id="channel-down")
    field.register_worker(
        worker_name=channel.worker_name, worker_identity=channel.worker_identity,
        runtime_kind=channel.runtime_kind, runtime_session_id=channel.runtime_session_id,
        capabilities=[], authority_label="connection-hub:fixture-card", control_plane_state="published",
    )
    field.listen_worker(channel.worker_name)
    monkeypatch.setattr(cli, "_identity", lambda args: WorkerSessionIdentity.create(args.runtime_kind, args.runtime_session_id))
    return host, identity, channel


def _argv(host, identity, *extra: str) -> list[str]:
    return [
        "worker", "receive", *extra, "--config", str(host.path),
        "--runtime-kind", identity.runtime_kind, "--runtime-session-id", identity.runtime_session_id,
    ]


# -- the view ----------------------------------------------------------------------------------------------------------


def test_an_active_channel_with_no_failure_is_not_down(tmp_path):
    host, _identity, channel = make_host(tmp_path)
    assert cli.channel_down_view(host.path, channel) is None


def test_a_reconnecting_channel_is_down_with_the_refusal_coordinate_gives(tmp_path):
    host, identity, channel = make_host(tmp_path)
    _fail(host, identity)

    view = cli.channel_down_view(host.path, channel)

    assert view["state"] == "reconnecting"
    assert view["code"] == "work_coordinate_channel_reconnecting"
    assert view["reason"] == REASON
    assert view["attempts"] == 1
    assert view["next_attempt_at"]
    assert REASON in view["message"]


def test_a_channel_waiting_for_authorization_is_down(tmp_path):
    host, _identity, channel = make_host(tmp_path, authorized=False)
    view = cli.channel_down_view(host.path, channel)
    assert view is not None
    assert view["state"] == channel.state != "active"


def test_no_channel_is_not_reported_as_down(tmp_path):
    host, _identity, _channel = make_host(tmp_path)
    assert cli.channel_down_view(host.path, None) is None


# -- receive -----------------------------------------------------------------------------------------------------------


def test_receive_on_a_down_channel_names_it_first_and_exits_3(tmp_path, monkeypatch, capsys):
    host, identity, _channel = _registered(tmp_path, monkeypatch)
    _fail(host, identity)

    code = cli.main(_argv(host, identity, "--format", "brief"))
    lines = capsys.readouterr().out.splitlines()

    assert code == cli.RECEIVE_EXIT_CHANNEL_DOWN == 3
    down = next(i for i, line in enumerate(lines) if line.startswith("CHANNEL DOWN: "))
    delivery = next(i for i, line in enumerate(lines) if line.startswith("delivery: items 0"))
    assert down < delivery
    assert f"CHANNEL DOWN: reconnecting · {REASON} · attempt 1, next attempt " in lines[down]
    assert lines[down].endswith("(work_coordinate_channel_reconnecting)")


def test_receive_on_a_healthy_empty_inbox_says_nothing_about_the_channel_and_exits_0(tmp_path, monkeypatch, capsys):
    host, identity, _channel = _registered(tmp_path, monkeypatch)

    code = cli.main(_argv(host, identity, "--format", "brief"))
    out = capsys.readouterr().out

    assert code == 0
    assert "CHANNEL DOWN" not in out
    assert "delivery: items 0" in out


def test_receive_json_carries_the_channel_and_still_exits_3(tmp_path, monkeypatch, capsys):
    host, identity, _channel = _registered(tmp_path, monkeypatch)
    _fail(host, identity)

    parser = cli.build_parser()
    result = cli._worker_command(parser.parse_args(_argv(host, identity)))
    assert result["channel_down"]["code"] == "work_coordinate_channel_reconnecting"
    assert result["delivery"]["item_count"] == 0

    assert cli.main(_argv(host, identity, "--format", "json")) == 3
    capsys.readouterr()


def _queued(host, channel) -> dict:
    """One message waiting in this session's local inbox, sent by another worker of a project it attends."""

    field = SharedFieldStore(host.field_root)
    field.register_worker(worker_name="codex-sender", runtime_kind="codex", capabilities=[], authority_label="authority:sender")
    field.create_project(project_id="channel-down", title="Channel down", goal="Leases are never hidden.", owner="operator")
    field.sync_worker_attendances(channel.worker_name, ["work:project:channel-down"])
    return field.send_mail(
        "channel-down", sender="codex-sender", recipient=channel.worker_name, kind="request",
        subject="Queued before the outage", body="BODY", idempotency_key="queued-1",
    )


def test_a_down_channel_with_queued_mail_still_hands_out_the_leases_and_exits_3(tmp_path, monkeypatch, capsys):
    host, identity, channel = _registered(tmp_path, monkeypatch)
    sent = _queued(host, channel)
    _fail(host, identity)

    code = cli.main(_argv(host, identity, "--format", "brief"))
    out = capsys.readouterr().out

    assert code == 3
    assert "CHANNEL DOWN: reconnecting" in out
    assert "subject: Queued before the outage" in out
    assert f"message_ref: {sent['message_ref']}" in out
    assert "lease_id: lease_" in out


def test_a_channel_read_that_fails_never_hides_the_leased_mail(tmp_path, monkeypatch, capsys):
    host, identity, channel = _registered(tmp_path, monkeypatch)
    _queued(host, channel)

    def broken(*_args, **_kwargs):
        raise OSError("relay state unreadable")

    monkeypatch.setattr(cli, "channel_down_view", broken)
    monkeypatch.setattr(cli, "channel_status", broken)

    code = cli.main(_argv(host, identity, "--format", "brief"))
    out = capsys.readouterr().out

    assert code == 0
    assert "subject: Queued before the outage" in out
    assert "lease_id: lease_" in out
    assert "CHANNEL DOWN" not in out


def test_the_brief_line_without_a_retry_time_names_state_reason_and_code():
    envelope = {"ok": True, "result": {
        "schema": "problem-board.worker-input.v1",
        "delivery": {"item_count": 0, "remaining_count": 0, "has_more": False},
        "active_leases": {"acquired_now_count": 0, "already_held_count": 0, "total_held_count": 0},
        "items": [],
        "channel_down": {"state": "disabled", "code": "work_worker_channel_not_active", "reason": "",
                         "message": "This session's worker channel was disabled by the operator on this machine."},
    }}
    lines = render_envelope(envelope, worker_flags=[]).splitlines()
    assert "CHANNEL DOWN: disabled · - · new mail can't arrive until it is back (work_worker_channel_not_active)" in lines


# -- watch -------------------------------------------------------------------------------------------------------------


class _NoWait:
    def __init__(self, *_args, **_kwargs) -> None:
        pass

    def __enter__(self):
        return self

    def __exit__(self, *_exc) -> None:
        return None

    def wait(self, _seconds: float) -> None:
        return None


def _events(tmp_path, monkeypatch, views):
    monkeypatch.setattr(worker_watch, "WorkerWakeListener", _NoWait)
    field = SharedFieldStore(tmp_path / "shared-field")
    field.initialize(field_id="watch-channel")
    field.register_worker(
        worker_name="claude-code-alpha", runtime_kind="claude-code", runtime_session_id="alpha",
        capabilities=[], authority_label="authority:alpha",
    )
    field.listen_worker("claude-code-alpha", check_interval_seconds=300)
    calls = []
    source = iter(views)

    def check():
        calls.append(1)
        view = next(source, None)
        if isinstance(view, Exception):
            raise view
        return view

    return worker_watch.worker_watch_events(
        field, worker_name="claude-code-alpha", check_interval_seconds=300, coalesce_seconds=0, channel_check=check,
    ), calls


DOWN = {"state": "reconnecting", "code": "work_coordinate_channel_reconnecting", "reason": REASON,
        "attempts": 3, "next_attempt_at": "2026-12-12T09:08:40Z", "message": "not open"}


def test_watch_emits_one_down_event_while_the_relay_retries_and_one_when_it_is_back(tmp_path, monkeypatch):
    later = {**DOWN, "attempts": 4, "next_attempt_at": "2026-12-12T09:37:50Z"}
    events, calls = _events(tmp_path, monkeypatch, [None, DOWN, later, later, None])

    down, restored = itertools.islice(events, 2)

    assert down["event"] == "problem_board.channel_down"
    assert down["worker"] == "claude-code-alpha"
    assert (down["state"], down["code"], down["reason"], down["attempts"]) == (
        "reconnecting", "work_coordinate_channel_reconnecting", REASON, 3)
    assert "message" not in down
    assert "pb status" in down["instruction"]
    assert restored["event"] == "problem_board.channel_restored"
    assert "pb worker receive" in restored["instruction"]
    assert len(calls) == 5  # the two retries in between moved only next_attempt_at: no event


def test_a_watch_started_on_a_down_channel_says_so_at_once(tmp_path, monkeypatch):
    events, _calls = _events(tmp_path, monkeypatch, [DOWN])
    assert next(events)["event"] == "problem_board.channel_down"


def test_a_new_reason_is_a_new_down_event(tmp_path, monkeypatch):
    other = {**DOWN, "reason": "oauth_metadata_request_failed"}
    events, _calls = _events(tmp_path, monkeypatch, [DOWN, other])
    first, second = itertools.islice(events, 2)
    assert (first["reason"], second["reason"]) == (REASON, "oauth_metadata_request_failed")


def test_an_unreadable_channel_state_changes_nothing_and_the_watch_goes_on(tmp_path, monkeypatch):
    events, calls = _events(tmp_path, monkeypatch, [OSError("host config unreadable"), DOWN])
    assert next(events)["event"] == "problem_board.channel_down"
    assert len(calls) == 2
