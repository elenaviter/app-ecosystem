"""W1179: pb connect reports a waiting machine approval through an agent of the same OS user, best effort.

The board shows it under "Found on your machines". Only the public prompt travels, never the device code; a refusal
(the board refuses a shared host) or a failure never stops pb connect, whose terminal link stays the way in.
"""

from __future__ import annotations

import asyncio
import json
from types import SimpleNamespace

from project_board.client import machine
from project_board.contract.errors import DomainError

PROMPT = SimpleNamespace(verification_uri="https://hub.example/oauth/device",
                         verification_uri_complete="https://hub.example/oauth/device?user_code=AB-12",
                         user_code="AB-12", expires_in=600, interval=5, device_code="SECRET-DEVICE-CODE")


def test_the_waiting_approval_goes_through_this_hosts_agent_with_public_fields_only(tmp_path):
    from relay_helpers import make_host

    host, _identity, channel = make_host(tmp_path)
    calls = []

    async def direct(*, config, channel, action, object_ref, payload, transport_request_id=""):
        calls.append({"action": action, "object_ref": object_ref, "payload": payload, "profile": channel.profile,
                      "id": transport_request_id})
        return {"ok": True}

    assert asyncio.run(machine.report_waiting_approval(host.path, PROMPT, direct=direct)) == ""
    [call] = calls
    assert call["action"] == "machine.approval.report" and call["profile"] == channel.profile
    assert set(call["payload"]) == {"host_id", "machine_label", "user_code", "verification_uri",
                                    "verification_uri_complete", "expires_at"}
    assert call["payload"]["host_id"] == "host-one" and call["payload"]["user_code"] == "AB-12"
    assert "SECRET-DEVICE-CODE" not in json.dumps(calls)
    assert call["id"].startswith("machine-approval-") and "AB-12" not in call["id"]   # never the code in a log


def test_a_refusal_or_no_agent_is_an_outcome_code_never_an_error(tmp_path):
    from relay_helpers import make_host

    host, _identity, _channel = make_host(tmp_path)

    async def refuse(**_):
        raise DomainError("work_machine_approval_host_shared", "x", status=403)

    assert asyncio.run(machine.report_waiting_approval(host.path, PROMPT, direct=refuse)) == \
        "work_machine_approval_host_shared"
    bare, _i, _c = make_host(tmp_path / "bare", authorized=False)
    assert asyncio.run(machine.report_waiting_approval(bare.path, PROMPT, direct=refuse)) == \
        "work_machine_approval_no_agent"


def test_pb_connect_prints_the_link_and_reports_it_then_never_waits_on_a_slow_board(tmp_path, monkeypatch, capsys):
    from project_board.client import connect

    seen, reported = [], []

    async def fake_authorize(config, *, device, announce, replace_card, device_presenter):
        device_presenter(PROMPT)
        await asyncio.sleep(0)   # the report has started
        seen.append(device)
        return {"action": "authorized"}

    async def slow_report(config, prompt):
        reported.append(prompt.user_code)
        await asyncio.sleep(3600)

    monkeypatch.setattr(machine, "authorize_machine_profile", fake_authorize)
    monkeypatch.setattr(machine, "report_waiting_approval", slow_report)
    result = asyncio.run(connect.local_machine().authorize_machine(str(tmp_path / "relay.json")))
    assert result == {"action": "authorized"} and seen == [True] and reported == ["AB-12"]
    assert "AB-12" in capsys.readouterr().err   # the terminal's link and code, as before
