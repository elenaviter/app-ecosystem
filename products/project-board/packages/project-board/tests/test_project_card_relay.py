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

from project_board.client import authorization, cli, host_config, relay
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
# --- Review fixes: the project named outside object_ref (R4), a failing project Card (R2),
# --- a left project's profile (R1), recording only after card_confirm (R3).

def _profiled_session(own, clients, profiles):
    return SimpleNamespace(adapter=SimpleNamespace(client=own), project_clients=clients, project_profiles=profiles)


def test_the_project_named_in_the_payload_or_beside_the_request_picks_its_card():
    own, b_client = object(), object()
    session = _profiled_session(own, {B: b_client}, {B: "p-b"})
    assert _request_client(session, {"action": "mail.route", "object_ref": "work:worker:self",
                                     "payload": {"project_ref": B}}) is b_client
    assert _request_client(session, {"action": "project.report.publish", "object_ref": "work:report:r1",
                                     "payload": {}, "card_project_ref": B}) is b_client
    # A record ref naming no project keeps the agent's own Card.
    assert _request_client(session, {"action": "control.ack", "object_ref": "work:control:c1", "payload": {}}) is own


@pytest.mark.parametrize("request_", [
    {"object_ref": B, "payload": {"project_ref": "work:project:first"}},
    {"object_ref": "work:control:c1", "payload": {"project_ref": B}, "card_project_ref": "work:project:first"},
])
def test_a_request_naming_two_projects_is_refused(request_):
    session = _profiled_session(object(), {B: object()}, {B: "p-b"})
    with pytest.raises(DomainError) as refused:
        _request_client(session, {"action": "project.plan.item", **request_})
    assert refused.value.code == "work_relay_request_project_mismatch"


def test_a_project_whose_card_did_not_open_is_refused_never_sent_with_the_own_card():
    session = _profiled_session(object(), {}, {B: "p-b"})
    with pytest.raises(DomainError) as refused:
        _request_client(session, {"action": "project.plan.item", "object_ref": B, "payload": {}})
    assert refused.value.code == "work_relay_project_card_unavailable"


def test_pb_coordinate_names_the_project_of_a_record():
    args = cli.build_parser().parse_args(
        ["coordinate", "project.report.publish", "--object-ref", "work:report:r1", "--project-ref", B])
    assert args.card_project_ref == B


def test_the_queue_keeps_the_project_beside_the_request(tmp_path):
    from project_board.client.coordinate_queue import CoordinateQueue

    queue = CoordinateQueue(tmp_path)
    common = dict(worker_name="worker-a", worker_identity="identity-a", runtime_kind="codex",
                  runtime_session_id="11111111-1111-4111-8111-111111111111", action="project.report.publish",
                  object_ref="work:report:r1", payload={})
    assert queue.submit(**common, card_project_ref=B)["card_project_ref"] == B
    assert "card_project_ref" not in queue.submit(**common)


@pytest.mark.asyncio
async def test_a_failing_project_card_leaves_the_own_channel_up(tmp_path):
    import contextlib

    from relay_helpers import make_host, make_supervisor

    host, identity, _channel = make_host(tmp_path)
    for project, profile in ((B, "p-b"), ("work:project:gamma", "p-c")):
        host_config.set_worker_project_profile(host.path, identity=identity, project_ref=project, profile=profile)
    host = host_config.HostRelayConfig.load(host.path)
    channel = host.worker(identity)
    closed = []

    @contextlib.asynccontextmanager
    async def connector(_host, channel_, *, replacement_epoch):
        if channel_.profile == "p-b":
            raise RuntimeError("revoked")
        try:
            yield SimpleNamespace(profile=channel_.profile)
        finally:
            closed.append(channel_.profile)

    supervisor = make_supervisor(host)
    supervisor.connector = connector
    stack = contextlib.AsyncExitStack()
    clients = await supervisor._open_project_clients(host, channel, stack, replacement_epoch=1)
    assert list(clients) == ["work:project:gamma"]  # B left out, C open
    await stack.aclose()
    assert closed == ["p-c"]  # the session's stack closes what opened


def test_a_left_project_frees_its_slot_but_a_confirmed_unlinked_one_is_kept(tmp_path):
    from relay_helpers import make_host

    host, identity, _channel = make_host(tmp_path)
    C_ = "work:project:gamma"
    for project, profile in ((B, "p-b"), (C_, "p-c")):
        host_config.set_worker_project_profile(host.path, identity=identity, project_ref=project, profile=profile)
    observe = host_config.observe_worker_project_attendance
    # Confirmed but not yet linked: nothing is attended, nothing removed.
    assert observe(host.path, identity=identity, attending=["work:project:first"]) == []
    # The owner links B: it becomes attended.
    assert observe(host.path, identity=identity, attending=["work:project:first", B]) == []
    worker = host_config.HostRelayConfig.load(host.path).worker(identity)
    assert worker.project_profiles_attended == (B,)
    # The owner unlinks B: one read without B only marks it; the second consecutive one
    # forgets it. C, never attended, stays.
    assert observe(host.path, identity=identity, attending=["work:project:first"]) == []
    worker = host_config.HostRelayConfig.load(host.path).worker(identity)
    assert worker.project_profiles_absent == (B,) and B in worker.project_profiles
    assert observe(host.path, identity=identity, attending=["work:project:first"]) == [B]
    worker = host_config.HostRelayConfig.load(host.path).worker(identity)
    assert worker.project_profiles == {C_: "p-c"} and worker.project_profiles_attended == ()
    assert worker.project_profiles_absent == ()
    # The freed slot takes a third further project.
    host_config.set_worker_project_profile(host.path, identity=identity, project_ref="work:project:delta",
                                           profile="p-d")


def test_the_supervisor_forgets_a_left_project_from_the_attendance(tmp_path):
    from relay_helpers import make_host, make_supervisor

    host, identity, _channel = make_host(tmp_path)
    host_config.set_worker_project_profile(host.path, identity=identity, project_ref=B, profile="p-b")
    host = host_config.HostRelayConfig.load(host.path)
    supervisor = make_supervisor(host)
    channel = host.worker(identity)
    supervisor._observe_project_attendance(channel, [B])
    assert supervisor._observe_project_attendance(channel, []) == []
    assert supervisor._observe_project_attendance(channel, []) == [B]
    assert host_config.HostRelayConfig.load(host.path).worker(identity).project_profiles == {}


@pytest.mark.asyncio
async def test_the_profile_is_recorded_only_after_card_confirm(monkeypatch, tmp_path):
    from unittest.mock import AsyncMock

    from relay_helpers import make_host

    host, identity, channel = make_host(tmp_path)
    monkeypatch.setattr(authorization, "_authorize_worker_profile", AsyncMock(return_value={"state": "authorized"}))
    monkeypatch.setattr(authorization, "_confirm_project_card",
                        AsyncMock(side_effect=DomainError("work_worker_card_already_bound", "bound")))
    with pytest.raises(DomainError):
        await authorization.authorize_worker_profile(host.path, profile_name=channel.profile, device=True,
                                                     project_ref=B)
    assert host_config.HostRelayConfig.load(host.path).worker(identity).project_profiles == {}


@pytest.mark.asyncio
async def test_the_limit_refuses_before_the_owner_is_asked(monkeypatch, tmp_path):
    from unittest.mock import AsyncMock

    from relay_helpers import make_host

    host, identity, channel = make_host(tmp_path)
    for project, profile in (("work:project:gamma", "p-c"), ("work:project:delta", "p-d")):
        host_config.set_worker_project_profile(host.path, identity=identity, project_ref=project, profile=profile)
    consent = AsyncMock()
    monkeypatch.setattr(authorization, "_authorize_worker_profile", consent)
    with pytest.raises(DomainError) as refused:
        await authorization.authorize_worker_profile(host.path, profile_name=channel.profile, device=True,
                                                     project_ref=B)
    assert refused.value.code == "work_relay_project_profile_limit"
    consent.assert_not_awaited()


@pytest.mark.asyncio
async def test_the_adapter_reports_only_authoritative_attendance(monkeypatch):
    seen = []
    adapter = ProblemBoardHostRelayAdapter.__new__(ProblemBoardHostRelayAdapter)
    adapter._project_attendance = lambda attending: seen.append(list(attending)) or []
    adapter._store_thread = lambda: None

    async def inline(function, *args, executor=None):
        return function(*args)

    monkeypatch.setattr(relay, "run_off_loop", inline)
    adapter._attendance_cache = {"initialized": False}
    await adapter._report_project_attendance([{"project_ref": B}])
    assert seen == []
    adapter._attendance_cache = {"initialized": True}
    await adapter._report_project_attendance([{"project_ref": B}])
    assert seen == [[B]]


def test_a_direct_call_for_a_project_carries_that_projects_card(monkeypatch, tmp_path):
    from relay_helpers import make_host

    host, identity, channel = make_host(tmp_path)
    host_config.set_worker_project_profile(host.path, identity=identity, project_ref=B, profile="p-b")
    used = []

    async def direct(*, config, channel, action, object_ref, payload):
        used.append(channel.profile)
        return {"ok": True}

    monkeypatch.setattr(cli, "_coordinate_direct", direct)
    monkeypatch.setattr(cli, "_raise_if_channel_not_usable", lambda *a, **k: None)
    monkeypatch.setattr(cli, "require_coordinate_shape", lambda *a, **k: None)
    base = dict(config=str(host.path), runtime_kind="codex", runtime_session_id=channel.runtime_session_id,
                route="direct", payload_json="{}", payload_file="", contract=False)
    import argparse
    cli._coordinate_command(argparse.Namespace(**base, action="project.plan.item", object_ref=B))
    cli._coordinate_command(argparse.Namespace(**base, action="project.report.publish",
                                               object_ref="work:report:r1", card_project_ref=B))
    cli._coordinate_command(argparse.Namespace(**base, action=relay.CARD_CONFIRM_ACTION, object_ref=B))
    cli._coordinate_command(argparse.Namespace(**base, action="project.plan.item", object_ref="work:project:first"))
    assert used == ["p-b", "p-b", channel.profile, channel.profile]


def test_one_partial_read_forgets_nothing_and_a_read_with_the_project_clears_the_mark(tmp_path):
    from relay_helpers import make_host

    host, identity, _channel = make_host(tmp_path)
    C_ = "work:project:gamma"
    for project, profile in ((B, "p-b"), (C_, "p-c")):
        host_config.set_worker_project_profile(host.path, identity=identity, project_ref=project, profile=profile)
    observe = host_config.observe_worker_project_attendance
    observe(host.path, identity=identity, attending=[B, C_])
    # An empty answer (partial, or a board not warm yet) marks both, forgets neither.
    assert observe(host.path, identity=identity, attending=[]) == []
    worker = host_config.HostRelayConfig.load(host.path).worker(identity)
    assert worker.project_profiles == {B: "p-b", C_: "p-c"} and worker.project_profiles_absent == (B, C_)
    # The next read shows C again and still lacks B: only B is forgotten, C's mark clears.
    assert observe(host.path, identity=identity, attending=[C_]) == [B]
    worker = host_config.HostRelayConfig.load(host.path).worker(identity)
    assert worker.project_profiles == {C_: "p-c"} and worker.project_profiles_absent == ()
    # A read without C, then one with it: C stays.
    observe(host.path, identity=identity, attending=[])
    assert observe(host.path, identity=identity, attending=[C_]) == []
    assert host_config.HostRelayConfig.load(host.path).worker(identity).project_profiles == {C_: "p-c"}
