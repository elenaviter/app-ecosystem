"""W1082: the board starts, renews and releases a machine's PM Center resident through the card link carrier.

The request names the host, never a worker; the relay that receives it runs the same device flow as
`pb host resident authorize --device`, reports the prompt and the outcome on the receiving worker's own Card, and
releases serving when the board moves PM Center to another machine.
"""

from __future__ import annotations

import asyncio
from types import SimpleNamespace

import pytest

from project_board.client import authorization, card_link, relay, relay_resident
from project_board.contract.errors import DomainError

P = "work:project:quickstart-1a2b3c4d"


def _item(raw):
    return {"kind": "mail", "sender_identity": {"kind": "service", "worker_name": "control-plane"},
            "payload": {"mail": {"kind": "update", "payload": {"card_link": raw}}}}


def test_a_resident_link_names_its_host_and_may_release():
    link = card_link.notice(_item({"link_id": "rl-1", "project_ref": P, "action": "release", "kind": "resident",
                                   "host_id": "host-one"}))
    assert (link.kind, link.host_id, link.action) == ("resident", "host-one", "release")
    agent = card_link.notice(_item({"link_id": "l-1", "project_ref": P, "action": "authorize"}))
    assert (agent.kind, agent.host_id) == ("agent", "")


@pytest.mark.parametrize("raw, field", [
    ({"kind": "resident", "action": "authorize"}, "host"),
    ({"kind": "resident", "action": "explode", "host_id": "h"}, "action"),
    ({"kind": "machine", "action": "authorize"}, "kind"),
    ({"action": "release"}, "action"),                       # an agent link never releases
    ({"action": "stand_in"}, "action"),                      # nor stands in
])
def test_a_malformed_resident_link_is_refused_never_run(raw, field):
    with pytest.raises(DomainError) as refused:
        card_link.notice(_item({"link_id": "rl-1", "project_ref": P, **raw}))
    assert refused.value.code == "work_relay_card_link_invalid"


class _World:
    def __init__(self, tmp_path, monkeypatch, *, result=None):
        self.reports: list[dict] = []
        self.calls: list[dict] = []
        supervisor = relay.ProblemBoardRelaySupervisor.__new__(relay.ProblemBoardRelaySupervisor)
        supervisor._card_links = {}  # noqa: SLF001
        supervisor._card_link_sweeps = set()  # noqa: SLF001
        supervisor.config_path = tmp_path / "relay.json"
        self.host = SimpleNamespace(host_id="host-one", field_root=str(tmp_path / "field"), profile_scope="scope",
                                    connection_hub_state_root=None)

        def report_for(host, channel, project_ref):
            async def report(payload):
                self.reports.append(dict(payload))
                return {}
            return report

        supervisor._card_link_report = report_for  # noqa: SLF001
        answer = result or {"action": "authorized", "access_id": "aut-res"}

        async def fake_authorize(config_path, *, project_ref, device, device_presenter):
            self.calls.append({"project_ref": project_ref, "device": device})
            device_presenter(SimpleNamespace(verification_uri="https://hub.example/device", user_code="ABCD-1234",
                                             verification_uri_complete="https://hub.example/device?c=ABCD-1234",
                                             expires_in=600))
            return answer

        monkeypatch.setattr(authorization, "authorize_resident_profile", fake_authorize)
        self.woken: list[str] = []
        supervisor._residents = SimpleNamespace(wake=lambda project_ref: self.woken.append(project_ref) or False)  # noqa: SLF001
        self.supervisor = supervisor
        self.channel = SimpleNamespace(worker_name="w")

    def notice(self, **raw):
        link = card_link.CardLinkNotice(link_id=raw.get("link_id", "rl-1"), project_ref=P,
                                        action=raw.get("action", "authorize"), kind="resident",
                                        host_id=raw.get("host_id", "host-one"))
        return self.supervisor._resident_link_notice(self.host, self.channel, link)  # noqa: SLF001


async def _drain(world):
    for _ in range(50):
        tasks = [t for t in world.supervisor._card_links.get(relay.RESIDENT_LINKS_KEY, SimpleNamespace(tasks={})).tasks.values()  # noqa: SLF001
                 if not t.done()] + [t for t in world.supervisor._card_link_sweeps if not t.done()]  # noqa: SLF001
        if not tasks:
            return
        await asyncio.wait(tasks, timeout=1)


def test_a_resident_link_may_ask_a_stand_by_machine_to_stand_in():
    link = card_link.notice(_item({"link_id": "rl-9", "project_ref": P, "action": "stand_in", "kind": "resident",
                                   "host_id": "host-one"}))
    assert (link.kind, link.action) == ("resident", "stand_in")


@pytest.mark.asyncio
async def test_stand_in_wakes_the_resident_here_and_reports_nothing(tmp_path, monkeypatch):
    world = _World(tmp_path, monkeypatch)
    world.supervisor._residents = SimpleNamespace(wake=lambda project_ref: world.woken.append(project_ref) or True)  # noqa: SLF001
    handled, _summary, code = world.notice(action="stand_in", link_id="rl-9")
    await _drain(world)
    assert (handled, code) == (True, "") and world.woken == [P]
    assert world.reports == [] and world.calls == []   # no device flow, no report: the registration is the answer


@pytest.mark.asyncio
async def test_stand_in_where_no_resident_runs_is_logged_with_its_code(tmp_path, monkeypatch, caplog):
    world = _World(tmp_path, monkeypatch)   # wake answers False: this relay runs no resident for the project
    with caplog.at_level("INFO"):
        handled, _summary, code = world.notice(action="stand_in", link_id="rl-9")
    assert (handled, code) == (True, "work_relay_resident_not_running") and world.reports == []
    assert "outcome=not_running code=work_relay_resident_not_running link=rl-9" in caplog.text


@pytest.mark.asyncio
async def test_another_machines_stand_in_is_refused(tmp_path, monkeypatch):
    world = _World(tmp_path, monkeypatch)
    handled, _summary, code = world.notice(action="stand_in", host_id="host-two")
    assert (handled, code) == (False, "work_relay_card_link_other_host") and world.woken == []


@pytest.mark.asyncio
async def test_another_machines_resident_link_is_refused(tmp_path, monkeypatch):
    world = _World(tmp_path, monkeypatch)
    handled, _summary, code = world.notice(host_id="host-two")
    assert (handled, code) == (False, "work_relay_card_link_other_host") and world.calls == []


@pytest.mark.asyncio
async def test_authorize_runs_the_device_flow_and_reports_the_prompt_then_the_card(tmp_path, monkeypatch):
    world = _World(tmp_path, monkeypatch)
    handled, _summary, _code = world.notice()
    await _drain(world)
    assert handled and world.calls == [{"project_ref": P, "device": True}]
    states = [r["state"] for r in world.reports]
    assert states == ["prompted", "confirmed"]
    assert world.reports[0]["user_code"] == "ABCD-1234" and "device_code" not in world.reports[0]
    assert world.reports[1]["access_id"] == "aut-res"
    records = world.supervisor._resident_links_for(world.host)._records()  # noqa: SLF001
    assert records["rl-1"]["access_id"] == "aut-res"
    assert world.woken == [P], "the approval wakes this project's resident out of any back-off"


@pytest.mark.asyncio
async def test_a_card_the_machine_already_held_is_never_this_links(tmp_path, monkeypatch):
    world = _World(tmp_path, monkeypatch, result={"action": "already_authorized", "access_id": "aut-old"})
    world.notice()
    await _drain(world)
    records = world.supervisor._resident_links_for(world.host)._records()  # noqa: SLF001
    assert records["rl-1"]["access_id"] == "", "a later cancel cannot disconnect the Card that already served"


def _hub(monkeypatch, profiles, disconnected):
    import connection_hub.caller.services as caller_services

    async def disconnect(name, **_kwargs):
        disconnected.append(name)

    services = SimpleNamespace(profiles=SimpleNamespace(get=profiles.get),
                               profile_service=SimpleNamespace(disconnect=disconnect))
    monkeypatch.setattr(caller_services, "build_caller_services", lambda **_kwargs: services)


@pytest.mark.asyncio
async def test_release_stops_serving_here_and_reports_released(tmp_path, monkeypatch):
    world = _World(tmp_path, monkeypatch)
    profile = relay_resident.resident_profile_name("host-one", "scope", P)
    relay_resident.set_resident(world.supervisor.config_path, project_ref=P, profile=profile)
    disconnected: list[str] = []
    _hub(monkeypatch, {profile: SimpleNamespace(name=profile, access_id="aut-res")}, disconnected)
    handled, _s, _c = world.notice(action="release", link_id="rl-2")
    await _drain(world)
    assert handled and world.reports == [{"link_id": "rl-2", "state": "released"}]
    assert disconnected == [profile]
    assert relay_resident.load_residents(world.supervisor.config_path) == ()


@pytest.mark.asyncio
async def test_release_where_nothing_serves_is_still_released(tmp_path, monkeypatch):
    world = _World(tmp_path, monkeypatch)
    disconnected: list[str] = []
    _hub(monkeypatch, {}, disconnected)
    world.notice(action="release", link_id="rl-3")
    await _drain(world)
    assert world.reports == [{"link_id": "rl-3", "state": "released"}] and disconnected == []


@pytest.mark.asyncio
async def test_the_discard_ends_only_the_links_own_resident_card(tmp_path, monkeypatch):
    world = _World(tmp_path, monkeypatch)
    profile = relay_resident.resident_profile_name("host-one", "scope", P)
    disconnected: list[str] = []
    _hub(monkeypatch, {profile: SimpleNamespace(name=profile, access_id="aut-current")}, disconnected)
    discard = world.supervisor._resident_link_discard(world.host)  # noqa: SLF001
    assert (await discard(P, access_id=""))["disconnected"] is False
    assert (await discard(P, access_id="aut-other"))["disconnected"] is False
    assert disconnected == []
    assert (await discard(P, access_id="aut-current"))["disconnected"] is True
    assert disconnected == [profile]
