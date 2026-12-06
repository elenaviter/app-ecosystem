"""W1083: a card link the owner starts from the board, carried out by the agent's relay.

The board sends its own quiet notice (a ``mail`` control from the service identity, ``mail.kind`` "update",
``mail.payload["card_link"] = {link_id, project_ref, action}``). The relay takes it (no inbox file, no session
needed), starts the device authorization for that project with a presenter that reports only the public prompt,
confirms that prompt reached the board before ``card_ready``, and ends exactly that link's pending Card when the
link ends without one. A cancel, a replacement, a redelivery and a restart each act on their own link only.
"""

from __future__ import annotations

import asyncio
import json
from datetime import datetime, timezone
from types import SimpleNamespace

import pytest

from project_board.client import card_link
from project_board.client import relay as relay_module
from project_board.contract.errors import DomainError

WORKER = "claude-code-a7b7935d-a064-43ec-937e-2b94f1660b68"
PROJECT = "work:project:demo-project-0a1b2c3d"
B = "work:project:beta-project-1a2b3c4d"
GAMMA = "work:project:gamma-project-2b3c4d5e"


def _board_notice(link=None, **mail_overrides):
    """The control exactly as the board serializes it (_enqueue_board_notice, then the control descriptor)."""

    link = link if link is not None else {"link_id": "link-1", "project_ref": B, "action": "authorize"}
    mail = {"kind": "update", "subject": "Card for a further project", "body": "x",
            "payload": {card_link.PAYLOAD_KEY: link}, "source_message_ref": "work:mail:x", "correlation_id": "x",
            "reply_to": "", "work_ref": "", "identity_ref": "", **mail_overrides}
    return {"ref": "work:control:command_1", "object_kind": "control", "project_ref": PROJECT, "work_ref": "",
            "sender": "control-plane",
            "sender_identity": {"kind": "service", "label": "Project Board", "worker_name": "control-plane"},
            "recipient": WORKER, "kind": "mail", "subject": mail["subject"], "payload": {"mail": mail},
            "created_at": "2026-12-02T13:30:00Z"}


def _prompt(**overrides):
    values = dict(verification_uri="https://hub.example/oauth/device",
                  verification_uri_complete="https://hub.example/oauth/device?user_code=AB-12",
                  user_code="AB-12", expires_in=600, interval=5, device_code="SECRET-DEVICE-CODE")
    values.update(overrides)
    return SimpleNamespace(**values)


# --- the notice ----------------------------------------------------------------------------------------------

def test_the_boards_own_notice_is_recognised():
    assert card_link.notice(_board_notice()) == card_link.CardLinkNotice(link_id="link-1", project_ref=B,
                                                                         action="authorize")


def test_other_controls_are_not_card_links():
    assert card_link.notice({"kind": "mail", "payload": {"mail": {"payload": {"other": 1}}}}) is None
    assert card_link.notice({"kind": "request", "sender": "control-plane", "payload": {"subject": "hi"}}) is None


@pytest.mark.parametrize("forge", [
    # a peer worker's mail carrying the key
    lambda c: {**c, "sender": "claude-code-other",
               "sender_identity": {"kind": "worker", "label": "other", "worker_name": "claude-code-other"}},
    # a sender with no worker name that is not the service: the descriptor still says "control-plane"
    lambda c: {**c, "sender_identity": {"kind": "system", "label": "control-plane", "worker_name": ""}},
    # the service kind with a worker's name
    lambda c: {**c, "sender_identity": {"kind": "service", "label": "x", "worker_name": "claude-code-other"}},
    # the board's display name without the service kind (a sender the descriptor defaulted)
    lambda c: {**c, "sender_identity": {"kind": "system", "label": "control-plane", "worker_name": "control-plane"}},
    # the key at the control's top level instead of the board's mail payload
    lambda c: {**c, "payload": {card_link.PAYLOAD_KEY: {"link_id": "link-1", "project_ref": B, "action": "authorize"}}},
    # not the board's notice kind
    lambda c: {**c, "kind": "request"},
    lambda c: {**c, "payload": {"mail": {**c["payload"]["mail"], "kind": "request"}}},
])
def test_a_card_link_not_sent_by_the_board_is_refused(forge):
    with pytest.raises(DomainError) as refused:
        card_link.notice(forge(_board_notice()))
    assert refused.value.code == "work_relay_card_link_not_from_board"


@pytest.mark.parametrize("link", [
    None,  # present but null
    {"link_id": "", "project_ref": B, "action": "authorize"},
    {"link_id": "link-1", "project_ref": "beta", "action": "authorize"},
    {"link_id": "link-1", "project_ref": B, "action": "link-now"},
    "not-a-mapping",
])
def test_a_malformed_card_link_is_refused(link):
    control = _board_notice()
    control["payload"]["mail"]["payload"][card_link.PAYLOAD_KEY] = link
    with pytest.raises(DomainError) as refused:
        card_link.notice(control)
    assert refused.value.code == "work_relay_card_link_invalid"


# --- the prompt ----------------------------------------------------------------------------------------------

def test_only_the_public_prompt_fields_are_reported():
    now = datetime(2026, 12, 2, 13, 30, tzinfo=timezone.utc)
    report = card_link.prompt_report("link-1", _prompt(), now=now)
    assert report == {"link_id": "link-1", "state": "prompted", "verification_uri": "https://hub.example/oauth/device",
                      "verification_uri_complete": "https://hub.example/oauth/device?user_code=AB-12",
                      "user_code": "AB-12", "expires_at": "2026-12-02T13:40:00Z"}
    assert "SECRET-DEVICE-CODE" not in json.dumps(report)


@pytest.mark.parametrize("bad", [dict(verification_uri="http://hub.example/device"),
                                 dict(verification_uri_complete="http://x"), dict(user_code=""),
                                 dict(user_code="X" * 40), dict(user_code="AB 12"), dict(user_code="<b>")])
def test_an_unsafe_prompt_is_never_reported(bad):
    with pytest.raises(DomainError):
        card_link.prompt_report("link-1", _prompt(**bad))


# --- running a link ------------------------------------------------------------------------------------------

class Harness:
    def __init__(self, tmp_path):
        self.links = card_link.CardLinks(tmp_path / "card-links" / f"{WORKER}.json")
        self.reports: list[dict] = []
        self.discarded: list[str] = []
        self.discard_since: list[str] = []
        self.report_error = None      # an exception the reports raise
        self.report_errors: list = []  # exceptions the next reports raise, one each, before report_error
        self.ready_seen: list[list[str]] = []
        self.discard_calls: list[tuple[str, str]] = []

    async def report(self, payload):
        self.reports.append(dict(payload))
        if self.report_errors:
            raise self.report_errors.pop(0)
        if self.report_error is not None:
            raise self.report_error

    async def discard(self, project_ref, access_id="", since=""):
        self.discarded.append(project_ref)
        self.discard_calls.append((project_ref, access_id))
        self.discard_since.append(since)

    def authorize(self, outcome=None, *, wait=None):
        """A fake device authorization: shows the prompt, waits (a gate) if given, calls before_card_ready, then
        ends as ``outcome`` (None for success, or an exception)."""

        async def run(*, project_ref, device_presenter, card_link_id="", before_card_ready=None):
            assert project_ref.startswith("work:project:") and card_link_id
            device_presenter(_prompt())
            if wait is not None:
                await wait.wait()
            if before_card_ready is not None:
                await before_card_ready()
                self.ready_seen.append([r["state"] for r in self.reports])
            if outcome is not None:
                raise outcome
            return {"state": "authorized", "project_card": {"state": "confirmed", "access_id": "aut-1"}}

        return run

    def start(self, link, authorize):
        return self.links.start(link, authorize=authorize, report=self.report, discard=self.discard)


def _link(link_id="link-1", project=B, action="authorize"):
    return card_link.CardLinkNotice(link_id=link_id, project_ref=project, action=action)


def _settle(*tasks):
    return asyncio.gather(*tasks, return_exceptions=True)


def test_the_prompt_reaches_the_board_before_card_ready_and_a_confirmed_link_keeps_its_card(tmp_path):
    h = Harness(tmp_path)

    async def scenario():
        assert h.start(_link(), h.authorize()) == "started"
        await _settle(h.links.tasks["link-1"])

    asyncio.run(scenario())
    assert h.ready_seen == [["prompted"]]           # card_ready ran only after the prompt report landed
    assert [r["state"] for r in h.reports] == ["prompted"]
    assert h.discarded == []                        # confirmed: its Card stays for the owner's link
    assert h.links._records()["link-1"]["outcome"] == "confirmed"


def test_an_unknown_prompt_outcome_is_retried_once_then_stops_the_link_before_card_ready(tmp_path):
    h = Harness(tmp_path)
    h.report_error = RuntimeError("socket closed")

    async def scenario():
        h.start(_link(), h.authorize())
        await _settle(h.links.tasks["link-1"])

    asyncio.run(scenario())
    assert h.ready_seen == []                       # card_ready never ran
    assert [r["state"] for r in h.reports][:2] == ["prompted", "prompted"]  # one resend
    assert h.discarded == [B]
    assert h.links._records()["link-1"]["outcome"] == "refused"
    assert "socket closed" not in json.dumps(h.reports)


@pytest.mark.parametrize("error, state, code", [
    (DomainError("oauth_device_expired", "expired"), "expired", None),
    (DomainError("work_worker_card_already_bound", "bound"), "refused", "work_worker_card_already_bound"),
    (DomainError("Bad Code!", "x"), "refused", "work_relay_card_link_failed"),
    (RuntimeError("socket closed"), "refused", "work_relay_card_link_failed"),
])
def test_a_link_that_ends_badly_reports_how_and_ends_its_pending_card(tmp_path, error, state, code):
    h = Harness(tmp_path)

    async def scenario():
        h.start(_link(), h.authorize(error))
        await _settle(h.links.tasks["link-1"])

    asyncio.run(scenario())
    assert [r["state"] for r in h.reports] == ["prompted", state]
    assert h.reports[-1].get("code") == code
    assert h.discarded == [B]
    assert "socket closed" not in json.dumps(h.reports)


@pytest.mark.parametrize("where", ["report", "card_ready"])
def test_when_the_board_closes_the_link_the_relay_stops_and_ends_only_its_card(tmp_path, where):
    h = Harness(tmp_path)
    closed = DomainError("work_card_link_closed", "closed", status=409)
    if where == "report":
        h.report_error = closed

    async def scenario():
        gate = asyncio.Event()   # the device poll; the closed answer must stop it
        authorize = h.authorize(closed if where == "card_ready" else None, wait=gate if where == "report" else None)
        h.start(_link(), authorize)
        await asyncio.wait_for(_settle(h.links.tasks["link-1"]), timeout=5)

    asyncio.run(scenario())
    assert [r["state"] for r in h.reports] == ["prompted"]  # nothing after the board closed it
    assert h.discarded == [B]
    assert h.links._records()["link-1"]["outcome"] == "closed"


def test_a_cancel_ends_its_own_link_and_a_late_cancel_after_replacement_changes_nothing(tmp_path):
    h = Harness(tmp_path)

    async def scenario():
        gate = asyncio.Event()
        h.start(_link("link-1"), h.authorize(wait=gate))
        await asyncio.sleep(0)
        assert h.start(_link("link-1"), h.authorize(wait=gate)) == "running"   # a repeated control runs once
        first = h.links.tasks["link-1"]
        h.start(_link("link-2"), h.authorize(wait=gate))                       # replaces link-1
        await _settle(first)
        assert h.links._records()["link-1"]["outcome"] == "cancelled"
        assert h.discarded == [B]                                              # link-1's pending Card, once
        # The board's cancel for link-1 arrives late, after link-2 started: link-2 and its Card are untouched.
        assert h.start(_link("link-1", action="cancel"), h.authorize()) == "ignored"
        assert not h.links.tasks["link-2"].done() and h.discarded == [B]
        second = h.links.tasks["link-2"]
        await asyncio.sleep(0.01)   # link-2 is in its device wait now (a cancel before that takes no Card)
        assert h.start(_link("link-2", action="cancel"), h.authorize()) == "cancelled"
        await _settle(second)

    asyncio.run(scenario())
    assert h.links._records()["link-2"]["outcome"] == "cancelled"
    assert h.discarded == [B, B]


def test_a_replacement_starts_only_after_the_replaced_links_cleanup(tmp_path):
    h = Harness(tmp_path)
    order = []

    async def slow_discard(project_ref, access_id="", since=""):
        order.append("discard-start")
        await asyncio.sleep(0.05)
        order.append("discard-end")

    def authorize(label, gate):
        async def run(*, project_ref, device_presenter, card_link_id="", before_card_ready=None):
            order.append(f"authorize-{label}")
            device_presenter(_prompt())
            await gate.wait()
        return run

    async def scenario():
        gate = asyncio.Event()
        h.links.start(_link("link-1"), authorize=authorize("1", gate), report=h.report, discard=slow_discard)
        await asyncio.sleep(0)
        h.links.start(_link("link-2"), authorize=authorize("2", gate), report=h.report, discard=slow_discard)
        await asyncio.sleep(0.2)
        h.links.tasks["link-2"].cancel()
        await _settle(*h.links.tasks.values())

    asyncio.run(scenario())
    assert order[:4] == ["authorize-1", "discard-start", "discard-end", "authorize-2"]


def test_another_projects_link_is_untouched_by_a_replacement(tmp_path):
    h = Harness(tmp_path)

    async def scenario():
        gate = asyncio.Event()
        h.start(_link("link-1"), h.authorize(wait=gate))
        h.start(_link("link-3", GAMMA), h.authorize(wait=gate))
        await asyncio.sleep(0)
        h.start(_link("link-2"), h.authorize(wait=gate))
        await asyncio.sleep(0.05)
        assert not h.links.tasks["link-3"].done()
        gate.set()
        await _settle(*h.links.tasks.values())

    asyncio.run(scenario())
    assert h.discarded == [B]   # only link-1's


def test_a_redelivered_control_after_the_link_ended_does_not_run_it_again(tmp_path):
    h = Harness(tmp_path)

    async def scenario():
        h.start(_link(), h.authorize(DomainError("oauth_device_expired", "x")))
        await _settle(h.links.tasks["link-1"])
        assert h.start(_link(), h.authorize()) == "done"   # the acknowledgement was lost; the board resends it

    asyncio.run(scenario())
    assert [r["state"] for r in h.reports] == ["prompted", "expired"]


def test_after_a_restart_running_links_are_reported_expired_and_their_cards_ended_once(tmp_path):
    path = tmp_path / "card-links" / f"{WORKER}.json"
    path.parent.mkdir(parents=True)
    path.write_text(json.dumps({"schema": "problem-board.card-links.v1", "links": {"link-1": B, "link-2": GAMMA}}))
    h = Harness(tmp_path)

    async def scenario():
        assert await h.links.sweep_after_restart(h.report, h.discard) == ["link-1", "link-2"]
        assert await h.links.sweep_after_restart(h.report, h.discard) == []
        assert h.start(_link("link-1"), h.authorize()) == "done"   # a redelivery after the restart

    asyncio.run(scenario())
    assert h.reports == [{"link_id": "link-1", "state": "expired"}, {"link_id": "link-2", "state": "expired"}]
    assert h.discarded == [B, GAMMA]


def test_ended_links_are_kept_bounded(tmp_path, monkeypatch):
    monkeypatch.setattr(card_link, "ENDED_KEEP", 3)
    links = card_link.CardLinks(tmp_path / "links.json")
    for number in range(6):
        links._set(f"link-{number}", project_ref=B, state="running")
        links._end(f"link-{number}", "expired")
    assert len(links._records()) == 3


# --- the relay takes it --------------------------------------------------------------------------------------

class Client:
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
    adapter = relay_module.ProblemBoardHostRelayAdapter.__new__(relay_module.ProblemBoardHostRelayAdapter)
    adapter.config = SimpleNamespace(
        project_id="demo-project-0a1b2c3d", relay_id="relay-dev-main", worker_name=WORKER,
        reconcile_ceiling_seconds=30, allow_session_resume_view=False, allowed_control_kinds=("request", "mail"),
        max_control_bytes=65536, allowed_peer_workers=("control-plane", "claude-code-other"))
    adapter.client = client
    adapter._transcription_notice = None
    adapter._card_link_notice = handler
    adapter._extra_capabilities = None
    return adapter


def _settles(client):
    return [c for c in client.calls if c["action"] in {"control.acknowledge", "control.refuse"}]


def test_the_relay_runs_the_boards_card_link_and_writes_no_inbox_file():
    seen = []
    client = Client([_board_notice()])
    adapter = _adapter(client, lambda worker, link: seen.append((worker, link)) or (True, "card link authorize: started", ""))
    asyncio.run(adapter._pull_controls())  # no field store: an inbox write would raise
    # The control arrives in a project the agent's own Card serves; the link acts on the payload's B.
    assert seen == [(WORKER, card_link.CardLinkNotice(link_id="link-1", project_ref=B, action="authorize"))]
    [settle] = _settles(client)
    assert settle["action"] == "control.acknowledge"


def test_a_forged_card_link_is_refused_and_never_run():
    seen = []
    forged = {**_board_notice(), "sender": "claude-code-other",
              "sender_identity": {"kind": "worker", "label": "other", "worker_name": "claude-code-other"}}
    client = Client([forged])
    adapter = _adapter(client, lambda worker, link: seen.append(link) or (True, "x", ""))
    asyncio.run(adapter._pull_controls())
    assert seen == []
    [settle] = _settles(client)
    assert settle["action"] == "control.refuse"
    assert settle["payload"]["result"] == {"card_link": {"refused": "work_relay_card_link_not_from_board"}}


def test_a_relay_without_the_handler_refuses_rather_than_delivering():
    client = Client([_board_notice()])
    adapter = _adapter(client, None)
    asyncio.run(adapter._pull_controls())
    [settle] = _settles(client)
    assert settle["action"] == "control.refuse"
    assert settle["payload"]["result"] == {"card_link": {"refused": "work_relay_card_link_unavailable"}}


# --- the supervisor wires it to this machine's channel ----------------------------------------------------

def test_the_supervisor_authorizes_reports_with_its_own_card_and_discards_on_failure(tmp_path, monkeypatch):
    from project_board.client import authorization, cli
    from relay_helpers import make_host, make_supervisor

    host, _identity, channel = make_host(tmp_path)
    supervisor = make_supervisor(host)
    authorized, reported, discarded = [], [], []

    async def fake_authorize(config_path, *, profile_name, device, project_ref, device_presenter, card_link_id,
                             before_card_ready, own_card_call=None, new_card_call=None):
        authorized.append({"profile": profile_name, "device": device, "project_ref": project_ref,
                           "card_link_id": card_link_id})
        device_presenter(_prompt())
        await before_card_ready()
        raise DomainError("work_worker_owner_not_member", "x")

    async def fake_direct(*, config, channel, action, object_ref, payload, transport_request_id=""):
        reported.append({"action": action, "object_ref": object_ref, "payload": payload, "profile": channel.profile,
                         "transport_request_id": transport_request_id})
        return {"ok": True}

    async def fake_discard(config_path, *, profile_name, project_ref, access_id="", since=""):
        discarded.append((profile_name, project_ref))
        return {}

    monkeypatch.setattr(authorization, "authorize_worker_profile", fake_authorize)
    monkeypatch.setattr(authorization, "discard_project_card", fake_discard)
    monkeypatch.setattr(cli, "_coordinate_direct", fake_direct)

    async def scenario():
        handled, summary, reason = supervisor._card_link_notice(channel.worker_name, card_link.notice(_board_notice()))
        assert handled and reason == "" and summary == "card link authorize: started"
        await _settle(supervisor._card_links[channel.worker_name].tasks["link-1"])

    asyncio.run(scenario())
    assert authorized == [{"profile": channel.profile, "device": True, "project_ref": B, "card_link_id": "link-1"}]
    assert [r["payload"]["state"] for r in reported] == ["prompted", "refused"]
    assert all(r["action"] == card_link.REPORT_ACTION and r["object_ref"] == B for r in reported)
    assert all(r["profile"] == channel.profile for r in reported)   # the agent's own Card: B's does not exist yet
    assert discarded == [(channel.profile, B)]
    assert "device_code" not in json.dumps(reported)
    # One transport identity per link and state, so a resend replays the board's stored answer.
    assert [r["transport_request_id"] for r in reported] == ["card-link-link-1-prompted", "card-link-link-1-refused"]


def test_the_supervisor_refuses_a_link_for_a_worker_not_on_this_host(tmp_path):
    from relay_helpers import make_host, make_supervisor

    host, _identity, _channel = make_host(tmp_path)
    handled, _summary, reason = make_supervisor(host)._card_link_notice(
        "claude-code-not-here", card_link.notice(_board_notice()))
    assert not handled and reason == "work_relay_worker_not_enrolled"


def test_the_restart_sweep_runs_once_per_channel(tmp_path, monkeypatch):
    from project_board.client import authorization, cli
    from relay_helpers import make_host, make_supervisor

    host, _identity, channel = make_host(tmp_path)
    links = card_link.CardLinks(host.field_root / "card-links" / f"{channel.worker_name}.json")
    links._set("link-9", project_ref=B, state="running")
    reported, discarded = [], []

    async def fake_direct(*, config, channel, action, object_ref, payload, transport_request_id=""):
        reported.append((object_ref, dict(payload)))
        return {"ok": True}

    async def fake_discard(config_path, *, profile_name, project_ref, access_id="", since=""):
        discarded.append(project_ref)

    monkeypatch.setattr(cli, "_coordinate_direct", fake_direct)
    monkeypatch.setattr(authorization, "discard_project_card", fake_discard)
    supervisor = make_supervisor(host)

    async def scenario():
        supervisor._sweep_card_links_once(host, channel)
        supervisor._sweep_card_links_once(host, channel)  # a reopen does not sweep again
        await asyncio.gather(*supervisor._card_link_sweeps)

    asyncio.run(scenario())
    assert reported == [(B, {"link_id": "link-9", "state": "expired"})]
    assert discarded == [B]


# --- authorization -----------------------------------------------------------------------------------------

def _oauth(monkeypatch):
    from unittest.mock import AsyncMock

    from project_board.client import authorization
    from test_project_profile_authorization import _services

    result = SimpleNamespace(
        profile=SimpleNamespace(name="ignored", endpoint="https://runtime.example/mcp", access_id="aut_new",
                                auth_type="oauth"),
        probe=SimpleNamespace(to_dict=lambda: {"reachable": True}))
    oauth = SimpleNamespace(authorize=AsyncMock(return_value=result))
    _services(monkeypatch, oauth=oauth)
    monkeypatch.setattr(authorization, "_confirm_project_card",
                        AsyncMock(return_value={"state": "confirmed", "access_id": "aut_new", "expires_at": ""}))
    return oauth


@pytest.mark.asyncio
async def test_authorize_hands_over_the_presenter_and_runs_the_hook_before_card_ready(monkeypatch, tmp_path):
    from project_board.client import authorization
    from relay_helpers import make_host

    host, _identity, channel = make_host(tmp_path)
    oauth = _oauth(monkeypatch)
    calls = []

    async def hook():
        calls.append("before_card_ready")
        assert authorization._confirm_project_card.await_count == 0   # card_ready has not run yet

    present = lambda prompt: None  # noqa: E731
    await authorization.authorize_worker_profile(host.path, profile_name=channel.profile, device=True,
                                                 project_ref=B, device_presenter=present, card_link_id="link-1",
                                                 before_card_ready=hook)
    assert oauth.authorize.await_args.kwargs["device_presenter"] is present
    assert calls == ["before_card_ready"]
    assert authorization._confirm_project_card.await_args.kwargs["card_link_id"] == "link-1"
    # Without a presenter, the terminal's printing presenter stays the default.
    oauth.authorize.reset_mock()
    await authorization.authorize_worker_profile(host.path, profile_name=channel.profile, device=True,
                                                 project_ref=GAMMA)
    assert oauth.authorize.await_args.kwargs["device_presenter"] is authorization._device_authorization_presenter


@pytest.mark.asyncio
async def test_a_board_link_always_takes_a_fresh_consent_for_an_unrecorded_project(monkeypatch, tmp_path):
    from unittest.mock import AsyncMock

    from project_board.client import authorization
    from relay_helpers import make_host

    host, _identity, channel = make_host(tmp_path)
    inner = AsyncMock(return_value={"state": "authorized"})
    monkeypatch.setattr(authorization, "_authorize_worker_profile", inner)
    monkeypatch.setattr(authorization, "_confirm_project_card", AsyncMock(return_value={"state": "confirmed"}))
    await authorization.authorize_worker_profile(host.path, profile_name=channel.profile, device=True,
                                                 project_ref=B, card_link_id="link-1")
    assert inner.await_args.kwargs["replace_card"] is True   # a left-over consent is never reused
    # Even when the channel already records the project (a confirmed link the board then cancelled).
    from project_board.client import host_config
    host_config.set_worker_project_profile(host.path, identity=_identity, project_ref=GAMMA, profile="p-gamma")
    await authorization.authorize_worker_profile(host.path, profile_name=channel.profile, device=True,
                                                 project_ref=GAMMA, card_link_id="link-2")
    assert inner.await_args.kwargs["replace_card"] is True
    await authorization.authorize_worker_profile(host.path, profile_name=channel.profile, device=True,
                                                 project_ref=GAMMA)
    assert inner.await_args.kwargs["replace_card"] is False  # the typed authorize keeps its consent for a retry


@pytest.mark.asyncio
async def test_a_board_link_never_replaces_the_card_of_a_project_the_agent_attends(monkeypatch, tmp_path):
    # W1140 (4 Dec): a link for an attended project replaced the Card the board binds there, and the link's discard
    # then left the project with no Card at all; the agent's heartbeat for it went out on its own Card and was refused.
    from unittest.mock import AsyncMock

    from project_board.client import authorization, host_config
    from project_board.contract.errors import DomainError
    from relay_helpers import make_host

    host, identity, channel = make_host(tmp_path)
    inner = AsyncMock(return_value={"state": "authorized"})
    monkeypatch.setattr(authorization, "_authorize_worker_profile", inner)
    monkeypatch.setattr(authorization, "_confirm_project_card", AsyncMock(return_value={"state": "confirmed"}))
    host_config.set_worker_project_profile(host.path, identity=identity, project_ref=GAMMA, profile="p-gamma")
    host_config.observe_worker_project_attendance(host.path, identity=identity, attending=[GAMMA])
    with pytest.raises(DomainError) as refused:
        await authorization.authorize_worker_profile(host.path, profile_name=channel.profile, device=True,
                                                     project_ref=GAMMA, card_link_id="link-3")
    assert refused.value.code == "work_relay_card_link_project_held" and refused.value.status == 409
    assert refused.value.details["project_ref"] == GAMMA
    inner.assert_not_awaited()                                   # no consent was asked, no Card replaced
    worker = host_config.HostRelayConfig.load(host.path).worker(identity)
    assert worker.project_profiles == {GAMMA: "p-gamma"}         # the bound Card's record is kept
    # The agent's own typed authorize for that project keeps working (it never replaces without --replace-card).
    await authorization.authorize_worker_profile(host.path, profile_name=channel.profile, device=True,
                                                 project_ref=GAMMA)
    assert inner.await_args.kwargs["replace_card"] is False


@pytest.mark.asyncio
async def test_card_ready_names_the_card_link_it_answers(monkeypatch, tmp_path):
    from project_board.client import authorization, cli
    from relay_helpers import make_host

    host, _identity, channel = make_host(tmp_path)
    calls = []

    async def direct(*, config, channel, action, object_ref, payload):
        calls.append((action, dict(payload)))
        if action == authorization.CARD_READY_ACTION:
            return {"ok": True, "object": {"confirm_nonce": "n-1", "access_id": "aut_new"}}
        return {"ok": True, "object": {"state": "confirmed"}}

    monkeypatch.setattr(cli, "_coordinate_direct", direct)
    await authorization._confirm_project_card(host, channel, B, "p-b", card_link_id="link-1")
    await authorization._confirm_project_card(host, channel, B, "p-b")
    ready = [payload for action, payload in calls if action == authorization.CARD_READY_ACTION]
    assert ready[0]["link_id"] == "link-1" and "link_id" not in ready[1]  # the manual flow is unchanged


def _hub(monkeypatch, profiles):
    from unittest.mock import AsyncMock

    import connection_hub.caller.services as caller_services

    disconnect = AsyncMock()
    services = SimpleNamespace(profiles=SimpleNamespace(get=profiles.get),
                               profile_service=SimpleNamespace(disconnect=disconnect))
    monkeypatch.setattr(caller_services, "build_caller_services", lambda **_kwargs: services)
    return disconnect


@pytest.mark.asyncio
@pytest.mark.parametrize("held, given, ends", [("aut-1", "aut-1", True), ("aut-2", "aut-1", False)])
async def test_discard_of_a_confirmed_link_is_fenced_on_its_own_card(monkeypatch, tmp_path, held, given, ends):
    from project_board.client import agent_session, authorization, host_config
    from relay_helpers import make_host

    host, identity, channel = make_host(tmp_path)
    b_profile = agent_session.project_profile_name(identity, host.profile_scope, B)
    host_config.set_worker_project_profile(host.path, identity=identity, project_ref=B, profile=b_profile)
    disconnect = _hub(monkeypatch, {b_profile: SimpleNamespace(name=b_profile, access_id=held)})
    done = await authorization.discard_project_card(host.path, profile_name=channel.profile, project_ref=B,
                                                    access_id=given)
    assert done["disconnected"] is ends and done["forgotten"] is ends
    worker = host_config.HostRelayConfig.load(host.path).worker(identity)
    assert (B in worker.project_profiles) is not ends   # a replacement's newer Card is kept
    assert disconnect.await_count == (1 if ends else 0)


@pytest.mark.asyncio
async def test_discard_of_an_unconfirmed_link_never_touches_a_recorded_profile(monkeypatch, tmp_path):
    from project_board.client import agent_session, authorization, host_config
    from relay_helpers import make_host

    host, identity, channel = make_host(tmp_path)
    b_profile = agent_session.project_profile_name(identity, host.profile_scope, B)
    host_config.set_worker_project_profile(host.path, identity=identity, project_ref=B, profile=b_profile)
    disconnect = _hub(monkeypatch, {b_profile: SimpleNamespace(name=b_profile, access_id="aut-1")})
    done = await authorization.discard_project_card(host.path, profile_name=channel.profile, project_ref=B)
    assert done == {"project_ref": B, "profile": b_profile, "forgotten": False, "disconnected": False}
    disconnect.assert_not_awaited()


@pytest.mark.asyncio
async def test_discard_ends_only_the_projects_pending_card(monkeypatch, tmp_path):
    from unittest.mock import AsyncMock

    from project_board.client import agent_session, authorization, host_config
    from relay_helpers import make_host
    import connection_hub.caller.services as caller_services

    host, identity, channel = make_host(tmp_path)
    host_config.set_worker_project_profile(host.path, identity=identity, project_ref=GAMMA, profile="p-gamma")
    b_profile = agent_session.project_profile_name(identity, host.profile_scope, B)
    profiles = {b_profile: SimpleNamespace(name=b_profile, created_at="2026-12-04T17:00:05Z"),
                channel.profile: SimpleNamespace(name=channel.profile, created_at="2026-12-01T00:00:00Z")}
    disconnect = AsyncMock()
    services = SimpleNamespace(profiles=SimpleNamespace(get=profiles.get),
                               profile_service=SimpleNamespace(disconnect=disconnect))
    monkeypatch.setattr(caller_services, "build_caller_services", lambda **_kwargs: services)
    # W1140: a Card created before the link began is one the agent already held; a link record from before the
    # fence (no start time) proves nothing. Both keep the Card.
    for since in ("2026-12-04T17:00:06Z", ""):
        kept = await authorization.discard_project_card(host.path, profile_name=channel.profile, project_ref=B,
                                                        since=since)
        assert kept["disconnected"] is False
    disconnect.assert_not_awaited()
    done = await authorization.discard_project_card(host.path, profile_name=channel.profile, project_ref=B,
                                                    since="2026-12-04T17:00:00Z")
    assert done == {"project_ref": B, "profile": b_profile, "forgotten": False, "disconnected": True}
    disconnect.assert_awaited_once_with(b_profile)
    # The agent's own profile and another project's record are untouched.
    worker = host_config.HostRelayConfig.load(host.path).worker(identity)
    assert worker.profile == channel.profile and worker.project_profiles == {GAMMA: "p-gamma"}



@pytest.mark.parametrize("lost", [1, 2])
def test_a_lost_report_outcome_from_the_real_client_is_resent_under_its_identity(tmp_path, lost):
    """ProblemBoardMcpClient surfaces a lost Data Bus outcome as DomainError status 504 (review P1)."""

    h = Harness(tmp_path)
    h.report_errors = [DomainError("databus_outcome_unknown", "lost", status=504) for _ in range(lost)]

    async def scenario():
        h.start(_link(), h.authorize())
        await _settle(h.links.tasks["link-1"])

    asyncio.run(scenario())
    if lost == 1:   # the resend replays the stored answer: card_ready runs on a confirmed prompt
        assert h.ready_seen == [["prompted", "prompted"]]
        assert h.links._records()["link-1"]["outcome"] == "confirmed"
    else:           # still unknown: the link stops before card_ready
        assert h.ready_seen == []
        assert h.links._records()["link-1"]["outcome"] == "refused"
        assert h.discarded == [B]


def test_a_cleanup_without_an_access_id_is_fenced_on_when_the_link_began(tmp_path):
    """W1140: the link records its start, and a cleanup that has no access id passes it on as the fence."""

    h = Harness(tmp_path)
    h.report_errors = [DomainError("databus_outcome_unknown", "lost", status=504) for _ in range(2)]

    async def scenario():
        h.start(_link(), h.authorize())
        await _settle(h.links.tasks["link-1"])

    asyncio.run(scenario())
    began = h.links._records()["link-1"]["started_at"]
    assert began.endswith("Z") and h.discarded == [B]
    assert h.discard_since == [began]


def test_a_cancel_after_confirmation_ends_exactly_that_card(tmp_path):
    h = Harness(tmp_path)

    async def scenario():
        h.start(_link(), h.authorize())
        await _settle(h.links.tasks["link-1"])
        assert h.discard_calls == []   # confirmed: kept for the owner's link
        assert h.start(_link(action="cancel"), h.authorize()) == "cancelled"
        await asyncio.sleep(0.01)

    asyncio.run(scenario())
    assert h.discard_calls == [(B, "aut-1")]
    assert h.links._records()["link-1"]["outcome"] == "cancelled_after_confirm"


@pytest.mark.asyncio
async def test_a_direct_call_with_a_transport_identity_keeps_it_across_attempts(monkeypatch, tmp_path):
    import contextlib

    import connection_hub.caller.profile_connection as profile_connection
    import connection_hub.caller.services as caller_services
    from project_board.client import cli, mcp_client
    from relay_helpers import make_host

    host, _identity, channel = make_host(tmp_path)
    calls = []

    class FakeClient:
        def __init__(self, remote):
            pass

        async def action(self, **kwargs):
            calls.append(("action", kwargs))
            return {"ok": True}

        async def action_with_transport_identity(self, **kwargs):
            calls.append(("identity", kwargs))
            return {"ok": True}

    @contextlib.asynccontextmanager
    async def connect(**_kwargs):
        yield object(), None

    services = SimpleNamespace(profiles=SimpleNamespace(require=lambda name: SimpleNamespace(endpoint="https://x/mcp")),
                               credentials=None, oauth_profile_sessions=None)
    monkeypatch.setattr(caller_services, "build_caller_services", lambda **_kwargs: services)
    monkeypatch.setattr(profile_connection, "connect_profile_tools", connect)
    monkeypatch.setattr(mcp_client, "ProblemBoardMcpClient", FakeClient)
    monkeypatch.setattr(mcp_client, "governed_endpoint_identity", lambda endpoint: None)
    await cli._coordinate_direct(config=host, channel=channel, action=card_link.REPORT_ACTION, object_ref=B,
                                 payload={"link_id": "link-1"}, transport_request_id="card-link-link-1-prompted")
    await cli._coordinate_direct(config=host, channel=channel, action="project.plan.item", object_ref=B, payload={})
    assert calls[0] == ("identity", {"object_ref": B, "action": card_link.REPORT_ACTION, "payload": {"link_id": "link-1"},
                                     "transport_request_id": "card-link-link-1-prompted"})
    assert calls[1][0] == "action"   # a call without one is unchanged


class FlakyDiscard:
    """A discard (the Hub's disconnect) that fails its first ``failures`` calls, recording each attempt."""

    def __init__(self, failures):
        self.failures = failures
        self.calls: list[tuple[str, str]] = []

    async def __call__(self, project_ref, access_id="", since=""):
        self.calls.append((project_ref, access_id))
        if self.failures:
            self.failures -= 1
            raise RuntimeError("hub unavailable")


def _confirm_then(h, discard):
    """Confirm link-1 with Card aut-1, then cancel it with ``discard`` as the cleanup."""

    async def scenario():
        h.start(_link(), h.authorize())
        await _settle(h.links.tasks["link-1"])
        state = h.links.start(_link(action="cancel"), authorize=h.authorize(), report=h.report, discard=discard)
        task = h.links.tasks.get("link-1")
        if task is not None:
            await asyncio.gather(task, return_exceptions=True)
        return state

    return asyncio.run(scenario())


def test_a_failed_confirmed_cleanup_is_retried_then_settles(tmp_path, monkeypatch):
    monkeypatch.setattr(card_link, "CLEANUP_RETRY_SECONDS", (0.0, 0.0, 0.0))
    h = Harness(tmp_path)
    discard = FlakyDiscard(2)
    assert _confirm_then(h, discard) == "cancelled"
    assert discard.calls == [(B, "aut-1")] * 3
    record = h.links._records()["link-1"]
    assert record["state"] == "ended" and record["outcome"] == "cancelled_after_confirm"


def test_a_cleanup_still_failing_stays_pending_and_resumes_after_restart(tmp_path, monkeypatch):
    monkeypatch.setattr(card_link, "CLEANUP_RETRY_SECONDS", (0.0, 0.0))
    h = Harness(tmp_path)
    discard = FlakyDiscard(5)
    _confirm_then(h, discard)
    record = h.links._records()["link-1"]
    assert record["state"] == "cleanup" and record["access_id"] == "aut-1"
    # A redelivered cancel neither forgets it nor starts the link again.
    restarted = card_link.CardLinks(tmp_path / "card-links" / f"{WORKER}.json")
    later = FlakyDiscard(0)

    async def after_restart():
        return await restarted.sweep_after_restart(h.report, later)

    assert asyncio.run(after_restart()) == []
    assert later.calls == [(B, "aut-1")]   # the exact Card, fenced in discard itself
    assert restarted._records()["link-1"]["state"] == "ended"


def test_a_stop_inside_cleanup_leaves_it_for_the_restart_sweep(tmp_path):
    links = card_link.CardLinks(tmp_path / "links.json")
    links._begin_cleanup("link-1", B, access_id="aut-1", outcome="cancelled_after_confirm")   # then the stop
    discard = FlakyDiscard(0)
    restarted = card_link.CardLinks(tmp_path / "links.json")
    asyncio.run(restarted.sweep_after_restart(lambda payload: asyncio.sleep(0), discard))
    assert discard.calls == [(B, "aut-1")]


def test_a_replacement_waits_for_a_pending_cleanup_and_never_cancels_it(tmp_path, monkeypatch):
    monkeypatch.setattr(card_link, "CLEANUP_RETRY_SECONDS", (0.0,))
    h = Harness(tmp_path)
    order: list[str] = []
    gate = asyncio.Event()

    async def slow_discard(project_ref, access_id="", since=""):
        order.append(f"discard:{access_id}")
        await gate.wait()

    def authorize_second():
        inner = h.authorize()

        async def run(**kwargs):
            order.append("authorize:link-2")
            return await inner(**kwargs)

        return run

    async def scenario():
        h.start(_link(), h.authorize())
        await _settle(h.links.tasks["link-1"])
        h.links.start(_link(action="cancel"), authorize=h.authorize(), report=h.report, discard=slow_discard)
        await asyncio.sleep(0.01)
        cleanup = h.links.tasks["link-1"]
        assert h.links.start(_link("link-2"), authorize=authorize_second(), report=h.report,
                             discard=h.discard) == "started"
        await asyncio.sleep(0.01)
        assert not cleanup.cancelled() and order == ["discard:aut-1"]   # the replacement waits
        gate.set()
        await _settle(h.links.tasks["link-2"])
        return cleanup

    cleanup = asyncio.run(scenario())
    assert not cleanup.cancelled()
    assert order == ["discard:aut-1", "authorize:link-2"]
    records = h.links._records()
    assert records["link-1"]["state"] == "ended" and records["link-2"]["outcome"] == "confirmed"


def test_a_redelivered_cancel_resumes_a_pending_cleanup(tmp_path, monkeypatch):
    monkeypatch.setattr(card_link, "CLEANUP_RETRY_SECONDS", (0.0,))
    h = Harness(tmp_path)
    _confirm_then(h, FlakyDiscard(5))
    assert h.links._records()["link-1"]["state"] == "cleanup"
    again = FlakyDiscard(0)

    async def redeliver():
        state = h.links.start(_link(action="cancel"), authorize=h.authorize(), report=h.report, discard=again)
        await asyncio.gather(h.links.tasks["link-1"], return_exceptions=True)
        return state

    assert asyncio.run(redeliver()) == "cancelled"
    assert again.calls == [(B, "aut-1")]
    assert h.links._records()["link-1"]["state"] == "ended"


def test_a_replacement_first_resumes_a_pending_cleanup_nothing_runs(tmp_path, monkeypatch):
    monkeypatch.setattr(card_link, "CLEANUP_RETRY_SECONDS", (0.0,))
    h = Harness(tmp_path)
    _confirm_then(h, FlakyDiscard(5))   # retries exhausted: pending, with no task
    assert h.links._records()["link-1"]["state"] == "cleanup" and h.links.tasks.get("link-1") is None
    order: list[str] = []

    async def discard(project_ref, access_id="", since=""):
        order.append(f"discard:{access_id}")

    inner = h.authorize()

    async def authorize(**kwargs):
        order.append("authorize:link-2")
        return await inner(**kwargs)

    async def scenario():
        h.links.start(_link("link-2"), authorize=authorize, report=h.report, discard=discard)
        await _settle(h.links.tasks["link-2"])

    asyncio.run(scenario())
    assert order == ["discard:aut-1", "authorize:link-2"]
    assert h.links._records()["link-1"]["state"] == "ended"


def test_an_unconfirmed_links_failed_cleanup_is_durable(tmp_path, monkeypatch):
    monkeypatch.setattr(card_link, "CLEANUP_RETRY_SECONDS", (0.0,))
    h = Harness(tmp_path)

    async def scenario():
        h.links.start(_link(), authorize=h.authorize(DomainError("work_card_limit", "no", status=409)),
                      report=h.report, discard=FlakyDiscard(5))
        await _settle(h.links.tasks["link-1"])

    asyncio.run(scenario())
    record = h.links._records()["link-1"]
    assert record["state"] == "cleanup" and record["access_id"] == "" and record["outcome"] == "refused"
    later = FlakyDiscard(0)
    restarted = card_link.CardLinks(tmp_path / "card-links" / f"{WORKER}.json")
    asyncio.run(restarted.sweep_after_restart(h.report, later))
    assert later.calls == [(B, "")]   # unconfirmed: discard's own fence keeps any recorded profile


def test_the_supervisors_first_open_resumes_a_cleanup_only_record(tmp_path, monkeypatch):
    """Review P1: with no running link, only a durable confirmed cleanup, the first open still resumes it, once,
    with the exact access id; a cancel redelivered during that sweep starts no second discard."""

    from project_board.client import authorization, cli
    from relay_helpers import make_host, make_supervisor

    host, _identity, channel = make_host(tmp_path)
    links = card_link.CardLinks(host.field_root / "card-links" / f"{channel.worker_name}.json")
    links._begin_cleanup("link-7", B, access_id="aut-7", outcome="cancelled_after_confirm")
    discarded, reported = [], []
    gate = asyncio.Event()

    async def fake_direct(*, config, channel, action, object_ref, payload, transport_request_id=""):
        reported.append(dict(payload))
        return {"ok": True}

    async def fake_discard(config_path, *, profile_name, project_ref, access_id="", since=""):
        discarded.append((project_ref, access_id))
        await gate.wait()
        return {}

    monkeypatch.setattr(cli, "_coordinate_direct", fake_direct)
    monkeypatch.setattr(authorization, "discard_project_card", fake_discard)
    supervisor = make_supervisor(host)

    async def scenario():
        supervisor._sweep_card_links_once(host, channel)
        await asyncio.sleep(0.01)
        assert len(supervisor._card_link_sweeps) == 1
        # A redelivered cancel while the resumed cleanup runs: no second discard.
        handled, _summary, _reason = supervisor._card_link_notice(
            channel.worker_name, card_link.notice(_board_notice({"link_id": "link-7", "project_ref": B, "action": "cancel"})))
        assert handled
        await asyncio.sleep(0.01)
        gate.set()
        await asyncio.gather(*supervisor._card_link_sweeps)

    asyncio.run(scenario())
    assert discarded == [(B, "aut-7")]
    assert reported == []   # nothing was running, so nothing is reported expired
    assert supervisor._card_links_for(host, channel.worker_name)._records()["link-7"]["state"] == "ended"


def test_cancelling_a_waiting_replacement_never_cancels_the_predecessors_cleanup(tmp_path, monkeypatch):
    """Review P1: A in cleanup (its discard held), B waiting for it; a cancel of B leaves A's cleanup to finish,
    and B never authorizes and ends cancelled, touching no Card."""

    monkeypatch.setattr(card_link, "CLEANUP_RETRY_SECONDS", (0.0,))
    h = Harness(tmp_path)
    gate = asyncio.Event()
    discards: list[str] = []
    authorized: list[str] = []

    async def held_discard(project_ref, access_id="", since=""):
        discards.append(access_id)
        await gate.wait()

    async def authorize_b(**kwargs):
        authorized.append(kwargs["card_link_id"])

    async def scenario():
        h.start(_link(), h.authorize())
        await _settle(h.links.tasks["link-1"])
        h.links.start(_link(action="cancel"), authorize=h.authorize(), report=h.report, discard=held_discard)
        await asyncio.sleep(0.01)
        cleanup = h.links.tasks["link-1"]
        h.links.start(_link("link-2"), authorize=authorize_b, report=h.report, discard=held_discard)
        await asyncio.sleep(0.01)
        assert h.links.start(_link("link-2", action="cancel"), authorize=authorize_b, report=h.report,
                             discard=held_discard) == "cancelled"
        await asyncio.sleep(0.01)
        assert not cleanup.done()          # A's cleanup is still running, not cancelled
        gate.set()
        await asyncio.gather(cleanup, h.links.tasks.get("link-2") or asyncio.sleep(0), return_exceptions=True)
        return cleanup

    cleanup = asyncio.run(scenario())
    assert not cleanup.cancelled()
    assert discards == ["aut-1"]           # only A's exact Card; B took none
    assert authorized == []
    records = h.links._records()
    assert records["link-1"]["state"] == "ended" and records["link-1"]["outcome"] == "cancelled_after_confirm"
    assert records["link-2"]["state"] == "ended" and records["link-2"]["outcome"] == "cancelled"


@pytest.mark.parametrize("hold", ["report", "discard"])
def test_a_restart_expiry_is_the_links_tracked_task(tmp_path, monkeypatch, hold):
    """Review P1: a running-only record after a restart; its expiry report (or its discard) held open while the
    board's cancel is replayed and a replacement for the project arrives. One discard for the old link, and the
    replacement authorizes only after it."""

    from project_board.client import authorization, cli
    from relay_helpers import make_host, make_supervisor

    monkeypatch.setattr(card_link, "CLEANUP_RETRY_SECONDS", (0.0,))
    host, _identity, channel = make_host(tmp_path)
    links = card_link.CardLinks(host.field_root / "card-links" / f"{channel.worker_name}.json")
    links._set("link-5", project_ref=B, state="running")
    order: list[str] = []
    gate = asyncio.Event()

    async def fake_direct(*, config, channel, action, object_ref, payload, transport_request_id=""):
        order.append(f"report:{payload.get('link_id')}:{payload.get('state')}")
        if hold == "report" and payload.get("link_id") == "link-5":
            await gate.wait()
        return {"ok": True}

    async def fake_discard(config_path, *, profile_name, project_ref, access_id="", since=""):
        order.append("discard")
        if hold == "discard":
            await gate.wait()
        return {}

    monkeypatch.setattr(cli, "_coordinate_direct", fake_direct)
    monkeypatch.setattr(authorization, "discard_project_card", fake_discard)
    supervisor = make_supervisor(host)
    tracked = supervisor._card_links_for(host, channel.worker_name)
    authorized: list[str] = []

    async def fake_authorize(**kwargs):
        order.append(f"authorize:{kwargs['card_link_id']}")
        authorized.append(kwargs["card_link_id"])
        return {"project_card": {"state": "confirmed", "access_id": "aut-6"}}

    async def scenario():
        supervisor._sweep_card_links_once(host, channel)
        await asyncio.sleep(0.02)
        assert "link-5" in tracked.tasks and not tracked.tasks["link-5"].done()
        notice = lambda link_id, action: card_link.notice(  # noqa: E731
            _board_notice({"link_id": link_id, "project_ref": B, "action": action}))
        tracked.start(notice("link-5", "cancel"), authorize=fake_authorize,
                      report=supervisor._card_link_report(host, channel, B),
                      discard=supervisor._card_link_discard(channel))
        tracked.start(notice("link-6", "authorize"), authorize=fake_authorize,
                      report=supervisor._card_link_report(host, channel, B),
                      discard=supervisor._card_link_discard(channel))
        await asyncio.sleep(0.02)
        if hold == "discard":
            assert authorized == []   # the replacement waits for the old link's cleanup still in progress
        gate.set()
        await asyncio.gather(*supervisor._card_link_sweeps, *list(tracked.tasks.values()), return_exceptions=True)

    asyncio.run(scenario())
    assert order.count("discard") == 1
    assert order.index("discard") < order.index("authorize:link-6")
    records = tracked._records()
    assert records["link-5"]["state"] == "ended"
    assert records["link-6"]["outcome"] == "confirmed"


def test_a_restart_expiry_rechecks_the_record_after_its_report(tmp_path):
    """The sweep re-reads the link after the expiry report: a record ended meanwhile (another writer of the
    state file) is neither moved to cleanup nor discarded again."""

    links = card_link.CardLinks(tmp_path / "links.json")
    links._set("link-5", project_ref=B, state="running")
    discard = FlakyDiscard(0)

    async def report(payload):
        links._end("link-5", "cancelled")   # ended by another path while the report was out

    asyncio.run(links.sweep_after_restart(report, discard))
    assert discard.calls == []
    assert links._records()["link-5"]["state"] == "ended" and links._records()["link-5"]["outcome"] == "cancelled"


def test_a_restart_expiry_cancelled_before_its_first_step_still_cleans_up_and_the_replacement_waits(tmp_path):
    """Review P1, deterministic (no sleep): the sweep registers link-5's expiry task; a cancel and a replacement are
    dispatched before that task's first step. link-5 still gets exactly one durable cleanup, and link-6 authorizes
    only after it."""

    path = tmp_path / "links.json"
    links = card_link.CardLinks(path)
    links._set("link-5", project_ref=B, state="running")
    order: list[str] = []

    async def report(payload):
        order.append(f"report:{payload['link_id']}:{payload['state']}")

    async def discard(project_ref, access_id="", since=""):
        await asyncio.sleep(0.01)   # the Hub takes a moment
        order.append(f"discard:{project_ref}")

    async def authorize(**kwargs):
        order.append(f"authorize:{kwargs['card_link_id']}")
        return {"project_card": {"state": "confirmed", "access_id": "aut-6"}}

    async def scenario():
        sweep = asyncio.get_running_loop().create_task(links.sweep_after_restart(report, discard))
        await asyncio.sleep(0)   # the sweep registers link-5's task; that task has not taken its first step
        assert "link-5" in links.tasks and links._records()["link-5"]["state"] == "running"
        assert order == []
        assert links.start(_link("link-5", action="cancel"), authorize=authorize, report=report,
                           discard=discard) == "cancelled"
        assert links.start(_link("link-6"), authorize=authorize, report=report, discard=discard) == "started"
        await sweep
        assert f"discard:{B}" in order   # the sweep returns only after the handed-over cleanup
        await asyncio.gather(*list(links.tasks.values()), return_exceptions=True)

    asyncio.run(scenario())
    assert order.count(f"discard:{B}") == 1
    assert order.index(f"discard:{B}") < order.index("authorize:link-6")
    records = links._records()
    assert records["link-5"]["state"] == "ended" and records["link-5"]["outcome"] == "cancelled"
    assert records["link-6"]["outcome"] == "confirmed"


def test_a_link_cancelled_before_its_first_step_does_not_stay_running(tmp_path):
    h = Harness(tmp_path)

    async def scenario():
        h.start(_link(), h.authorize())
        assert h.start(_link(action="cancel"), h.authorize()) == "cancelled"   # no yield in between
        await asyncio.sleep(0.01)
        await asyncio.gather(*list(h.links.tasks.values()), return_exceptions=True)

    asyncio.run(scenario())
    record = h.links._records()["link-1"]
    assert record["state"] == "ended" and record["outcome"] == "cancelled"
    assert h.discarded == [B] and h.reports == []


@pytest.mark.parametrize("arrival", ["replacement", "redelivery"])
def test_a_control_in_the_done_before_callback_window_waits_for_the_handover(tmp_path, arrival):
    """Review P1, deterministic: link-1 is cancelled before its first step; one tick later its task is done and its
    done callback is queued but has not run. A replacement (link-2) or a redelivered authorize for link-1 arriving
    exactly then: link-1 gets one cleanup, nothing authorizes twice, and link-2 authorizes only after that cleanup."""

    links = card_link.CardLinks(tmp_path / "links.json")
    order: list[str] = []

    async def report(payload):
        order.append(f"report:{payload['link_id']}:{payload['state']}")

    async def discard(project_ref, access_id="", since=""):
        await asyncio.sleep(0.01)
        order.append("discard")

    async def authorize(**kwargs):
        order.append(f"authorize:{kwargs['card_link_id']}")
        return {"project_card": {"state": "confirmed", "access_id": "aut-2"}}

    async def scenario():
        links.start(_link("link-1"), authorize=authorize, report=report, discard=discard)
        assert links.start(_link("link-1", action="cancel"), authorize=authorize, report=report,
                           discard=discard) == "cancelled"
        first = links.tasks["link-1"]
        await asyncio.sleep(0)   # link-1's task is now done; its done callback is queued, not run
        assert first.done() and first.cancelled() and links.tasks.get("link-1") is first
        assert links._records()["link-1"]["state"] == "running"
        if arrival == "replacement":
            assert links.start(_link("link-2"), authorize=authorize, report=report, discard=discard) == "started"
        else:
            assert links.start(_link("link-1"), authorize=authorize, report=report, discard=discard) == "running"
        for _ in range(5):
            await asyncio.sleep(0.02)
            await asyncio.gather(*list(links.tasks.values()), return_exceptions=True)

    asyncio.run(scenario())
    assert order.count("discard") == 1
    records = links._records()
    assert records["link-1"]["state"] == "ended" and records["link-1"]["outcome"] == "cancelled"
    assert "authorize:link-1" not in order
    if arrival == "replacement":
        assert order.count("authorize:link-2") == 1
        assert order.index("discard") < order.index("authorize:link-2")
        assert records["link-2"]["outcome"] == "confirmed"


def test_a_superseded_tasks_callback_never_touches_the_record(tmp_path):
    """The done callback is fenced on the slot: a task no longer in its link's slot changes nothing."""

    links = card_link.CardLinks(tmp_path / "links.json")
    links._set("link-1", project_ref=B, state="running")
    calls: list[str] = []

    async def discard(project_ref, access_id="", since=""):
        calls.append("discard")

    async def scenario():
        old = asyncio.get_running_loop().create_task(asyncio.sleep(1))
        links._register("link-1", B, old, discard)
        links.tasks["link-1"] = asyncio.get_running_loop().create_task(asyncio.sleep(0))   # a newer owner
        old.cancel()
        await asyncio.sleep(0.01)

    asyncio.run(scenario())
    assert calls == [] and links._records()["link-1"]["state"] == "running"


def test_an_exhausted_unscoped_cleanup_fences_the_projects_next_consent(tmp_path, monkeypatch):
    """Review P1: link-1 never confirmed and its cleanup exhausted its retries (no access id to fence on).
    - link-2 for the project, while the Hub still fails: the cleanup is resumed once, still fails, and link-2 is
      refused before taking any consent (no authorize).
    - link-3 once the Hub is back: link-1's cleanup completes first; then link-3 takes its consent, and an old
      cancel for link-1 replayed while that consent is held before confirmation discards nothing."""

    monkeypatch.setattr(card_link, "CLEANUP_RETRY_SECONDS", (0.0,))
    links = card_link.CardLinks(tmp_path / "links.json")
    hub = {"up": False}
    discards: list[str] = []
    authorized: list[str] = []
    reports: list[dict] = []
    held = asyncio.Event()
    holding = asyncio.Event()

    async def report(payload):
        reports.append(dict(payload))

    async def discard(project_ref, access_id="", since=""):
        if not hub["up"]:
            raise RuntimeError("hub unavailable")
        discards.append(f"{project_ref}|{access_id}")

    def authorize(outcome=None):
        async def run(*, project_ref, device_presenter, card_link_id="", before_card_ready=None):
            authorized.append(card_link_id)
            if outcome is not None:
                raise outcome
            holding.set()
            await held.wait()   # the fresh consent is held, before card_ready / card_confirm
            return {"project_card": {"state": "confirmed", "access_id": "aut-3"}}
        return run

    async def scenario():
        links.start(_link("link-1"), authorize=authorize(DomainError("work_card_limit", "no", status=409)),
                    report=report, discard=discard)
        await asyncio.gather(*list(links.tasks.values()), return_exceptions=True)
        assert links._records()["link-1"]["state"] == "cleanup" and links._records()["link-1"]["access_id"] == ""
        links.start(_link("link-2"), authorize=authorize(), report=report, discard=discard)
        for _ in range(3):
            await asyncio.sleep(0.01)
            await asyncio.gather(*list(links.tasks.values()), return_exceptions=True)
        assert "link-2" not in authorized
        assert links._records()["link-2"]["outcome"] == "refused"
        hub["up"] = True
        links.start(_link("link-3"), authorize=authorize(), report=report, discard=discard)
        await asyncio.wait_for(holding.wait(), 1)
        assert discards == [f"{B}|"]            # link-1's own cleanup, before link-3's consent
        assert links._records()["link-1"]["state"] == "ended"
        replay = links.start(_link("link-1", action="cancel"), authorize=authorize(), report=report,
                             discard=discard)
        assert replay == "ignored"
        await asyncio.sleep(0.01)
        assert discards == [f"{B}|"]            # nothing touched link-3's held consent
        held.set()
        await asyncio.gather(*list(links.tasks.values()), return_exceptions=True)

    asyncio.run(scenario())
    assert authorized == ["link-1", "link-3"]
    assert {"link_id": "link-2", "state": "refused", "code": card_link.CLEANUP_PENDING} in reports
    assert links._records()["link-3"]["outcome"] == "confirmed"


def test_a_refused_prompt_report_stops_the_link_at_once_and_says_why(tmp_path, caplog):
    """W1083 live (2 Dec): the project's Control Card withheld card_link.report, so the board never showed the code
    and the owner waited. A refused prompt report now ends the device flow at once, cleans up, and logs the code."""

    import logging

    h = Harness(tmp_path)
    h.report_error = DomainError("work_worker_operation_withheld_by_control_card", "withheld", status=403)
    gate = asyncio.Event()   # the device flow would wait for the owner's approval (never comes here)

    async def scenario():
        h.start(_link(), h.authorize(wait=gate))
        await asyncio.wait_for(_settle(h.links.tasks["link-1"]), 2)

    with caplog.at_level(logging.INFO, logger="project_board.client.card_link"):
        asyncio.run(scenario())
    record = h.links._records()["link-1"]
    assert record["state"] == "ended" and record["outcome"] == "closed"
    assert h.ready_seen == []                     # never reached card_ready
    assert [r["state"] for r in h.reports] == ["prompted"]   # no end report after a refusal
    assert h.discarded == [B]
    assert "card link report refused link=link-1 state=prompted code=work_worker_operation_withheld_by_control_card" in caplog.text


def test_a_delivered_report_is_logged(tmp_path, caplog):
    import logging

    h = Harness(tmp_path)

    async def scenario():
        h.start(_link(), h.authorize())
        await _settle(h.links.tasks["link-1"])

    with caplog.at_level(logging.INFO, logger="project_board.client.card_link"):
        asyncio.run(scenario())
    assert "card link reported link=link-1 state=prompted" in caplog.text


def test_a_refused_end_report_does_not_interrupt_the_cleanup(tmp_path):
    h = Harness(tmp_path)

    async def report(payload):
        h.reports.append(dict(payload))
        if payload["state"] != "prompted":
            raise DomainError("work_worker_operation_withheld_by_control_card", "withheld", status=403)

    async def discard(project_ref, access_id="", since=""):
        await asyncio.sleep(0.01)   # the Hub call takes a moment: a cancellation here would cut the cleanup
        h.discarded.append(project_ref)

    async def scenario():
        h.links.start(_link(), authorize=h.authorize(DomainError("work_card_limit", "no", status=409)),
                      report=report, discard=discard)
        await asyncio.wait_for(_settle(h.links.tasks["link-1"]), 2)

    asyncio.run(scenario())
    assert [r["state"] for r in h.reports] == ["prompted", "refused"]
    assert h.discarded == [B]
    assert h.links._records()["link-1"]["state"] == "ended"


@pytest.mark.asyncio
async def test_a_direct_report_goes_through_the_real_mcp_client(monkeypatch, tmp_path):
    """W1083 live (2 Dec 18:51Z): _coordinate_direct builds the real ProblemBoardMcpClient, which has no
    action_with_transport_identity, so every report raised AttributeError before any tool call. This drives the
    real client class over a fake MCP remote (its call_tool), as the relay's in-process path does."""

    import contextlib

    import connection_hub.caller.profile_connection as profile_connection
    import connection_hub.caller.services as caller_services
    from project_board.client import cli, mcp_client
    from relay_helpers import make_host

    host, _identity, channel = make_host(tmp_path)
    calls = []

    class Remote:
        async def call_tool(self, *, name, arguments, input_responses, request_state, meta, progress_callback):
            calls.append((name, arguments))
            envelope = {"ok": True, "operation": name, "object": {"card_link": {"state": "prompted"}}}
            return SimpleNamespace(structuredContent=envelope, content=[], isError=False)

    @contextlib.asynccontextmanager
    async def connect(**_kwargs):
        yield Remote(), None

    services = SimpleNamespace(profiles=SimpleNamespace(require=lambda name: SimpleNamespace(endpoint="https://x/mcp")),
                               credentials=None, oauth_profile_sessions=None)
    monkeypatch.setattr(caller_services, "build_caller_services", lambda **_kwargs: services)
    monkeypatch.setattr(profile_connection, "connect_profile_tools", connect)
    monkeypatch.setattr(mcp_client, "governed_endpoint_identity", lambda endpoint: None)
    assert not hasattr(mcp_client.ProblemBoardMcpClient, "action_with_transport_identity")   # the real class
    answer = await cli._coordinate_direct(config=host, channel=channel, action=card_link.REPORT_ACTION, object_ref=B,
                                          payload={"link_id": "link-1", "state": "prompted"},
                                          transport_request_id="card-link-link-1-prompted")
    assert calls == [(card_link.REPORT_ACTION, {"object_ref": B, "payload": {"link_id": "link-1", "state": "prompted"}})]
    assert answer["object"]["card_link"]["state"] == "prompted"


# --- W1083 live (2 Dec, try 3): the agent's own Card calls go over the Data Bus, not the MCP guard ----------------

class _Bus:
    """The Data Bus under the real ProblemBoardDataBusClient: it records each request and answers the board's
    success envelope."""

    connected = True
    connection_generation = 1

    def __init__(self):
        self.requests = []

    async def request(self, *, subject, object_ref, payload, idempotency_key, message_id, **_options):
        self.requests.append({"object_ref": object_ref, "payload": payload, "message_id": message_id,
                              "idempotency_key": idempotency_key})
        operation = payload["operation"]
        answer = {"card_link": {"state": "prompted"}} if operation == card_link.REPORT_ACTION else {"state": "applied"}
        return SimpleNamespace(status="ok", error=None,
                               data={"ok": True, "operation": operation, "object": answer})


def _live_session(supervisor, channel, bus):
    from project_board.client.mcp_client import ProblemBoardDataBusClient

    client = ProblemBoardDataBusClient(bus, partition_ref="work:project:own")
    supervisor._sessions[channel.worker_name] = SimpleNamespace(closing=False, adapter=SimpleNamespace(client=client))


def test_a_report_goes_over_the_channels_data_bus_with_its_transport_identity(tmp_path, monkeypatch):
    """The MCP guard refused the report (operation_not_consented) for a Card older than the operation; the Data Bus
    admits the active Card and the board decides. The real Data Bus client keeps the report's transport identity."""

    import uuid

    from project_board.client import cli
    from relay_helpers import make_host, make_supervisor

    host, _identity, channel = make_host(tmp_path)
    supervisor = make_supervisor(host)
    bus = _Bus()
    _live_session(supervisor, channel, bus)

    async def no_direct(**_kwargs):
        raise AssertionError("the MCP path was used while the channel is live")

    monkeypatch.setattr(cli, "_coordinate_direct", no_direct)
    report = supervisor._card_link_report(host, channel, B)
    answer = asyncio.run(report({"link_id": "link-1", "state": "prompted", "user_code": "AB-12"}))
    assert answer["object"]["card_link"]["state"] == "prompted"
    [sent] = bus.requests
    assert sent["payload"]["operation"] == card_link.REPORT_ACTION and sent["payload"]["object_ref"] == B
    assert sent["message_id"] == str(uuid.uuid5(uuid.NAMESPACE_URL,
                                                "problem-board-coordinate:card-link-link-1-prompted"))


def test_without_a_live_channel_the_report_falls_back_to_the_direct_path(tmp_path, monkeypatch):
    from project_board.client import cli
    from relay_helpers import make_host, make_supervisor

    host, _identity, channel = make_host(tmp_path)
    supervisor = make_supervisor(host)
    sent = []

    async def fake_direct(*, config, channel, action, object_ref, payload, transport_request_id=""):
        sent.append((action, object_ref, transport_request_id))
        return {"ok": True}

    monkeypatch.setattr(cli, "_coordinate_direct", fake_direct)
    asyncio.run(supervisor._card_link_report(host, channel, B)({"link_id": "link-1", "state": "refused"}))
    assert sent == [(card_link.REPORT_ACTION, B, "card-link-link-1-refused")]


def test_card_confirm_goes_through_the_own_card_call_and_card_ready_keeps_the_new_card(tmp_path, monkeypatch):
    from project_board.client import authorization, cli
    from relay_helpers import make_host

    host, _identity, channel = make_host(tmp_path)
    direct, own = [], []

    async def fake_direct(*, config, channel, action, object_ref, payload, transport_request_id=""):
        direct.append((action, channel.profile))
        return {"ok": True, "operation": action, "object": {"confirm_nonce": "n-1", "access_id": "aut-2"}}

    async def own_card_call(*, action, object_ref, payload, transport_request_id=""):
        own.append((action, object_ref, dict(payload)))
        return {"ok": True, "operation": action, "object": {"state": "applied", "expires_at": "2026-12-03T00:00:00Z"}}

    monkeypatch.setattr(cli, "_coordinate_direct", fake_direct)
    confirmed = asyncio.run(authorization._confirm_project_card(host, channel, B, "p-beta", card_link_id="link-1",
                                                                own_card_call=own_card_call))
    assert direct == [(authorization.CARD_READY_ACTION, "p-beta")]   # the new Card: approved with today's catalogue
    assert own == [(authorization.CARD_CONFIRM_ACTION, B, {"confirm_nonce": "n-1"})]
    assert confirmed["state"] == "applied" and confirmed["access_id"] == "aut-2"


def test_the_relay_hands_its_own_card_call_to_the_authorization(tmp_path, monkeypatch):
    from project_board.client import authorization
    from relay_helpers import make_host, make_supervisor

    host, _identity, channel = make_host(tmp_path)
    supervisor = make_supervisor(host)
    seen = {}

    async def fake_authorize(config_path, **kwargs):
        seen.update(kwargs)
        raise DomainError("work_worker_owner_not_member", "x")

    monkeypatch.setattr(authorization, "authorize_worker_profile", fake_authorize)
    monkeypatch.setattr(supervisor, "_card_link_report", lambda *_a: (lambda payload: asyncio.sleep(0)))

    async def scenario():
        supervisor._card_link_notice(channel.worker_name, card_link.notice(_board_notice()))
        await _settle(supervisor._card_links[channel.worker_name].tasks["link-1"])

    asyncio.run(scenario())
    assert callable(seen.get("own_card_call"))


@pytest.mark.parametrize("failure, code", [
    (DomainError("work_worker_project_card_limit", "x", status=409, details={"step": "project.worker.card_ready"}),
     "work_worker_project_card_limit"),
    (RuntimeError("boom"), "work_relay_card_link_failed"),
])
def test_a_refusal_is_logged_with_its_code_and_reported_with_it(tmp_path, caplog, failure, code):
    """W1083 live (2 Dec, try 4): the dialog said "Refused" and nothing said why. The relay logs the code (and the
    step) and sends it in the refused report."""

    import logging

    h = Harness(tmp_path)

    async def scenario():
        h.start(_link(), h.authorize(failure))
        await _settle(h.links.tasks["link-1"])

    with caplog.at_level(logging.WARNING, logger="project_board.client.card_link"):
        asyncio.run(scenario())
    assert {"link_id": "link-1", "state": "refused", "code": code} in h.reports
    assert f"link=link-1 code={code}" in caplog.text
    if isinstance(failure, DomainError):
        assert "step=project.worker.card_ready" in caplog.text


def test_card_ready_goes_through_the_new_card_call_with_the_new_profile(tmp_path, monkeypatch):
    """W1083 live (2 Dec, try 4): the new Card's own operation list (from the further project's preset) does not
    name card_ready, and the Hub MCP guard refused it; it now goes over a Data Bus connection opened with that Card."""

    from project_board.client import authorization, cli
    from relay_helpers import make_host

    host, _identity, channel = make_host(tmp_path)
    new, own = [], []

    async def no_direct(**_kwargs):
        raise AssertionError("the MCP path was used for a card link call")

    async def new_card_call(*, project_profile, action, object_ref, payload):
        new.append((project_profile, action, object_ref, payload.get("link_id")))
        return {"ok": True, "operation": action, "object": {"confirm_nonce": "n-1", "access_id": "aut-2"}}

    async def own_card_call(*, action, object_ref, payload, transport_request_id=""):
        own.append(action)
        return {"ok": True, "operation": action, "object": {"state": "applied"}}

    monkeypatch.setattr(cli, "_coordinate_direct", no_direct)
    confirmed = asyncio.run(authorization._confirm_project_card(
        host, channel, B, "p-beta", card_link_id="link-1", own_card_call=own_card_call, new_card_call=new_card_call))
    assert new == [("p-beta", authorization.CARD_READY_ACTION, B, "link-1")]
    assert own == [authorization.CARD_CONFIRM_ACTION]
    assert confirmed["access_id"] == "aut-2"


def test_the_relays_new_card_call_opens_a_data_bus_connection_with_the_new_profile(tmp_path):
    import contextlib

    from project_board.client.mcp_client import ProblemBoardDataBusClient
    from relay_helpers import make_host, make_supervisor

    host, _identity, channel = make_host(tmp_path)
    supervisor = make_supervisor(host)
    bus, opened = _Bus(), []

    @contextlib.asynccontextmanager
    async def connector(host_config, opened_channel, *, replacement_epoch):
        opened.append(opened_channel.profile)
        yield ProblemBoardDataBusClient(bus, partition_ref="work:project:own")

    supervisor.connector = connector
    call = supervisor._new_card_call(host, channel)
    answer = asyncio.run(call(project_profile="p-beta", action=card_link.REPORT_ACTION, object_ref=B,
                              payload={"link_id": "link-1", "state": "prompted"}))
    assert opened == ["p-beta"]                       # the new Card's own profile, not the channel's
    assert bus.requests[0]["payload"]["operation"] == card_link.REPORT_ACTION
    assert answer["ok"] is True


def test_the_relay_hands_its_new_card_call_to_the_authorization(tmp_path, monkeypatch):
    from project_board.client import authorization
    from relay_helpers import make_host, make_supervisor

    host, _identity, channel = make_host(tmp_path)
    supervisor = make_supervisor(host)
    seen = {}

    async def fake_authorize(config_path, **kwargs):
        seen.update(kwargs)
        raise DomainError("work_worker_owner_not_member", "x")

    monkeypatch.setattr(authorization, "authorize_worker_profile", fake_authorize)
    monkeypatch.setattr(supervisor, "_card_link_report", lambda *_a: (lambda payload: asyncio.sleep(0)))

    async def scenario():
        supervisor._card_link_notice(channel.worker_name, card_link.notice(_board_notice()))
        await _settle(supervisor._card_links[channel.worker_name].tasks["link-1"])

    asyncio.run(scenario())
    assert callable(seen.get("new_card_call"))


@pytest.mark.parametrize("ending, expected", [
    ("confirmed", "card link confirmed link=link-1 card_returned=True"),
    ("closed", "card link closed link=link-1 code=work_card_link_closed step=project.worker.card_ready"),
    ("cancelled", "card link cancelled link=link-1 code="),
])
def test_every_way_a_link_ends_is_logged(tmp_path, caplog, ending, expected):
    """The operator, 2 Dec ~20:46Z: "all muyst be always logged. wr cannot have non logged scenarios." A link that
    is confirmed, closed by the board or cancelled leaves its line, with its code and step."""

    import logging

    h = Harness(tmp_path)
    gate = asyncio.Event()
    outcome = {"closed": DomainError("work_card_link_closed", "closed", status=409,
                                     details={"step": "project.worker.card_ready"})}.get(ending)

    async def scenario():
        h.start(_link(), h.authorize(outcome, wait=gate if ending == "cancelled" else None))
        if ending == "cancelled":
            await asyncio.sleep(0.01)
            h.start(_link(action="cancel"), h.authorize())
        await _settle(h.links.tasks["link-1"])

    with caplog.at_level(logging.INFO, logger="project_board.client.card_link"):
        asyncio.run(scenario())
    assert expected in caplog.text


@pytest.mark.parametrize("failing", ["ready", "confirm"])
def test_a_data_bus_refusal_names_its_step_and_keeps_the_boards_code(tmp_path, failing):
    from project_board.client import authorization
    from relay_helpers import make_host

    host, _identity, channel = make_host(tmp_path)

    async def new_card_call(*, project_profile, action, object_ref, payload):
        if failing == "ready":
            raise DomainError("work_card_link_closed", "closed", status=409)
        return {"ok": True, "operation": action, "object": {"confirm_nonce": "n-1", "access_id": "aut-2"}}

    async def own_card_call(*, action, object_ref, payload, transport_request_id=""):
        raise DomainError("work_worker_card_confirm_invalid", "bad nonce", status=409)

    with pytest.raises(DomainError) as caught:
        asyncio.run(authorization._confirm_project_card(host, channel, B, "p-beta", card_link_id="link-1",
                                                        own_card_call=own_card_call, new_card_call=new_card_call))
    step = authorization.CARD_READY_ACTION if failing == "ready" else authorization.CARD_CONFIRM_ACTION
    code = "work_card_link_closed" if failing == "ready" else "work_worker_card_confirm_invalid"
    assert caught.value.code == code and caught.value.details["step"] == step


def test_a_card_not_bound_refusal_names_its_project_and_never_parks_the_channel():
    # W1140: one project's bound Card missing here affects that project only; the next step names it.
    from project_board.client.authorization import authorization_observation
    from project_board.contract.errors import DomainError

    refusal = DomainError("work_worker_card_not_bound", "The agent works in this project with the project's own Card.",
                          status=403, details={"project_ref": GAMMA, "worker_name": "w"})
    observation = authorization_observation(refusal)
    assert observation["terminal_channel"] is False
    assert (observation["state"], observation["action"]) == ("project_card_not_bound", "relink_project")
    assert observation["project_ref"] == GAMMA
    # Any other refusal without a project keeps its shape (no project_ref key).
    assert "project_ref" not in authorization_observation(DomainError("delegated_card_expired", "x", status=401))


# --- W1179: the machine link ("Found on your machines" -> Confirm) ------------------------------------------------

def _machine_link(**overrides):
    return {"link_id": "mlink-1", "kind": "machine", "action": "authorize", "host_id": "host-one", "project_ref": B,
            **overrides}


def test_a_machine_link_names_a_host_and_the_project_it_was_delivered_in():
    assert card_link.notice(_board_notice(_machine_link())) == card_link.CardLinkNotice(
        link_id="mlink-1", project_ref=B, action="authorize", kind="machine", host_id="host-one")
    for bad in (_machine_link(project_ref=""), _machine_link(host_id=""), _machine_link(action="release")):
        with pytest.raises(DomainError) as caught:
            card_link.notice(_board_notice(bad))
        assert caught.value.code == "work_relay_card_link_invalid"


def _run_machine_link(tmp_path, monkeypatch, link, *, held=""):
    from project_board.client import cli, machine
    from relay_helpers import make_host, make_supervisor

    host, _identity, channel = make_host(tmp_path)
    supervisor = make_supervisor(host)
    reported, authorized, registered = [], [], []

    async def fake_direct(*, config, channel, action, object_ref, payload, transport_request_id=""):
        reported.append({"action": action, "object_ref": object_ref, "payload": payload, "profile": channel.profile})
        return {"ok": True}

    async def fake_authorize(config_path, *, device, device_presenter, **_):
        authorized.append(device)
        device_presenter(_prompt())
        return {"action": "authorized"}

    async def fake_register(config_path, *, card_link_id="", **_):
        registered.append(card_link_id)
        return {"machine": {"registered_at": "2026-12-06T20:00:00Z"}, "projects": []}

    monkeypatch.setattr(cli, "_coordinate_direct", fake_direct)
    monkeypatch.setattr(machine, "held_machine_card", lambda _path: held)
    monkeypatch.setattr(machine, "authorize_machine_profile", fake_authorize)
    monkeypatch.setattr(machine, "register", fake_register)

    async def scenario():
        handled, summary, reason = supervisor._card_link_notice(channel.worker_name,
                                                                card_link.notice(_board_notice(link)))
        assert handled and reason == "" and summary == "machine link authorize: started"
        await _settle(supervisor._card_links[relay_module.MACHINE_LINKS_KEY].tasks["mlink-1"])

    asyncio.run(scenario())
    return channel, reported, authorized, registered


def test_a_machine_link_approves_this_machine_and_registers_with_the_link(tmp_path, monkeypatch):
    channel, reported, authorized, registered = _run_machine_link(tmp_path, monkeypatch, _machine_link())
    assert authorized == [True] and registered == ["mlink-1"]
    # register with card_link_id is what closes the link on the board; the relay reports nothing after it.
    assert [r["payload"]["state"] for r in reported] == ["prompted"]
    assert all(r["action"] == card_link.REPORT_ACTION and r["profile"] == channel.profile for r in reported)
    assert all(r["object_ref"] == B for r in reported)   # reported on the project the link was delivered in
    assert "device_code" not in json.dumps(reported)


@pytest.mark.parametrize(("link", "held", "code"), [
    (_machine_link(host_id="host-two"), "", "work_relay_card_link_host_mismatch"),
    (_machine_link(), "held", "work_relay_machine_card_held"),
    (_machine_link(), "other_board", "work_relay_machine_card_other_board"),
])
def test_a_machine_link_is_refused_by_code_before_any_approval(tmp_path, monkeypatch, link, held, code):
    _channel, reported, authorized, registered = _run_machine_link(tmp_path, monkeypatch, link, held=held)
    assert authorized == [] and registered == []
    assert [r["payload"] for r in reported] == [{"link_id": "mlink-1", "state": "refused", "code": code}]
