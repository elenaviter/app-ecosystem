"""W1091 (slice 3): a machine's name and transcribe switch set from the board, applied by that machine's relay.

The board sends the request as its own quiet notice; the relay checks it is the board's and names this machine,
applies it with the host config writer `pb host configure` uses, reports project.machine.settings.report with the
outcome and the settings it now holds, and publishes the machine again at once.
"""

from __future__ import annotations

import asyncio
import dataclasses
import json
from types import SimpleNamespace

import pytest

from project_board.client import host_config, host_settings
from project_board.client import relay_transcriber as rt
from project_board.contract.errors import DomainError

WORKER = "claude-code-a7b7935d-a064-43ec-937e-2b94f1660b68"
PROJECT = "work:project:demo-project-0a1b2c3d"


def _request(**fields):
    request = {"request_id": "req-1", "project_ref": PROJECT, "host_id": "host-one", "revision": 1,
               "host_label": "Office Mac", "transcribe": True}
    request.update(fields)
    return {key: value for key, value in request.items() if value is not None}


def _board_notice(request=None, *, sender_identity=None, mail_kind="update"):
    """The control as the board serializes it (_enqueue_board_notice, then the control descriptor)."""

    mail = {"kind": mail_kind, "subject": "Machine settings", "body": "x",
            "payload": {host_settings.PAYLOAD_KEY: request if request is not None else _request()},
            "source_message_ref": "work:mail:x", "correlation_id": "x", "reply_to": "", "work_ref": "",
            "identity_ref": ""}
    return {"ref": "work:control:command_1", "object_kind": "control", "project_ref": PROJECT, "work_ref": "",
            "sender": "control-plane",
            "sender_identity": sender_identity or {"kind": "service", "label": "Project Board",
                                                   "worker_name": "control-plane"},
            "recipient": WORKER, "kind": "mail", "subject": mail["subject"], "payload": {"mail": mail},
            "created_at": "2026-12-02T19:30:00Z"}


# --- notice ----------------------------------------------------------------------------------------------------

def test_the_boards_request_is_read():
    assert host_settings.notice(_board_notice()) == host_settings.HostSettingsRequest(
        request_id="req-1", project_ref=PROJECT, host_id="host-one", revision=1, host_label="Office Mac",
        transcribe=True)
    assert host_settings.notice(_board_notice(_request(transcribe=False))).transcribe is False


def test_a_control_without_the_key_is_not_a_request():
    assert host_settings.notice({"kind": "mail", "payload": {"mail": {"payload": {"other": 1}}}}) is None


@pytest.mark.parametrize("forged", [
    {"sender_identity": {"kind": "worker", "worker_name": "claude-code-someone"}},
    {"sender_identity": {"kind": "service", "worker_name": "another-service"}},
    {"mail_kind": "request"},
])
def test_only_the_board_asks_a_machine_to_change(forged):
    with pytest.raises(DomainError) as caught:
        host_settings.notice(_board_notice(**forged))
    assert caught.value.code == "work_relay_host_settings_not_from_board"


@pytest.mark.parametrize("request_", [
    _request(host_label=""),                                  # an empty name
    _request(host_label="x" * (host_settings.LABEL_MAX + 1)),  # too long
    _request(host_label="bad\x07name"),                       # not printable
    _request(transcribe="off"),                               # not a boolean
    _request(host_label=None),                                # not the complete settings
    _request(transcribe=None),                                # not the complete settings
    _request(request_id="bad id"),
    _request(project_ref="not-a-project"),
    _request(revision=None),                                  # no revision
    _request(revision=0),
    _request(revision="2"),
    _request(revision=True),
    {**_request(), "allowed_roots": ["/"]},                   # a field the board cannot set
])
def test_a_malformed_request_is_refused_never_applied(request_):
    with pytest.raises(DomainError) as caught:
        host_settings.notice(_board_notice(request_))
    assert caught.value.code == "work_relay_host_settings_invalid"


def test_a_name_is_trimmed_to_single_spaces():
    assert host_settings.notice(_board_notice(_request(host_label="  Office   Mac "))).host_label == "Office Mac"


# --- apply -----------------------------------------------------------------------------------------------------

def test_a_request_for_this_machine_is_applied_with_the_configure_writer(tmp_path):
    from relay_helpers import make_host

    host, _identity, _channel = make_host(tmp_path)
    request = host_settings.notice(_board_notice(_request(transcribe=False)))
    answer = host_settings.apply(host.path, request)
    assert answer == {"request_id": "req-1", "host_id": "host-one", "state": "applied",
                      "host_label": "Office Mac", "transcribe": False}
    held = host_config.HostRelayConfig.load(host.path)
    assert (held.host_label, held.transcribe) == ("Office Mac", False)


def test_a_request_for_another_machine_changes_nothing(tmp_path):
    from relay_helpers import make_host

    host, _identity, _channel = make_host(tmp_path)
    before = host.path.read_text()
    answer = host_settings.apply(host.path, host_settings.notice(_board_notice(_request(host_id="host-two"))))
    assert answer["state"] == "refused" and answer["code"] == "work_relay_host_settings_other_host"
    # Nothing of this machine is said under another machine's id (review).
    assert "host_label" not in answer and "transcribe" not in answer
    assert host.path.read_text() == before


def test_a_failed_write_is_refused_and_the_config_is_kept(tmp_path, monkeypatch):
    from relay_helpers import make_host

    host, _identity, _channel = make_host(tmp_path)
    before = host.path.read_text()

    def broken(*_args, **_kwargs):
        raise DomainError("work_host_config_write_failed", "disk full")

    monkeypatch.setattr(host_config, "update_host_config", broken)
    answer = host_settings.apply(host.path, host_settings.notice(_board_notice()))
    assert answer["state"] == "refused" and answer["code"] == "work_host_config_write_failed"
    assert host.path.read_text() == before


def test_the_report_carries_no_path_or_host_detail(tmp_path):
    from relay_helpers import make_host

    host, _identity, _channel = make_host(tmp_path)
    answer = host_settings.apply(host.path, host_settings.notice(_board_notice()))
    assert set(answer) == {"request_id", "host_id", "state", "host_label", "transcribe"}
    assert str(tmp_path) not in json.dumps(answer)


# --- relay ------------------------------------------------------------------------------------------------------

def test_the_supervisor_applies_reports_with_its_own_card_and_republishes(tmp_path, monkeypatch):
    from project_board.client import cli
    from relay_helpers import make_host, make_supervisor

    host, _identity, channel = make_host(tmp_path)
    supervisor = make_supervisor(host)
    reported, published = [], []

    async def fake_direct(*, config, channel, action, object_ref, payload, transport_request_id=""):
        reported.append({"action": action, "object_ref": object_ref, "payload": dict(payload),
                         "profile": channel.profile})
        return {"ok": True}

    @dataclasses.dataclass(frozen=True)
    class Config:   # as the real RelayConfig: a frozen dataclass, replaced, never mutated
        host_label: str

    class Adapter:
        def __init__(self):
            self.config = Config(host_label="Local machine")
            self._published_interval = 30
            self.client = SimpleNamespace(connection_generation=1, connected=True)   # as a real adapter has
            self._attendance_cache = {"items": []}

        async def _publish_worker(self, *, reconcile_ceiling_seconds):
            published.append(self.config.host_label)

    monkeypatch.setattr(cli, "_coordinate_direct", fake_direct)
    supervisor._transcriber = SimpleNamespace(connected=lambda *_args: None)
    supervisor._sessions[channel.worker_name] = SimpleNamespace(closing=False, adapter=Adapter())

    async def scenario():
        handled, summary, reason = supervisor._host_settings_notice(
            channel.worker_name, host_settings.notice(_board_notice()))
        assert (handled, summary, reason) == (True, "machine settings request taken", "")
        await asyncio.gather(*list(supervisor._host_settings_tasks))

    asyncio.run(scenario())
    assert reported == [{"action": host_settings.REPORT_ACTION, "object_ref": PROJECT, "profile": channel.profile,
                         "payload": {"request_id": "req-1", "host_id": "host-one", "state": "applied",
                                     "host_label": "Office Mac", "transcribe": True}}]
    assert published == ["Office Mac"]   # the board sees the new name at once


def test_a_refused_request_is_reported_and_nothing_is_republished(tmp_path, monkeypatch):
    from project_board.client import cli
    from relay_helpers import make_host, make_supervisor

    host, _identity, channel = make_host(tmp_path)
    supervisor = make_supervisor(host)
    reported = []

    async def fake_direct(*, config, channel, action, object_ref, payload, transport_request_id=""):
        reported.append(dict(payload))
        return {"ok": True}

    async def no_publish(_label):
        raise AssertionError("republished after a refusal")

    monkeypatch.setattr(cli, "_coordinate_direct", fake_direct)
    monkeypatch.setattr(supervisor, "_host_settings_changed", no_publish)

    async def scenario():
        supervisor._host_settings_notice(channel.worker_name,
                                         host_settings.notice(_board_notice(_request(host_id="host-two"))))
        await asyncio.gather(*list(supervisor._host_settings_tasks))

    asyncio.run(scenario())
    assert [r["state"] for r in reported] == ["refused"]
    assert reported[0]["code"] == "work_relay_host_settings_other_host"


def test_a_worker_not_enrolled_here_is_refused(tmp_path):
    from relay_helpers import make_host, make_supervisor

    host, _identity, _channel = make_host(tmp_path)
    handled, _summary, reason = make_supervisor(host)._host_settings_notice(
        "claude-code-not-here", host_settings.notice(_board_notice()))
    assert not handled and reason == "work_relay_worker_not_enrolled"


def test_a_switched_off_machine_says_so_among_its_capabilities():
    assert rt.CAPABILITY_OFF == "transcriber-off" != rt.CAPABILITY_READY


# --- the adapter's control loop -------------------------------------------------------------------------------------

class _Client:
    def __init__(self, items):
        self.items = items
        self.calls = []
        self.connection_generation = 0
        self.connected = True

    async def action(self, *, object_ref, action, payload):
        self.calls.append({"object_ref": object_ref, "action": action, "payload": payload})
        if action == "control.pull":
            return {"lease_id": "lease-1", "items": self.items}
        return {"applied": True}


def _adapter(client, handler):
    from project_board.client import relay as relay_module

    adapter = relay_module.ProblemBoardHostRelayAdapter.__new__(relay_module.ProblemBoardHostRelayAdapter)
    adapter.config = SimpleNamespace(
        project_id="demo-project-0a1b2c3d", relay_id="relay-dev-main", worker_name=WORKER,
        reconcile_ceiling_seconds=30, allow_session_resume_view=False, allowed_control_kinds=("mail",),
        max_control_bytes=65536, allowed_peer_workers=("control-plane",))
    adapter.client = client
    adapter._transcription_notice = None
    adapter._card_link_notice = None
    adapter._host_settings_notice = handler
    adapter._extra_capabilities = None
    return adapter


def test_the_adapter_hands_the_request_to_the_supervisor_and_never_to_the_inbox():
    seen = []
    client = _Client([_board_notice()])
    adapter = _adapter(client, lambda worker, request: seen.append((worker, request.request_id))
                       or (True, "machine settings request taken", ""))
    asyncio.run(adapter._pull_controls())   # no field store here: an inbox write would raise
    assert seen == [(WORKER, "req-1")]
    [settle] = [call for call in client.calls if call["action"] == "control.acknowledge"]
    assert settle["payload"]["result_summary"] == "machine settings request taken"


def test_a_forged_request_is_refused_by_the_adapter_and_never_applied():
    seen = []
    forged = _board_notice(sender_identity={"kind": "worker", "worker_name": "claude-code-someone"})
    client = _Client([forged])
    adapter = _adapter(client, lambda worker, request: seen.append(request) or (True, "x", ""))
    asyncio.run(adapter._pull_controls())
    assert seen == []
    [settle] = [call for call in client.calls if call["action"] == "control.refuse"]
    assert settle["payload"]["result"] == {"host_settings": {"refused": "work_relay_host_settings_not_from_board"}}


def test_without_a_handler_the_request_is_refused_not_delivered():
    client = _Client([_board_notice()])
    asyncio.run(_adapter(client, None)._pull_controls())
    [settle] = [call for call in client.calls if call["action"] == "control.refuse"]
    assert settle["payload"]["result"] == {"host_settings": {"refused": "work_relay_host_settings_unavailable"}}



# --- durable from admission to receipt (review P1) ----------------------------------------------------------------

def _supervisor_with_report(tmp_path, monkeypatch, *, fail_reports=0):
    from project_board.client import cli
    from relay_helpers import make_host, make_supervisor

    host, _identity, channel = make_host(tmp_path)
    supervisor = make_supervisor(host)
    reported = []
    failures = {"left": fail_reports}

    async def fake_direct(*, config, channel, action, object_ref, payload, transport_request_id=""):
        reported.append(dict(payload))
        if failures["left"]:
            failures["left"] -= 1
            raise ConnectionError("lost")
        return {"ok": True}

    monkeypatch.setattr(cli, "_coordinate_direct", fake_direct)
    return host, channel, supervisor, reported


def _drain(supervisor):
    async def run():
        while supervisor._host_settings_tasks:
            await asyncio.gather(*list(supervisor._host_settings_tasks))

    asyncio.run(run())


def _writes(monkeypatch):
    calls = []
    real = host_config.update_host_config

    def counting(*args, **kwargs):
        calls.append(kwargs)
        return real(*args, **kwargs)

    monkeypatch.setattr(host_config, "update_host_config", counting)
    return calls


def test_the_request_is_recorded_before_the_control_is_acknowledged(tmp_path, monkeypatch):
    host, channel, supervisor, _reported = _supervisor_with_report(tmp_path, monkeypatch)
    ledger = supervisor._host_settings_ledger(host)

    async def scenario():
        handled, _summary, _reason = supervisor._host_settings_notice(
            channel.worker_name, host_settings.notice(_board_notice()))
        assert handled
        assert ledger.get("req-1")["state"] == "pending"   # durable before the adapter acknowledges
        await asyncio.gather(*list(supervisor._host_settings_tasks))

    asyncio.run(scenario())
    assert ledger.get("req-1")["state"] == "reported"


def test_a_stop_before_applying_resumes_after_restart(tmp_path, monkeypatch):
    from relay_helpers import make_supervisor

    host, channel, _first, reported = _supervisor_with_report(tmp_path, monkeypatch)
    ledger = host_settings.HostSettingsLedger(host.field_root / "host-settings.json")
    ledger.admit(host_settings.notice(_board_notice()), channel.worker_name)   # then the relay stopped
    restarted = make_supervisor(host)

    async def scenario():
        restarted._resume_host_settings_once(host)
        await asyncio.gather(*list(restarted._host_settings_tasks))

    asyncio.run(scenario())
    assert [r["state"] for r in reported] == ["applied"]
    assert host_config.HostRelayConfig.load(host.path).host_label == "Office Mac"
    assert ledger.get("req-1")["state"] == "reported"


def test_a_lost_report_is_resent_with_the_same_answer_and_never_applied_twice(tmp_path, monkeypatch):
    from project_board.client import relay as relay_module
    from relay_helpers import make_supervisor

    monkeypatch.setattr(relay_module, "HOST_SETTINGS_REPORT_RETRY_SECONDS", (0.0,))
    host, channel, supervisor, reported = _supervisor_with_report(tmp_path, monkeypatch, fail_reports=1)
    writes = _writes(monkeypatch)

    async def first():
        supervisor._host_settings_notice(channel.worker_name, host_settings.notice(_board_notice()))
        await asyncio.gather(*list(supervisor._host_settings_tasks))

    asyncio.run(first())
    ledger = supervisor._host_settings_ledger(host)
    assert ledger.get("req-1")["state"] == "applied"   # applied, report lost: kept for a resend
    restarted = make_supervisor(host)

    async def second():
        restarted._resume_host_settings_once(host)
        await asyncio.gather(*list(restarted._host_settings_tasks))

    asyncio.run(second())
    assert len(writes) == 1                             # applied once
    assert reported[0] == reported[1]                   # the same answer, twice
    assert ledger.get("req-1")["state"] == "reported"


def test_a_redelivered_request_already_reported_is_only_acknowledged(tmp_path, monkeypatch):
    host, channel, supervisor, reported = _supervisor_with_report(tmp_path, monkeypatch)
    writes = _writes(monkeypatch)

    async def scenario():
        supervisor._host_settings_notice(channel.worker_name, host_settings.notice(_board_notice()))
        await asyncio.gather(*list(supervisor._host_settings_tasks))
        again = supervisor._host_settings_notice(channel.worker_name, host_settings.notice(_board_notice()))
        assert again == (True, "machine settings request already reported", "")

    asyncio.run(scenario())
    assert len(writes) == 1 and len(reported) == 1


def test_a_stale_request_is_refused_and_changes_nothing(tmp_path, monkeypatch):
    host, channel, supervisor, reported = _supervisor_with_report(tmp_path, monkeypatch)

    async def scenario():
        supervisor._host_settings_notice(channel.worker_name,
                                         host_settings.notice(_board_notice(_request(revision=5, request_id="new"))))
        await asyncio.gather(*list(supervisor._host_settings_tasks))
        supervisor._host_settings_notice(
            channel.worker_name,
            host_settings.notice(_board_notice(_request(revision=3, request_id="old", host_label="Old name"))))
        await asyncio.gather(*list(supervisor._host_settings_tasks))

    asyncio.run(scenario())
    assert [(r["request_id"], r["state"], r.get("code", "")) for r in reported] == [
        ("new", "applied", ""), ("old", "refused", "work_relay_host_settings_stale")]
    assert "host_label" not in reported[1]
    assert host_config.HostRelayConfig.load(host.path).host_label == "Office Mac"


def test_an_unreadable_config_is_refused_at_the_control(tmp_path):
    from relay_helpers import make_host, make_supervisor

    host, _identity, channel = make_host(tmp_path)
    supervisor = make_supervisor(host)
    host.path.write_text("{not json")
    handled, summary, reason = supervisor._host_settings_notice(channel.worker_name,
                                                                host_settings.notice(_board_notice()))
    assert not handled and reason == "field_record_unreadable" and "unreadable" in summary


# --- switched on while running (review P2) ------------------------------------------------------------------------

def test_switching_transcription_on_starts_preparation_on_a_live_connection(tmp_path, monkeypatch):
    host, channel, supervisor, _reported = _supervisor_with_report(tmp_path, monkeypatch)
    host_config.update_host_config(host.path, transcribe=False)
    connected = []

    class Transcriber:
        def connected(self, worker_name, project_refs, client):
            connected.append(worker_name)

    @dataclasses.dataclass(frozen=True)
    class Config:
        host_label: str

    class Adapter:
        def __init__(self):
            self.config = Config(host_label="Local machine")
            self._published_interval = 30
            self.client = SimpleNamespace(connection_generation=1, connected=True)
            self._attendance_cache = {"items": [{"project_ref": PROJECT}]}

        async def _publish_worker(self, *, reconcile_ceiling_seconds):
            return None

    supervisor._transcriber = Transcriber()
    session = SimpleNamespace(closing=False, adapter=Adapter())
    supervisor._sessions[channel.worker_name] = session
    # The connection was already noted while transcription was off: the transcriber did nothing then.
    supervisor._transcriber_connections[channel.worker_name] = (id(session.adapter.client), 1)

    async def scenario():
        supervisor._host_settings_notice(
            channel.worker_name, host_settings.notice(_board_notice(_request(host_label="Local machine",
                                                                              transcribe=True))))
        await asyncio.gather(*list(supervisor._host_settings_tasks))

    asyncio.run(scenario())
    assert connected == [channel.worker_name]   # told again: it prepares and drains now



# --- the receipt is closed only by the board (review P1) -----------------------------------------------------------

@pytest.mark.parametrize("refusal, closed", [
    (DomainError("work_worker_operation_withheld_by_control_card", "admission", status=403), False),
    (DomainError("delegated_capability_not_granted", "hub", status=403), False),
    (DomainError("work_machine_settings_request_closed", "closed", status=409), True),
    (DomainError("work_machine_settings_request_unknown", "unknown", status=404), True),
])
def test_only_the_boards_closing_answer_ends_a_receipt(tmp_path, monkeypatch, refusal, closed):
    from project_board.client import cli
    from project_board.client import relay as relay_module
    from relay_helpers import make_host, make_supervisor

    monkeypatch.setattr(relay_module, "HOST_SETTINGS_REPORT_RETRY_SECONDS", (0.0,))
    host, _identity, channel = make_host(tmp_path)
    supervisor = make_supervisor(host)

    async def refuse(**_kwargs):
        raise refusal

    monkeypatch.setattr(cli, "_coordinate_direct", refuse)

    async def scenario():
        supervisor._host_settings_notice(channel.worker_name, host_settings.notice(_board_notice()))
        await asyncio.gather(*list(supervisor._host_settings_tasks))

    asyncio.run(scenario())
    ledger = supervisor._host_settings_ledger(host)
    assert ledger.get("req-1")["state"] == ("reported" if closed else "applied")
    assert bool(ledger.resumable()) is not closed


# --- a stop between the write and its record (review P2) ---------------------------------------------------------

def _stopped_mid_write(tmp_path, *, wrote, local_edit=None):
    """The ledger says 'applying' (the write was about to happen); the config is as the stop left it."""

    from relay_helpers import make_host

    host, _identity, channel = make_host(tmp_path)
    request = host_settings.notice(_board_notice())
    ledger = host_settings.HostSettingsLedger(host.field_root / "host-settings.json")
    ledger.admit(request, channel.worker_name)
    ledger.applying(request, host_settings.held(host.path))
    if wrote:
        host_config.update_host_config(host.path, host_label=request.host_label, transcribe=request.transcribe)
    if local_edit:
        host_config.update_host_config(host.path, host_label=local_edit)
    return host, ledger


def _resume(host, monkeypatch):
    from project_board.client import cli
    from relay_helpers import make_supervisor

    reported = []

    async def fake_direct(*, config, channel, action, object_ref, payload, transport_request_id=""):
        reported.append(dict(payload))
        return {"ok": True}

    monkeypatch.setattr(cli, "_coordinate_direct", fake_direct)
    writes = _writes(monkeypatch)
    restarted = make_supervisor(host)

    async def run():
        restarted._resume_host_settings_once(host)
        await asyncio.gather(*list(restarted._host_settings_tasks))

    asyncio.run(run())
    return reported, writes


def test_a_newer_local_edit_after_the_write_is_kept(tmp_path, monkeypatch):
    host, ledger = _stopped_mid_write(tmp_path, wrote=True, local_edit="Renamed on the machine")
    reported, writes = _resume(host, monkeypatch)
    assert writes == []
    assert host_config.HostRelayConfig.load(host.path).host_label == "Renamed on the machine"
    assert reported[0]["state"] == "refused" and reported[0]["code"] == "work_relay_host_settings_changed_locally"
    assert reported[0]["host_label"] == "Renamed on the machine"   # what the machine holds now, for the board


def test_a_write_that_happened_is_recorded_not_repeated(tmp_path, monkeypatch):
    host, ledger = _stopped_mid_write(tmp_path, wrote=True)
    reported, writes = _resume(host, monkeypatch)
    assert writes == [] and reported[0]["state"] == "applied"
    assert ledger.get("req-1")["state"] == "reported"


def test_a_write_that_never_happened_is_written_now(tmp_path, monkeypatch):
    host, ledger = _stopped_mid_write(tmp_path, wrote=False)
    reported, writes = _resume(host, monkeypatch)
    assert len(writes) == 1 and reported[0]["state"] == "applied"
    assert host_config.HostRelayConfig.load(host.path).host_label == "Office Mac"


def test_the_relay_records_applying_before_it_writes(tmp_path, monkeypatch):
    host, channel, supervisor, _reported = _supervisor_with_report(tmp_path, monkeypatch)
    ledger = supervisor._host_settings_ledger(host)
    seen = []
    real = host_config.update_host_config

    def watching(*args, **kwargs):
        row = ledger.get("req-1")
        seen.append((row["state"], row.get("before")))
        return real(*args, **kwargs)

    monkeypatch.setattr(host_config, "update_host_config", watching)

    async def scenario():
        supervisor._host_settings_notice(channel.worker_name, host_settings.notice(_board_notice()))
        await asyncio.gather(*list(supervisor._host_settings_tasks))

    asyncio.run(scenario())
    assert seen == [("applying", {"host_label": "Local machine", "transcribe": True})]


# --- recovery is fenced by revision and host, and the write is conditional (review, third round) -----------------

def test_a_stale_applying_row_never_overwrites_a_newer_snapshot(tmp_path, monkeypatch):
    """Revision 1 recorded 'applying' before its write; revision 2 then completed (with the host's old values); the
    resume of revision 1 is refused as stale, before any reconcile or write."""

    from relay_helpers import make_host

    host, _identity, channel = make_host(tmp_path)
    ledger = host_settings.HostSettingsLedger(host.field_root / "host-settings.json")
    old = host_settings.held(host.path)
    first = host_settings.notice(_board_notice(_request(request_id="r1", revision=1, host_label="Office Mac")))
    second = host_settings.notice(_board_notice(_request(request_id="r2", revision=2, host_label=old["host_label"],
                                                         transcribe=old["transcribe"])))
    ledger.admit(first, channel.worker_name)
    ledger.applying(first, old)
    ledger.admit(second, channel.worker_name)
    ledger.applied(second, host_settings.apply(host.path, second, old))
    ledger.reported("r2")
    reported, writes = _resume(host, monkeypatch)
    assert writes == []
    assert [(r["request_id"], r["state"], r.get("code")) for r in reported] == [
        ("r1", "refused", "work_relay_host_settings_stale")]
    assert host_settings.held(host.path) == old


def test_a_recovery_for_another_host_never_claims_success(tmp_path, monkeypatch):
    from relay_helpers import make_host

    host, _identity, channel = make_host(tmp_path)
    local = host_settings.held(host.path)
    other = host_settings.notice(_board_notice(_request(host_id="host-two", host_label=local["host_label"],
                                                        transcribe=local["transcribe"])))
    ledger = host_settings.HostSettingsLedger(host.field_root / "host-settings.json")
    ledger.admit(other, channel.worker_name)
    ledger.applying(other, local)
    reported, writes = _resume(host, monkeypatch)
    assert writes == []
    assert reported == [{"request_id": "req-1", "host_id": "host-two", "state": "refused",
                         "code": "work_relay_host_settings_other_host"}]


def test_a_local_edit_between_the_check_and_the_write_is_kept(tmp_path, monkeypatch):
    """The write itself checks the host and the replaced values under the config lock."""

    from relay_helpers import make_host

    host, _identity, channel = make_host(tmp_path)
    old = host_settings.held(host.path)
    host_config.update_host_config(host.path, host_label="Renamed just now")   # after the relay read 'old'
    answer = host_settings.apply(host.path, host_settings.notice(_board_notice()), old)
    assert answer["state"] == "refused" and answer["code"] == "work_relay_host_settings_changed_locally"
    assert answer["host_label"] == "Renamed just now"
    assert host_settings.held(host.path)["host_label"] == "Renamed just now"


def test_the_relays_resume_writes_only_under_the_conditional_check(tmp_path, monkeypatch):
    """The reconcile says 'write now', then a local edit lands before the write: the edit is kept."""

    real = host_settings.reconcile

    def racing(config_path, request, before):
        answer = real(config_path, request, before)
        host_config.update_host_config(config_path, host_label="Renamed in between")
        return answer

    host, ledger = _stopped_mid_write(tmp_path, wrote=False)
    monkeypatch.setattr(host_settings, "reconcile", racing)
    reported, _writes = _resume(host, monkeypatch)
    assert reported[0]["code"] == "work_relay_host_settings_changed_locally"
    assert host_settings.held(host.path)["host_label"] == "Renamed in between"


@pytest.mark.parametrize("field", ["request_id", "project_ref", "host_id"])
def test_a_trailing_newline_never_passes_a_field_check(field):
    """Review: a pattern ending in $ with .match accepts a trailing newline; every check matches the whole string."""

    value = _request()[field] + "\n"
    with pytest.raises(DomainError) as caught:
        host_settings.notice(_board_notice(_request(**{field: value})))
    assert caught.value.code == "work_relay_host_settings_invalid"


def test_a_code_with_a_trailing_newline_is_not_kept():
    assert host_settings._safe_code("work_x\n") == "work_relay_host_settings_failed"
    assert host_settings._safe_code("work_x") == "work_x"
