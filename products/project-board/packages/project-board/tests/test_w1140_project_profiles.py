"""W1140: an agent's further-project Card mapping is never lost silently, and a lost one repairs itself.

On 4 Dec 2026 an agent attending two projects lost its second project's mapping in relay.json; every call for
that project then went out on the base Card, which the board refuses for a project bound to its own Card
(work_worker_card_not_bound), and the channel parked. Reproduced: `pb worker listen` re-enrolled the session and
rebuilt its row without the further-project fields.
"""

from __future__ import annotations

import json
import logging
from types import SimpleNamespace

import pytest

from project_board.client import agent_session, authorization, host_config
from relay_helpers import make_host

BETA = "work:project:beta-project-1a2b3c4d"
GAMMA = "work:project:gamma-project-5e6f7a8b"


def _worker(host, identity):
    return host_config.HostRelayConfig.load(host.path).worker(identity)


def test_listen_on_a_shared_agent_keeps_its_further_projects_cards(tmp_path):
    host, identity, _channel = make_host(tmp_path)
    host_config.set_worker_project_profile(host.path, identity=identity, project_ref=BETA, profile="p-beta")
    host_config.observe_worker_project_attendance(host.path, identity=identity, attending=[BETA])
    host_config.set_worker_workspace_layout(host.path, identity=identity, layout="per_project")
    before = _worker(host, identity)

    # What `pb worker listen` (and an authorize) does for this exact session.
    host_config.enroll_worker_channel(host.path, identity=identity, authorized=True)

    after = _worker(host, identity)
    assert after.project_profiles == {BETA: "p-beta"}
    assert after.profile_for(BETA) == "p-beta" != after.profile
    assert after.project_profiles_attended == before.project_profiles_attended == (BETA,)
    assert after.workspace_layout == "per_project"
    # The first project keeps working on the base Card.
    assert after.profile_for("work:project:first-0000aaaa") == after.profile == before.profile


def test_a_write_by_this_version_keeps_the_row_keys_it_does_not_know(tmp_path):
    """relay.json is shared by every session on the host; another release's field must survive our writes."""

    host, identity, _channel = make_host(tmp_path)
    raw = json.loads(host.path.read_text())
    raw["workers"][0]["future_field"] = {"kept": True}
    host.path.write_text(json.dumps(raw))

    host_config.set_worker_channel_state(host.path, identity=identity, state="pending_authorization")
    host_config.enroll_worker_channel(host.path, identity=identity, authorized=True)
    host_config.set_worker_project_profile(host.path, identity=identity, project_ref=BETA, profile="p-beta")

    row = json.loads(host.path.read_text())["workers"][0]
    assert row["future_field"] == {"kept": True}
    assert row["project_profiles"] == {BETA: "p-beta"}


def test_every_mapping_change_is_one_warning_line(tmp_path, caplog):
    host, identity, channel = make_host(tmp_path)
    caplog.set_level(logging.WARNING, logger="project_board.relay.project_profiles")
    host_config.set_worker_project_profile(host.path, identity=identity, project_ref=BETA, profile="p-beta")
    host_config.set_worker_project_profile(host.path, identity=identity, project_ref=BETA, profile="p-beta-2")
    host_config.remove_worker_project_profile(host.path, identity=identity, project_ref=BETA)
    lines = [record.getMessage() for record in caplog.records]
    assert [line.split()[4] for line in lines] == ["recorded", "replaced", "removed"]
    assert all(f"worker={channel.worker_name}" in line and f"project={BETA}" in line for line in lines)


def _hub(monkeypatch, profiles):
    import connection_hub.caller.services as caller_services

    services = SimpleNamespace(profiles=SimpleNamespace(get=profiles.get))
    monkeypatch.setattr(caller_services, "build_caller_services", lambda **_kwargs: services)


def test_a_lost_mapping_is_re_recorded_while_connection_hub_still_holds_the_card(tmp_path, monkeypatch, caplog):
    host, identity, channel = make_host(tmp_path)
    name = agent_session.project_profile_name(identity, host.profile_scope, BETA)
    _hub(monkeypatch, {name: SimpleNamespace(name=name, access_id="aut-beta", endpoint=host.endpoint)})
    caplog.set_level(logging.WARNING, logger="project_board.relay.project_profiles")

    recovered = authorization.recover_project_profiles(host.path, identity=identity, attending=[BETA])

    assert recovered == [BETA]
    assert _worker(host, identity).profile_for(BETA) == name
    assert any("re-recorded" in r.getMessage() and "reason=hub_profile_present" in r.getMessage()
               for r in caplog.records)
    # Idempotent: a recorded project is not touched again.
    assert authorization.recover_project_profiles(host.path, identity=identity, attending=[BETA]) == []


@pytest.mark.parametrize("held", [
    None,                                                     # the Hub profile is gone: only a re-link restores it
    {"access_id": ""},                                        # a profile without a Card
    {"access_id": "aut-beta", "endpoint": "https://other.example/mcp"},   # another board's Card
])
def test_no_card_on_the_hub_means_no_repair(tmp_path, monkeypatch, held):
    host, identity, _channel = make_host(tmp_path)
    name = agent_session.project_profile_name(identity, host.profile_scope, BETA)
    profiles = {}
    if held is not None:
        profiles[name] = SimpleNamespace(name=name, endpoint=held.get("endpoint", host.endpoint),
                                         access_id=held["access_id"])
    _hub(monkeypatch, profiles)
    assert authorization.recover_project_profiles(host.path, identity=identity, attending=[BETA]) == []
    assert _worker(host, identity).project_profiles == {}


def test_the_mapping_key_never_written_is_repaired_the_same_way(tmp_path, monkeypatch):
    """The affected row had no project_profiles key at all (empty mappings are not serialized)."""

    host, identity, _channel = make_host(tmp_path)
    assert "project_profiles" not in json.loads(host.path.read_text())["workers"][0]
    name = agent_session.project_profile_name(identity, host.profile_scope, GAMMA)
    _hub(monkeypatch, {name: SimpleNamespace(name=name, access_id="aut-g", endpoint=host.endpoint)})
    assert authorization.recover_project_profiles(host.path, identity=identity, attending=[GAMMA]) == [GAMMA]
