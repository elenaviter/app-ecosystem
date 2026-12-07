"""W1177 decision B (the operator, 7 Dec 2026 about 11:20Z: "B"): a machine Card that lacks a newer machine operation
is updated by its person, once, from the board ("Update this machine's access"). Her Mac's Card lacked
machine.agent.report, so a board Resume's result was refused delegated_capability_not_granted (10:55Z)."""

from __future__ import annotations

import asyncio
from types import SimpleNamespace

import pytest

from project_board.client import machine as machine_card
from project_board.client import machine_agents, relay
from project_board.contract.errors import DomainError


# --- the kept outcomes ------------------------------------------------------------------------------------------------

def test_kept_outcomes_are_per_card_unreported_and_survive_a_restart(tmp_path):
    path = tmp_path / "machine-agent-requests.json"
    first = machine_agents.Dispatcher(path)
    first._remember("ar_old", {"request_id": "ar_old", "state": "running"}, profile="card-a")
    first._remember("ar_new", {"request_id": "ar_new", "state": "stopped"}, profile="card-a")
    first._remember("ar_other", {"request_id": "ar_other", "state": "running"}, profile="card-b")
    first._reported("ar_old")
    again = machine_agents.Dispatcher(path)                     # a relay restart reads the file
    assert again.kept("card-a") == ["ar_new"] and again.kept("card-b") == ["ar_other"]


def test_a_resent_outcome_carries_none_of_the_relays_own_marks(tmp_path):
    path = tmp_path / "machine-agent-requests.json"
    dispatcher = machine_agents.Dispatcher(path)
    dispatcher._remember("ar_1", {"request_id": "ar_1", "state": "running"}, profile="card-a")
    sent = []

    async def report(payload):
        sent.append(dict(payload))

    async def go():
        for task in dispatcher.take(SimpleNamespace(), [{"request_id": "ar_1"}], report, profile="card-a"):
            await task

    asyncio.run(go())
    assert sent == [{"request_id": "ar_1", "state": "running"}]
    assert dispatcher.kept("card-a") == []                      # accepted now


# --- the presence read ---------------------------------------------------------------------------------------------

def test_the_presence_read_carries_the_missing_operation_its_kept_outcomes_and_the_waiting_approval():
    presence = machine_card.Presence(clock=lambda: 1000.0)
    presence.kept = lambda profile: ["ar_2", "ar_1"] if profile == "card-a" else []
    assert presence._access_payload("card-a") == {}             # nothing missing: nothing sent
    presence.mark_missing("card-a", "machine.agent.report")
    presence.mark_missing("card-a", "Not An Operation")         # never a free text
    presence.access_update["card-a"] = {"request_id": "ar_u", "state": "waiting", "verification_uri": "https://x",
                                        "user_code": "ABCD-EFGH", "expires_in": 600}
    payload = presence._access_payload("card-a")
    assert payload["access_missing"] == ["machine.agent.report"]
    assert payload["kept_requests"] == ["ar_2", "ar_1"]
    assert payload["access_update"]["state"] == "waiting"
    assert presence._access_payload("card-b") == {}             # each Card its own


def test_a_refused_update_is_said_once():
    presence = machine_card.Presence(clock=lambda: 1000.0)
    presence.access_update["card-a"] = {"request_id": "ar_u", "state": "refused",
                                        "code": machine_card.ACCESS_UPDATE_DECLINED}
    assert presence._access_payload("card-a")["access_update"]["code"] == machine_card.ACCESS_UPDATE_DECLINED
    assert "access_update" not in presence._access_payload("card-a")


# --- the update itself ---------------------------------------------------------------------------------------------

def _supervisor(tmp_path, monkeypatch, *, approve=None, register=None):
    supervisor = relay.ProblemBoardRelaySupervisor.__new__(relay.ProblemBoardRelaySupervisor)
    supervisor.config_path = tmp_path / "relay.json"
    supervisor._machine_presence = machine_card.Presence(clock=lambda: 1000.0)
    supervisor._machine_presence.mark_missing("card-a", "machine.agent.report")
    supervisor._access_updates, supervisor._access_done = {}, {}
    calls = {"finish": [], "discard": [], "reports": [], "approvals": 0}
    monkeypatch.setattr(machine_card, "read_record", lambda path: {"profile": "card-a"})
    monkeypatch.setattr(machine_card, "cards", lambda path: [{"profile": "card-a", "host_id": "mint"}])

    async def default_approve(config_path, *, profile, presenter, wait_seconds=900.0):
        calls["approvals"] += 1
        presenter(SimpleNamespace(verification_uri="https://hub/device", user_code="ABCD-EFGH", expires_in=600))
        assert supervisor._machine_presence.access_update["card-a"]["state"] == "waiting"
        return {"profile": "card-a.u1", "access_id": "aut_new"}

    async def default_register(config_path, *, profile="", slot_host="", **kw):
        return {"machine": {}}

    async def finish(config_path, *, old_profile, new_profile, slot_host=""):
        calls["finish"].append((old_profile, new_profile))

    async def discard(config_path, *, new_profile):
        calls["discard"].append(new_profile)

    async def direct(host, channel, action, object_ref, payload):
        calls["reports"].append((channel.profile, action, dict(payload)))

    monkeypatch.setattr(machine_card, "approve_access_update", approve or default_approve)
    monkeypatch.setattr(machine_card, "register", register or default_register)
    monkeypatch.setattr(machine_card, "finish_access_update", finish)
    monkeypatch.setattr(machine_card, "discard_access_update", discard)
    supervisor._machine_direct_call = direct
    return supervisor, calls


def test_an_approved_update_is_proven_swapped_and_reported_from_the_new_card(tmp_path, monkeypatch):
    supervisor, calls = _supervisor(tmp_path, monkeypatch)
    asyncio.run(supervisor._access_update(SimpleNamespace(), "card-a", "ar_u"))
    assert calls["finish"] == [("card-a", "card-a.u1")]
    assert calls["reports"] == [("card-a.u1", machine_agents.REPORT_ACTION, {"request_id": "ar_u", "state": "updated"})]
    assert "card-a" not in supervisor._machine_presence.access_missing
    assert "card-a" not in supervisor._machine_presence.access_update     # the link and code are gone


@pytest.mark.parametrize("cause, code", [
    (machine_card.ACCESS_UPDATE_DECLINED, machine_card.ACCESS_UPDATE_DECLINED),
    (machine_card.ACCESS_UPDATE_EXPIRED, machine_card.ACCESS_UPDATE_EXPIRED),
    ("something_else", machine_card.ACCESS_UPDATE_FAILED),
])
def test_a_declined_or_expired_approval_leaves_the_machine_as_it_was(tmp_path, monkeypatch, cause, code):
    async def approve(config_path, *, profile, presenter, wait_seconds=900.0):
        raise DomainError(cause, "no")

    supervisor, calls = _supervisor(tmp_path, monkeypatch, approve=approve)
    asyncio.run(supervisor._access_update(SimpleNamespace(), "card-a", "ar_u"))
    assert calls["finish"] == [] and calls["reports"] == []
    assert supervisor._machine_presence.access_update["card-a"] == {"request_id": "ar_u", "state": "refused",
                                                                    "code": code}
    assert supervisor._machine_presence.access_missing["card-a"] == {"machine.agent.report"}   # offered again


def test_a_new_card_that_doesnt_read_is_withdrawn_and_the_old_one_stays(tmp_path, monkeypatch):
    async def register(config_path, *, profile="", slot_host="", **kw):
        raise DomainError("work_machine_not_connected", "no")

    supervisor, calls = _supervisor(tmp_path, monkeypatch, register=register)
    asyncio.run(supervisor._access_update(SimpleNamespace(), "card-a", "ar_u"))
    assert calls["discard"] == ["card-a.u1"] and calls["finish"] == []
    assert supervisor._machine_presence.access_update["card-a"]["code"] == machine_card.ACCESS_UPDATE_FAILED


def test_a_listing_after_the_swap_reports_again_and_never_asks_a_second_approval(tmp_path, monkeypatch):
    supervisor, calls = _supervisor(tmp_path, monkeypatch)

    async def go():
        await supervisor._access_update(SimpleNamespace(), "card-a", "ar_u")
        supervisor._start_access_update(SimpleNamespace(), "card-a", "ar_u")
        await supervisor._access_updates["card-a"]

    asyncio.run(go())
    assert calls["approvals"] == 1
    assert [r[2]["state"] for r in calls["reports"]] == ["updated", "updated"]


def test_a_report_refused_for_a_missing_operation_marks_it_on_that_card(tmp_path, monkeypatch):
    # The live case (10:55Z): the Resume ran, its report was refused delegated_capability_not_granted.
    supervisor = relay.ProblemBoardRelaySupervisor.__new__(relay.ProblemBoardRelaySupervisor)
    supervisor.config_path = tmp_path / "relay.json"
    supervisor._machine_presence = machine_card.Presence(clock=lambda: 1000.0)
    supervisor._machine_agents = None
    supervisor._access_updates, supervisor._access_done = {}, {}
    supervisor._keep_sign_in_stream = lambda host: None
    monkeypatch.setattr(machine_card, "read_record", lambda path: {"profile": "card-a"})
    monkeypatch.setattr(machine_agents.AgentRunner, "lapse_sign_ins", lambda self: 0)
    monkeypatch.setattr(machine_agents.AgentRunner, "handle", lambda self, raw: {"request_id": raw["request_id"],
                                                                                  "state": "running"})

    async def direct(host, channel, action, object_ref, payload):
        raise DomainError("delegated_capability_not_granted", "not granted", status=403)

    supervisor._machine_direct_call = direct
    host = SimpleNamespace(field_root=str(tmp_path))

    async def go():
        request = {"request_id": "ar_r", "action": "resume", "worker_name": "claude-x"}
        supervisor._machine_agent_requests(host, "card-a", {"agent_requests": [request]})
        await asyncio.gather(*list(supervisor._machine_agents._tasks))

    asyncio.run(go())
    assert supervisor._machine_presence.access_missing == {"card-a": {"machine.agent.report"}}
    assert supervisor._machine_agents.kept("card-a") == ["ar_r"]           # kept, listed with the next read


def test_only_an_unnamed_update_card_is_swept_at_start(tmp_path, monkeypatch):
    # claude-e-main's note on #1284: a crash between approval and swap leaves an approved, unused .u<time> profile.
    named = "problem-board-machine-aaaaaaaaaaaa.u20261207120000"
    orphan = "problem-board-machine-aaaaaaaaaaaa.u20261207115900"
    gone = []

    class Profiles:
        def list(self):
            return [SimpleNamespace(name=n) for n in (named, orphan, "problem-board-machine-aaaaaaaaaaaa",
                                                       "problem-board-machine-bbbbbbbbbbbb.user1",
                                                       "agent-profile.u20261207115900")]

        def get(self, name):
            return SimpleNamespace(name=name)

    class ProfileService:
        async def disconnect(self, name):
            gone.append(name)

    monkeypatch.setattr(machine_card, "cards", lambda path: [{"profile": named, "host_id": "mint"}])
    monkeypatch.setattr(machine_card, "_caller_services",
                        lambda config: SimpleNamespace(profiles=Profiles(), profile_service=ProfileService()))
    from project_board.client import host_config
    monkeypatch.setattr(host_config.HostRelayConfig, "load", classmethod(lambda cls, path: SimpleNamespace()))
    assert asyncio.run(machine_card.sweep_access_update_orphans(tmp_path / "relay.json")) == 1
    assert gone == [orphan]


def test_the_new_name_cuts_only_an_earlier_update_suffix():
    assert machine_card._UPDATE_SUFFIX.sub("", "problem-board-machine-aaaa.u20261207120000") == \
        "problem-board-machine-aaaa"
    assert machine_card._UPDATE_SUFFIX.sub("", "mac.user1") == "mac.user1"     # a plain split would cut it
