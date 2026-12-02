"""W1060: an agent's further projects each have their own Card, under their own profile.

An agent attends at most 3 projects of its owner. Its first project uses its
base profile (the Card it got when it joined the board). For each further
project the owner consents again, on their own device, to a new Card:
``pb worker authorize <profile> --project-ref <B> --device``. That Card lives
under a profile of its own, recorded on the session's channel, so the relay can
present B's bearer for B's calls only.
"""

from __future__ import annotations

from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest

from project_board.client import agent_session, authorization, cli, host_config
from project_board.contract.errors import DomainError
from project_board.contract.worker_identity import WorkerSessionIdentity
from relay_helpers import make_host

PROJECT_B = "work:project:beta"
PROJECT_C = "work:project:gamma"
PROJECT_D = "work:project:delta"


def test_a_project_profile_name_is_its_own_for_each_project_and_never_the_base():
    identity = WorkerSessionIdentity.create("codex", "11111111-1111-4111-8111-111111111111")
    base = agent_session.default_profile_name(identity, "scope")
    b = agent_session.project_profile_name(identity, "scope", PROJECT_B)
    assert b == agent_session.project_profile_name(identity, "scope", PROJECT_B)
    assert len({base, b, agent_session.project_profile_name(identity, "scope", PROJECT_C)}) == 3
    with pytest.raises(DomainError):
        agent_session.project_profile_name(identity, "scope", "  ")


def test_the_channel_records_a_profile_per_further_project(tmp_path):
    host, identity, channel = make_host(tmp_path)
    assert channel.project_profiles == {} and "project_profiles" not in channel.to_mapping()
    updated = host_config.set_worker_project_profile(
        host.path, identity=identity, project_ref=PROJECT_B, profile="problem-board-codex-p-b")
    assert updated.project_profiles == {PROJECT_B: "problem-board-codex-p-b"}
    assert updated.profile_for(PROJECT_B) == "problem-board-codex-p-b"
    assert updated.profile_for("work:project:first") == channel.profile  # the first project keeps the base
    reloaded = host_config.HostRelayConfig.load(host.path).worker(identity)
    assert reloaded.project_profiles == {PROJECT_B: "problem-board-codex-p-b"}
    # Recording the same profile again changes nothing.
    assert host_config.set_worker_project_profile(
        host.path, identity=identity, project_ref=PROJECT_B, profile="problem-board-codex-p-b") == reloaded


def test_an_agent_attends_at_most_three_projects(tmp_path):
    host, identity, _channel = make_host(tmp_path)
    for project, profile in ((PROJECT_B, "p-b"), (PROJECT_C, "p-c")):
        host_config.set_worker_project_profile(host.path, identity=identity, project_ref=project, profile=profile)
    with pytest.raises(DomainError) as refused:
        host_config.set_worker_project_profile(host.path, identity=identity, project_ref=PROJECT_D, profile="p-d")
    assert refused.value.code == "work_relay_project_profile_limit"


@pytest.mark.parametrize("profiles", [
    {PROJECT_B: "problem-board-codex-one"},          # the base profile
    {PROJECT_B: "p-x", PROJECT_C: "p-x"},            # shared between two projects
    {PROJECT_B: "p-b", PROJECT_C: "p-c", PROJECT_D: "p-d"},  # a fourth project
    {" padded": "p-b"},
    ["not", "a", "mapping"],
])
def test_a_malformed_project_profile_set_is_refused(tmp_path, profiles):
    _host, _identity, channel = make_host(tmp_path)
    with pytest.raises(DomainError) as refused:
        host_config.WorkerChannelConfig.from_mapping({**channel.to_mapping(), "project_profiles": profiles})
    assert refused.value.code == "work_relay_config_invalid"


def test_one_profile_is_never_held_by_two_channels(tmp_path):
    host, identity, channel = make_host(tmp_path)
    other = WorkerSessionIdentity.create("codex", "22222222-2222-4222-8222-222222222222")
    second = host_config.enroll_worker_channel(host.path, identity=other, profile="problem-board-codex-two",
                                               authorized=True)
    with pytest.raises(DomainError):
        host_config.set_worker_project_profile(host.path, identity=identity, project_ref=PROJECT_B,
                                               profile=second.profile)


def test_worker_authorize_takes_a_project_ref():
    args = cli.build_parser().parse_args(
        ["worker", "authorize", "problem-board-codex-one", "--project-ref", PROJECT_B, "--device"])
    assert args.project_ref == PROJECT_B and args.device is True


def _services(monkeypatch, *, oauth):
    import connection_hub.caller.services as caller_services

    services = SimpleNamespace(profiles=SimpleNamespace(get=lambda _name: None),
                               oauth_profile_sessions=oauth, profile_service=SimpleNamespace())
    monkeypatch.setattr(caller_services, "build_caller_services", lambda **_kwargs: services)
    monkeypatch.setattr(authorization, "_recover_sibling_profile", AsyncMock(return_value=None))
    monkeypatch.setattr(authorization, "read_runtime_account", AsyncMock(return_value=None))


@pytest.mark.asyncio
async def test_a_further_project_is_a_new_card_the_owner_consents_to_by_device(monkeypatch, tmp_path):
    host, identity, channel = make_host(tmp_path)
    result = SimpleNamespace(
        profile=SimpleNamespace(name="ignored", endpoint="https://runtime.example/mcp", access_id="aut_new",
                                auth_type="oauth"),
        probe=SimpleNamespace(to_dict=lambda: {"reachable": True}))
    oauth = SimpleNamespace(authorize=AsyncMock(return_value=result))
    _services(monkeypatch, oauth=oauth)
    # The board's card_ready/card_confirm exchange is covered in test_project_card_relay.py.
    monkeypatch.setattr(authorization, "_confirm_project_card",
                        AsyncMock(return_value={"state": "confirmed", "access_id": "aut_new", "expires_at": ""}))

    response = await authorization.authorize_worker_profile(
        host.path, profile_name=channel.profile, device=True, project_ref=PROJECT_B)

    expected = agent_session.project_profile_name(identity, host.profile_scope, PROJECT_B)
    kwargs = oauth.authorize.await_args.kwargs
    assert kwargs["name"] == expected and kwargs["device"] is True
    assert PROJECT_B in kwargs["client_name"]  # the owner consents to exactly this project
    assert kwargs["client_metadata"]["kdcube_project_ref"] == PROJECT_B
    assert kwargs["scope"] == authorization.WORKER_AUTHORIZATION_PROFILE_SCOPE
    assert response["project_ref"] == PROJECT_B and response["project_profile"] == expected
    recorded = host_config.HostRelayConfig.load(host.path).worker(identity)
    assert recorded.project_profiles == {PROJECT_B: expected}
    assert recorded.profile == channel.profile  # the agent's own Card is untouched


@pytest.mark.asyncio
async def test_a_failed_consent_records_nothing(monkeypatch, tmp_path):
    host, identity, channel = make_host(tmp_path)
    oauth = SimpleNamespace(authorize=AsyncMock(side_effect=RuntimeError("declined")))
    _services(monkeypatch, oauth=oauth)
    with pytest.raises(Exception):
        await authorization.authorize_worker_profile(
            host.path, profile_name=channel.profile, device=True, project_ref=PROJECT_B)
    assert host_config.HostRelayConfig.load(host.path).worker(identity).project_profiles == {}


@pytest.mark.asyncio
async def test_a_coordinator_never_takes_a_card_for_another_project(tmp_path):
    host, _identity, channel = make_host(tmp_path)
    with pytest.raises(DomainError) as refused:
        await authorization.authorize_worker_profile(
            host.path, profile_name=channel.profile, device=True, coordinator=True, project_ref=PROJECT_B)
    assert refused.value.code == "work_relay_project_profile_coordinator"


@pytest.mark.asyncio
async def test_forgetting_a_left_project_frees_its_slot_for_a_third(tmp_path):
    host, identity, channel = make_host(tmp_path)
    for project, profile in ((PROJECT_B, "p-b"), (PROJECT_C, "p-c")):
        host_config.set_worker_project_profile(host.path, identity=identity, project_ref=project, profile=profile)
    forgotten = await authorization.authorize_worker_profile(
        host.path, profile_name=channel.profile, project_ref=PROJECT_B, forget=True)
    assert forgotten["forgotten_profile"] == "p-b"
    assert host_config.HostRelayConfig.load(host.path).worker(identity).project_profiles == {PROJECT_C: "p-c"}
    # The freed slot takes a third further project.
    updated = host_config.set_worker_project_profile(
        host.path, identity=identity, project_ref=PROJECT_D, profile="p-d")
    assert updated.project_profiles == {PROJECT_C: "p-c", PROJECT_D: "p-d"}
    # Forgetting again changes nothing.
    again = await authorization.authorize_worker_profile(
        host.path, profile_name=channel.profile, project_ref=PROJECT_B, forget=True)
    assert again["forgotten_profile"] == ""


@pytest.mark.asyncio
async def test_forget_needs_the_project(tmp_path):
    host, _identity, channel = make_host(tmp_path)
    with pytest.raises(DomainError) as refused:
        await authorization.authorize_worker_profile(host.path, profile_name=channel.profile, forget=True)
    assert refused.value.code == "work_relay_project_profile_forget_arguments"
    args = cli.build_parser().parse_args(
        ["worker", "authorize", "problem-board-codex-one", "--project-ref", PROJECT_B, "--forget"])
    assert args.forget is True
