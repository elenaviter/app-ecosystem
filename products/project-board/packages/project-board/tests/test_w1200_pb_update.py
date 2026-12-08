"""W1200: a machine updates its own pb when its owner presses Update on the board.

The machine refuses by code what it must not do, records the request, and starts a helper outside the relay that
runs the line a person types (pb source use-release --expect-version <v>); use-release restarts the relay and puts
the previous release back by itself when the new one doesn't start. Every machine read reports the outcome.
"""

from __future__ import annotations

import json
import subprocess
from types import SimpleNamespace

import pytest

from project_board.client import pb_update as pu

REPORT = {"pb_build": "release", "pb_version": "2026.12.07.1728", "pb_latest": "2026.12.08.0344"}
ITEM = {"action": pu.ACTION, "request_id": "pbu_1", "target_version": "2026.12.8.344", "mode": "update"}


@pytest.mark.parametrize("item,report,state,managed,code", [
    (ITEM, REPORT, {}, True, ""),
    (ITEM, {**REPORT, "pb_build": "field"}, {}, True, "pb_update_not_on_release"),
    (ITEM, REPORT, {}, False, "pb_update_needs_service"),
    ({**ITEM, "target_version": "2026.12.8.300"}, REPORT, {}, True, "pb_update_version_mismatch"),
    (ITEM, {**REPORT, "pb_version": "2026.12.08.0344"}, {}, True, "pb_update_already_current"),
    (ITEM, REPORT, {"request_id": "pbu_1"}, True, "pb_update_seen"),
    ({**ITEM, "request_id": "../x"}, REPORT, {}, True, "pb_update_request_invalid"),
    ({**ITEM, "mode": "sideways"}, REPORT, {}, True, "pb_update_request_invalid"),
])
def test_the_machine_refuses_by_code_what_it_must_not_do(item, report, state, managed, code):
    assert pu.check(item, report=report, state=state, managed=managed) == code


def test_a_rollback_goes_only_to_the_version_the_last_update_came_from_within_a_day():
    now = pu._now()
    updated = {"request_id": "pbu_1", "state": "updated", "previous": "2026.12.07.1728", "finished_at": now}
    running = {**REPORT, "pb_version": "2026.12.08.0344"}
    back = {"request_id": "pbu_2", "target_version": "2026.12.7.1728", "mode": "rollback"}
    assert pu.check(back, report=running, state=updated, managed=True) == ""
    assert pu.check({**back, "target_version": "2026.12.6.1000"}, report=running, state=updated, managed=True) \
        == "pb_update_rollback_unknown"
    old = {**updated, "finished_at": "2026-12-01T00:00:00Z"}
    assert pu.check(back, report=running, state=old, managed=True) == "pb_update_rollback_unknown"


def test_a_taken_request_is_recorded_and_its_helper_started_outside_the_relay(tmp_path, monkeypatch):
    monkeypatch.setattr(pu, "service_managed", lambda environ=None: True)
    spawned = []
    code = pu.start(ITEM, config_dir=tmp_path, report=REPORT, spawn=lambda argv, **kw: spawned.append((argv, kw)),
                    scope=lambda argv: ["systemd-run", "--user", "--scope", "--", *argv])
    assert code == ""
    argv, kw = spawned[0]
    assert argv[:4] == ["systemd-run", "--user", "--scope", "--"] and "project_board.client.pb_update" in argv
    assert argv[argv.index("--target") + 1] == "2026.12.08.0344" and kw["start_new_session"] is True
    state = pu.read_state(tmp_path)
    assert state["state"] == "started" and state["previous"] == "2026.12.07.1728"
    assert pu.report_fields(tmp_path) == {"pb_update_request": "pbu_1", "pb_update_state": "started",
                                          "pb_update_code": ""}
    assert pu.start(ITEM, config_dir=tmp_path, report=REPORT, spawn=lambda *a, **k: spawned.append(1)) \
        == "pb_update_seen" and len(spawned) == 1      # one request, one helper


def test_a_refused_request_is_reported_and_starts_nothing(tmp_path, monkeypatch):
    monkeypatch.setattr(pu, "service_managed", lambda environ=None: False)
    assert pu.start(ITEM, config_dir=tmp_path, report=REPORT, spawn=lambda *a, **k: pytest.fail("spawned")) \
        == "pb_update_needs_service"
    assert pu.report_fields(tmp_path)["pb_update_code"] == "pb_update_needs_service"


def _done(returncode, stdout="", stderr=""):
    return SimpleNamespace(returncode=returncode, stdout=stdout, stderr=stderr)


def test_the_helper_runs_the_line_a_person_types_and_records_the_outcome(tmp_path):
    asked = []

    def runner(argv, **kw):
        asked.append(argv)
        return _done(0, json.dumps({"ok": True, "result": {"state": "activated"}}))

    value = pu.run(str(tmp_path), "pbu_1", "2026.12.08.0344", "2026.12.07.1728", "update", pb="/x/pb", runner=runner)
    assert asked == [["/x/pb", "source", "use-release", "--expect-version", "2026.12.08.0344", "--wait-seconds", "180"]]
    assert value["state"] == "updated"
    fields = pu.report_fields(tmp_path)
    assert fields["pb_update_state"] == "updated" and fields["pb_rollback_version"] == "2026.12.07.1728"


def test_a_relay_that_did_not_start_is_rolled_back_by_use_release_and_said(tmp_path):
    refusal = {"ok": False, "error": {"code": "work_client_source_activation_failed", "message": "m",
                                      "details": {"rollback": {"state": "restored"}}}}
    value = pu.run(str(tmp_path), "pbu_1", "2026.12.08.0344", "2026.12.07.1728", "update", pb="/x/pb",
                   runner=lambda argv, **kw: _done(1, "", "log line\n" + json.dumps(refusal)))
    assert value["state"] == "rolled_back" and value["code"] == "work_client_source_activation_failed"
    assert "pb_rollback_version" not in pu.report_fields(tmp_path)

    def slow(argv, **kw):
        raise subprocess.TimeoutExpired(argv, 1)

    assert pu.run(str(tmp_path), "pbu_2", "v", "p", "update", pb="/x/pb", runner=slow)["code"] == "pb_update_timeout"


def test_a_service_manager_is_seen_from_its_own_environment():
    assert pu.service_managed({"INVOCATION_ID": "abc"}) and pu.service_managed({"XPC_SERVICE_NAME": "com.x.relay"})
    assert not pu.service_managed({"XPC_SERVICE_NAME": "0"}) and not pu.service_managed({})


def test_the_relay_hands_the_owners_update_to_the_machine_and_reports_it(tmp_path, monkeypatch):
    from project_board.client import machine as machine_card, machine_agents
    from project_board.client.relay import ProblemBoardRelaySupervisor

    supervisor = ProblemBoardRelaySupervisor.__new__(ProblemBoardRelaySupervisor)
    supervisor.config_path = tmp_path / "hosts" / "dev-main" / "relay.json"
    supervisor.config_path.parent.mkdir(parents=True)
    supervisor._tmux_rescued = True
    supervisor._machine_agents = None
    supervisor._poke_sign_in = lambda: None
    monkeypatch.setattr(machine_agents.AgentRunner, "lapse_sign_ins", lambda self: None)
    monkeypatch.setattr(machine_card, "read_record", lambda path: {"profile": "owner-card"})
    monkeypatch.setattr(supervisor, "_pb_report", lambda: dict(REPORT), raising=False)
    started = []
    monkeypatch.setattr(pu, "start", lambda item, **kw: started.append((item["request_id"], kw["config_dir"])) or "")
    host = SimpleNamespace(field_root=str(tmp_path / "field"))
    supervisor._machine_agent_requests(host, "other-card", {"agent_requests": [dict(ITEM)]})
    assert started == []                                   # another person's Card never updates the machine
    supervisor._machine_agent_requests(host, "owner-card", {"agent_requests": [dict(ITEM)]})
    assert started == [("pbu_1", supervisor.config_path.parent)]
