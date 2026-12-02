"""W1060: each further project's calls go out with that project's own Card.

The relay keeps one connection per further project's Card beside the agent's
own. A queued request naming project B, and the per-project child adapter for
B, use B's connection, so the board can check the Card is bound to the project
the call names. ``card_confirm``, the call that proves the agent's own Card is
held, always uses the agent's own connection. After consent the authorize
command tells the board about the new Card in two calls (card_ready with the
new Card, card_confirm with the agent's own), so the board sees one session
holds both.
"""

from __future__ import annotations

from types import SimpleNamespace

import pytest

from project_board.client import authorization, cli, relay
from project_board.client.relay import ProblemBoardHostRelayAdapter, _request_client
from project_board.contract.errors import DomainError

B = "work:project:beta"


def _session(own, project_clients):
    return SimpleNamespace(adapter=SimpleNamespace(client=own), project_clients=project_clients)


def test_a_request_for_a_further_project_carries_that_projects_card():
    own, b_client = object(), object()
    session = _session(own, {B: b_client})
    assert _request_client(session, {"action": "project.plan.item", "object_ref": B}) is b_client
    assert _request_client(session, {"action": "project.plan.item", "object_ref": "work:project:first"}) is own
    assert _request_client(session, {"action": "worker.mail.send", "object_ref": ""}) is own


def test_card_confirm_always_carries_the_agents_own_card():
    own, b_client = object(), object()
    session = _session(own, {B: b_client})
    assert _request_client(session, {"action": relay.CARD_CONFIRM_ACTION, "object_ref": B}) is own


def test_a_session_without_project_cards_uses_its_own_card():
    own = object()
    assert _request_client(SimpleNamespace(adapter=SimpleNamespace(client=own)), {"object_ref": B}) is own


def _channel_adapter(monkeypatch, project_clients):
    monkeypatch.setattr(relay, "RelayConfig",
                        lambda **values: SimpleNamespace(**{**values, "journal_workspace": lambda: None}))
    config = SimpleNamespace(project_id="attendance", worker_name="worker-a", worker_identity="synthetic-viewer",
                             connection_hub_profile="synthetic-profile", reconcile_ceiling_seconds=30,
                             journal_workspace=lambda: None)
    field = SimpleNamespace(workspaces=lambda name: [], list_assignments=lambda project_id: [])
    own = SimpleNamespace(connected=True, connection_generation=1, partition_ref="own")
    return own, ProblemBoardHostRelayAdapter(config=config, field=field, client=own,
                                             worktree_observer=lambda *a, **k: None,
                                             project_clients=project_clients)


def test_the_child_adapter_for_a_further_project_uses_its_own_card(monkeypatch):
    b_client = SimpleNamespace(connected=True, connection_generation=1, partition_ref="b")
    own, channel = _channel_adapter(monkeypatch, {B: b_client})
    # The supervisor builds children from the bare project id.
    assert channel._attended_project_adapter("beta").client is b_client
    assert channel._attended_project_adapter("first").client is own
    # A child keeps the map, so its own children (if any) choose the same way.
    assert channel._attended_project_adapter("beta").project_clients == {B: b_client}


@pytest.mark.asyncio
async def test_after_consent_the_board_sees_one_session_hold_both_cards(monkeypatch):
    calls = []

    async def direct(*, config, channel, action, object_ref, payload):
        calls.append((channel.profile, action, object_ref, dict(payload)))
        if action == authorization.CARD_READY_ACTION:
            return {"ok": True, "result": {"state": "unconfirmed", "confirm_nonce": "n-1", "access_id": "aut_new"}}
        return {"ok": True, "result": {"state": "confirmed", "expires_at": "2026-12-02T03:00:00Z"}}

    monkeypatch.setattr(cli, "_coordinate_direct", direct)
    channel = SimpleNamespace(profile="base-profile", runtime_kind="codex", runtime_session_id="s-1")
    monkeypatch.setattr(authorization, "replace", lambda value, **changes: SimpleNamespace(**{**vars(value), **changes}))

    result = await authorization._confirm_project_card(SimpleNamespace(), channel, B, "project-profile")

    assert calls == [
        ("project-profile", "project.worker.card_ready", B, {"runtime_kind": "codex", "runtime_session_id": "s-1"}),
        ("base-profile", "project.worker.card_confirm", B, {"confirm_nonce": "n-1"}),
    ]
    assert result == {"state": "confirmed", "access_id": "aut_new", "expires_at": "2026-12-02T03:00:00Z"}
    assert "n-1" not in str(result)  # the single-use nonce is never kept or returned


@pytest.mark.asyncio
@pytest.mark.parametrize("refusing", ["project.worker.card_ready", "project.worker.card_confirm"])
async def test_a_board_refusal_is_named_and_the_consent_is_kept(monkeypatch, refusing):
    async def direct(*, config, channel, action, object_ref, payload):
        if action == refusing:
            return {"ok": False, "status": 409, "error": {"code": "work_worker_owner_not_member"}}
        return {"ok": True, "result": {"confirm_nonce": "n-1", "state": "confirmed"}}

    monkeypatch.setattr(cli, "_coordinate_direct", direct)
    monkeypatch.setattr(authorization, "replace", lambda value, **changes: SimpleNamespace(**{**vars(value), **changes}))
    channel = SimpleNamespace(profile="base-profile", runtime_kind="codex", runtime_session_id="s-1")
    with pytest.raises(DomainError) as refused:
        await authorization._confirm_project_card(SimpleNamespace(), channel, B, "project-profile")
    assert refused.value.code == "work_worker_owner_not_member"
    assert refused.value.details["step"] == refusing


@pytest.mark.asyncio
async def test_a_card_ready_answer_without_a_nonce_is_refused(monkeypatch):
    async def direct(*, config, channel, action, object_ref, payload):
        return {"ok": True, "result": {"state": "unconfirmed"}}

    monkeypatch.setattr(cli, "_coordinate_direct", direct)
    monkeypatch.setattr(authorization, "replace", lambda value, **changes: SimpleNamespace(**{**vars(value), **changes}))
    channel = SimpleNamespace(profile="base-profile", runtime_kind="codex", runtime_session_id="s-1")
    with pytest.raises(DomainError) as refused:
        await authorization._confirm_project_card(SimpleNamespace(), channel, B, "project-profile")
    assert refused.value.code == "work_relay_project_card_nonce_missing"


def test_a_new_project_card_reopens_the_channel_session(tmp_path):
    from dataclasses import replace

    from relay_helpers import StableClient, make_host, make_supervisor
    from test_relay_coordinate_beside_cycle import _bound_session

    host, _identity, channel = make_host(tmp_path)
    supervisor = make_supervisor(host)
    try:
        session = _bound_session(host, channel, supervisor, StableClient())
        assert supervisor._session_matches(host, channel, session, require_card=False)
        # Consent recorded a profile for B: the open session has no connection for it.
        with_b = replace(channel, project_profiles={B: "problem-board-codex-p-b"})
        assert not supervisor._session_matches(host, with_b, session, require_card=False)
    finally:
        supervisor._store_executors.shutdown()


def test_a_worker_call_naming_a_further_project_carries_that_projects_card():
    own, b_client = object(), object()
    session = _session(own, {B: b_client})
    estimate = {"action": "worker.estimate", "object_ref": "work:worker:self",
                "payload": {"busy_until": "2026-12-02T05:00Z", "note": "x", "project_ref": B}}
    assert _request_client(session, estimate) is b_client
    assert _request_client(session, {**estimate, "payload": {"busy_until": ""}}) is own


def test_busy_until_names_the_project_it_is_for():
    args = cli.build_parser().parse_args(
        ["worker", "busy-until", "2026-12-02T05:00Z", "--note", "on it", "--project-ref", B])
    assert cli._busy_until_payload(args) == {"busy_until": "2026-12-02T05:00Z", "note": "on it", "project_ref": B}
    cleared = cli.build_parser().parse_args(["worker", "busy-until", "--clear", "--project-ref", B])
    assert cli._busy_until_payload(cleared) == {"busy_until": "", "project_ref": B}
    plain = cli.build_parser().parse_args(["worker", "busy-until", "--clear"])
    assert cli._busy_until_payload(plain) == {"busy_until": ""}
