"""W1083: a card link the owner starts from the board, carried out by the agent's relay.

The board sends a ``request`` control carrying ``{"card_link": {link_id, project_ref, action}}``. The relay takes
it (no inbox file, no session needed), starts the device authorization for that project with a presenter that
reports only the public prompt, and reports ``refused`` or ``expired`` when it ends that way. A cancel stops it and
forgets the pending profile. A restart reports every link left waiting as expired.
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
BOARD = "control-plane"
PROJECT = "work:project:demo-project-0a1b2c3d"
B = "work:project:beta-project-1a2b3c4d"


def _control(sender=BOARD, *, link=None, where="mail"):
    link = link if link is not None else {"link_id": "link-1", "project_ref": B, "action": "authorize"}
    inner = {card_link.PAYLOAD_KEY: link}
    payload = ({"subject": "Card link", "body": "x", "mail": {"kind": "request", "sender": sender, "payload": inner}}
               if where == "mail" else {"subject": "Card link", **inner})
    return {"ref": "work:control:command_1", "kind": "request", "sender": sender, "payload": payload,
            "created_at": "2026-12-02T13:30:00Z"}


def _prompt(**overrides):
    values = dict(verification_uri="https://hub.example/device", verification_uri_complete="https://hub.example/device?c=AB-12",
                  user_code="AB-12", expires_in=600, interval=5, device_code="SECRET-DEVICE-CODE")
    values.update(overrides)
    return SimpleNamespace(**values)


# --- the notice ----------------------------------------------------------------------------------------------

@pytest.mark.parametrize("where", ["mail", "top"])
def test_a_board_card_link_is_recognised_where_the_board_puts_it(where):
    link = card_link.notice(_control(where=where))
    assert link == card_link.CardLinkNotice(link_id="link-1", project_ref=B, action="authorize")


def test_other_controls_are_not_card_links():
    assert card_link.notice({"kind": "request", "sender": BOARD, "payload": {"subject": "hi"}}) is None
    assert card_link.notice({"kind": "mail", "payload": {"mail": {"payload": {"other": 1}}}}) is None


def test_a_card_link_from_anyone_but_the_board_is_refused():
    with pytest.raises(DomainError) as refused:
        card_link.notice(_control(sender="claude-code-other"))
    assert refused.value.code == "work_relay_card_link_not_from_board"


@pytest.mark.parametrize("link", [
    {"link_id": "", "project_ref": B, "action": "authorize"},
    {"link_id": "link-1", "project_ref": "beta", "action": "authorize"},
    {"link_id": "link-1", "project_ref": B, "action": "link-now"},
    "not-a-mapping",
])
def test_a_malformed_card_link_is_refused(link):
    with pytest.raises(DomainError) as refused:
        card_link.notice(_control(link=link))
    assert refused.value.code == "work_relay_card_link_invalid"


# --- the prompt ----------------------------------------------------------------------------------------------

def test_only_the_public_prompt_fields_are_reported():
    now = datetime(2026, 12, 2, 13, 30, tzinfo=timezone.utc)
    report = card_link.prompt_report("link-1", _prompt(), now=now)
    assert report == {"link_id": "link-1", "state": "prompted", "verification_uri": "https://hub.example/device",
                      "verification_uri_complete": "https://hub.example/device?c=AB-12", "user_code": "AB-12",
                      "expires_at": "2026-12-02T13:40:00Z"}
    assert "SECRET-DEVICE-CODE" not in json.dumps(report)


@pytest.mark.parametrize("bad", [dict(verification_uri="http://hub.example/device"),
                                 dict(verification_uri_complete="http://x"), dict(user_code=""),
                                 dict(user_code="X" * 40), dict(user_code="AB 12"), dict(user_code="<b>")])
def test_an_unsafe_prompt_is_never_reported(bad):
    with pytest.raises(DomainError):
        card_link.prompt_report("link-1", _prompt(**bad))


# --- running a link ------------------------------------------------------------------------------------------

def _links(tmp_path):
    return card_link.CardLinks(tmp_path / "card-links" / f"{WORKER}.json")


def _run(coro):
    return asyncio.run(coro)


def _authorize(outcome):
    """A fake device authorization: shows the prompt, then ends as ``outcome`` (None, an exception, or a gate)."""

    async def authorize(*, project_ref, device_presenter, card_link_id=""):
        assert project_ref.startswith("work:project:") and card_link_id
        device_presenter(_prompt())
        if isinstance(outcome, asyncio.Event):
            await outcome.wait()
        elif isinstance(outcome, BaseException):
            raise outcome
        return {"state": "authorized"}

    return authorize


def test_a_link_reports_its_prompt_and_then_nothing_once_the_card_is_confirmed(tmp_path):
    reports = []

    async def report(payload):
        reports.append(dict(payload))

    async def scenario():
        links = _links(tmp_path)
        link = card_link.notice(_control())
        assert links.start(link, authorize=_authorize(None), report=report, forget=lambda ref: None) == "started"
        await links.tasks["link-1"]

    _run(scenario())
    assert [r["state"] for r in reports] == ["prompted"]
    assert reports[0]["user_code"] == "AB-12" and "device_code" not in reports[0]
    assert json.loads((tmp_path / "card-links" / f"{WORKER}.json").read_text())["links"] == {}


@pytest.mark.parametrize("error, state, code", [
    (DomainError("oauth_device_expired", "expired"), "expired", None),
    (DomainError("work_worker_card_already_bound", "bound"), "refused", "work_worker_card_already_bound"),
    (RuntimeError("socket closed"), "refused", "work_relay_card_link_failed"),
])
def test_a_link_that_ends_badly_reports_how(tmp_path, error, state, code):
    reports = []

    async def report(payload):
        reports.append(dict(payload))

    async def scenario():
        links = _links(tmp_path)
        links.start(card_link.notice(_control()), authorize=_authorize(error), report=report, forget=lambda r: None)
        await asyncio.gather(links.tasks["link-1"], return_exceptions=True)

    _run(scenario())
    assert [r["state"] for r in reports] == ["prompted", state]
    assert reports[-1].get("code") == code
    assert "socket closed" not in json.dumps(reports)  # never an exception's text


def test_a_repeated_control_runs_the_link_once_and_a_cancel_stops_it_and_forgets(tmp_path):
    reports, forgotten = [], []

    async def report(payload):
        reports.append(dict(payload))

    async def scenario():
        links = _links(tmp_path)
        gate = asyncio.Event()
        link = card_link.notice(_control())
        assert links.start(link, authorize=_authorize(gate), report=report, forget=forgotten.append) == "started"
        await asyncio.sleep(0)
        assert links.start(link, authorize=_authorize(gate), report=report, forget=forgotten.append) == "running"
        task = links.tasks["link-1"]
        cancel = card_link.CardLinkNotice(link_id="link-1", project_ref=B, action="cancel")
        assert links.start(cancel, authorize=_authorize(gate), report=report, forget=forgotten.append) == "cancelled"
        with pytest.raises(asyncio.CancelledError):
            await task

    _run(scenario())
    assert [r["state"] for r in reports] == ["prompted"]  # the cancel reports nothing: the board cancelled it
    assert forgotten == [B]
    assert json.loads((tmp_path / "card-links" / f"{WORKER}.json").read_text())["links"] == {}


def test_after_a_restart_every_link_left_waiting_is_reported_expired(tmp_path):
    reports = []

    async def report(payload):
        reports.append(dict(payload))

    path = tmp_path / "card-links" / f"{WORKER}.json"
    path.parent.mkdir(parents=True)
    path.write_text(json.dumps({"schema": "problem-board.card-links.v1", "links": {"link-1": B, "link-2": B}}))
    swept = _run(_links(tmp_path).sweep_after_restart(report))
    assert swept == ["link-1", "link-2"]
    assert reports == [{"link_id": "link-1", "state": "expired"}, {"link_id": "link-2", "state": "expired"}]
    assert json.loads(path.read_text())["links"] == {}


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
        max_control_bytes=65536, allowed_peer_workers=(BOARD, "claude-code-other"))
    adapter.client = client
    adapter._transcription_notice = None
    adapter._card_link_notice = handler
    adapter._extra_capabilities = None
    return adapter


def _settles(client):
    return [c for c in client.calls if c["action"] in {"control.acknowledge", "control.refuse"}]


def test_the_relay_runs_a_board_card_link_and_writes_no_inbox_file():
    seen = []
    client = Client([_control()])
    adapter = _adapter(client, lambda worker, link: seen.append((worker, link)) or (True, "card link authorize: started", ""))
    asyncio.run(adapter._pull_controls())  # no field store: an inbox write would raise
    assert seen == [(WORKER, card_link.CardLinkNotice(link_id="link-1", project_ref=B, action="authorize"))]
    [settle] = _settles(client)
    assert settle["action"] == "control.acknowledge"


def test_a_card_link_from_a_peer_is_refused_and_never_run():
    seen = []
    client = Client([_control(sender="claude-code-other")])
    adapter = _adapter(client, lambda worker, link: seen.append(link) or (True, "x", ""))
    asyncio.run(adapter._pull_controls())
    assert seen == []
    [settle] = _settles(client)
    assert settle["action"] == "control.refuse"
    assert settle["payload"]["result"] == {"card_link": {"refused": "work_relay_card_link_not_from_board"}}


def test_a_relay_without_the_handler_refuses_rather_than_delivering():
    client = Client([_control()])
    adapter = _adapter(client, None)
    asyncio.run(adapter._pull_controls())
    [settle] = _settles(client)
    assert settle["action"] == "control.refuse"
    assert settle["payload"]["result"] == {"card_link": {"refused": "work_relay_card_link_unavailable"}}


# --- the supervisor wires it to this machine's channel ----------------------------------------------------

def test_the_supervisor_authorizes_with_the_channel_and_reports_with_its_own_card(tmp_path, monkeypatch):
    from project_board.client import authorization, cli
    from relay_helpers import make_host, make_supervisor

    host, identity, channel = make_host(tmp_path)
    supervisor = make_supervisor(host)
    authorized, reported = [], []

    async def fake_authorize(config_path, *, profile_name, device, project_ref, device_presenter, card_link_id):
        authorized.append({"profile": profile_name, "device": device, "project_ref": project_ref,
                           "card_link_id": card_link_id})
        device_presenter(_prompt())
        return {"state": "authorized"}

    async def fake_direct(*, config, channel, action, object_ref, payload):
        reported.append({"action": action, "object_ref": object_ref, "payload": payload,
                         "profile": channel.profile})
        return {"ok": True}

    monkeypatch.setattr(authorization, "authorize_worker_profile", fake_authorize)
    monkeypatch.setattr(cli, "_coordinate_direct", fake_direct)

    async def scenario():
        link = card_link.notice(_control())
        handled, summary, reason = supervisor._card_link_notice(channel.worker_name, link)
        assert handled and reason == "" and summary == "card link authorize: started"
        await supervisor._card_links[channel.worker_name].tasks["link-1"]

    asyncio.run(scenario())
    assert authorized == [{"profile": channel.profile, "device": True, "project_ref": B, "card_link_id": "link-1"}]
    [report] = reported
    assert report["action"] == card_link.REPORT_ACTION and report["object_ref"] == B
    assert report["profile"] == channel.profile  # the agent's own Card: B's does not exist yet
    assert report["payload"]["state"] == "prompted" and "device_code" not in json.dumps(report)


def test_the_supervisor_refuses_a_link_for_a_worker_not_on_this_host(tmp_path):
    from relay_helpers import make_host, make_supervisor

    host, _identity, _channel = make_host(tmp_path)
    handled, _summary, reason = make_supervisor(host)._card_link_notice(
        "claude-code-not-here", card_link.notice(_control()))
    assert not handled and reason == "work_relay_worker_not_enrolled"


def test_the_restart_sweep_runs_once_per_channel(tmp_path, monkeypatch):
    from project_board.client import cli
    from relay_helpers import make_host, make_supervisor

    host, _identity, channel = make_host(tmp_path)
    links_file = card_link.CardLinks(host.field_root / "card-links" / f"{channel.worker_name}.json")
    links_file._write({"link-9": B})
    reported = []

    async def fake_direct(*, config, channel, action, object_ref, payload):
        reported.append((object_ref, dict(payload)))
        return {"ok": True}

    monkeypatch.setattr(cli, "_coordinate_direct", fake_direct)
    supervisor = make_supervisor(host)

    async def scenario():
        supervisor._sweep_card_links_once(host, channel)
        supervisor._sweep_card_links_once(host, channel)  # a reopen does not sweep again
        await asyncio.gather(*supervisor._card_link_sweeps)

    asyncio.run(scenario())
    assert reported == [(B, {"link_id": "link-9", "state": "expired"})]


@pytest.mark.asyncio
async def test_authorize_hands_the_relays_presenter_to_connection_hub(monkeypatch, tmp_path):
    from unittest.mock import AsyncMock

    from project_board.client import authorization
    from relay_helpers import make_host
    from test_project_profile_authorization import _services

    host, _identity, channel = make_host(tmp_path)
    result = SimpleNamespace(
        profile=SimpleNamespace(name="ignored", endpoint="https://runtime.example/mcp", access_id="aut_new",
                                auth_type="oauth"),
        probe=SimpleNamespace(to_dict=lambda: {"reachable": True}))
    oauth = SimpleNamespace(authorize=AsyncMock(return_value=result))
    _services(monkeypatch, oauth=oauth)
    monkeypatch.setattr(authorization, "_confirm_project_card",
                        AsyncMock(return_value={"state": "confirmed", "access_id": "aut_new", "expires_at": ""}))
    present = lambda prompt: None  # noqa: E731
    await authorization.authorize_worker_profile(host.path, profile_name=channel.profile, device=True,
                                                 project_ref=B, device_presenter=present)
    assert oauth.authorize.await_args.kwargs["device_presenter"] is present
    # Without one, the terminal's printing presenter stays the default.
    oauth.authorize.reset_mock()
    await authorization.authorize_worker_profile(host.path, profile_name=channel.profile, device=True,
                                                 project_ref="work:project:gamma-project-2b3c4d5e")
    assert oauth.authorize.await_args.kwargs["device_presenter"] is authorization._device_authorization_presenter


def test_a_new_request_for_the_same_project_replaces_the_waiting_one(tmp_path):
    reports = []

    async def report(payload):
        reports.append(dict(payload))

    async def scenario():
        links = _links(tmp_path)
        gate = asyncio.Event()
        first = card_link.CardLinkNotice(link_id="link-1", project_ref=B, action="authorize")
        second = card_link.CardLinkNotice(link_id="link-2", project_ref=B, action="authorize")
        other = card_link.CardLinkNotice(link_id="link-3", project_ref="work:project:gamma-project-2b3c4d5e",
                                         action="authorize")
        links.start(first, authorize=_authorize(gate), report=report, forget=lambda r: None)
        links.start(other, authorize=_authorize(gate), report=report, forget=lambda r: None)
        await asyncio.sleep(0)
        old = links.tasks["link-1"]
        links.start(second, authorize=_authorize(gate), report=report, forget=lambda r: None)
        with pytest.raises(asyncio.CancelledError):
            await asyncio.wait_for(old, timeout=2)
        assert set(links.tasks) == {"link-2", "link-3"}  # another project's link is untouched
        assert links._taken() == {"link-2": B, "link-3": "work:project:gamma-project-2b3c4d5e"}
        gate.set()
        await asyncio.gather(*links.tasks.values())

    asyncio.run(scenario())



@pytest.mark.parametrize("where", ["report", "card_ready"])
def test_when_the_board_closes_the_link_the_relay_stops_and_forgets(tmp_path, where):
    """A report or card_ready answered work_card_link_closed (cancelled, replaced, expired): stop the poll, forget."""

    reports, forgotten = [], []
    closed = DomainError("work_card_link_closed", "closed", status=409)

    async def report(payload):
        reports.append(dict(payload))
        if where == "report":
            raise closed

    async def authorize(*, project_ref, device_presenter, card_link_id=""):
        device_presenter(_prompt())
        if where == "card_ready":
            raise closed
        await asyncio.sleep(30)  # the device poll; the closed report must stop it

    async def scenario():
        links = _links(tmp_path)
        links.start(card_link.notice(_control()), authorize=authorize, report=report, forget=forgotten.append)
        await asyncio.wait_for(asyncio.gather(links.tasks["link-1"], return_exceptions=True), timeout=5)
        assert links.tasks == {}

    asyncio.run(scenario())
    assert [r["state"] for r in reports] == ["prompted"]  # nothing after the board closed it
    assert forgotten == [B]
    assert json.loads((tmp_path / "card-links" / f"{WORKER}.json").read_text())["links"] == {}


def test_a_refusal_code_the_board_would_not_accept_is_sent_as_the_generic_failure(tmp_path):
    reports = []

    async def report(payload):
        reports.append(dict(payload))

    async def scenario():
        links = _links(tmp_path)
        links.start(card_link.notice(_control()), authorize=_authorize(DomainError("Bad Code!", "x")),
                    report=report, forget=lambda r: None)
        await asyncio.gather(links.tasks["link-1"], return_exceptions=True)

    asyncio.run(scenario())
    assert reports[-1] == {"link_id": "link-1", "state": "refused", "code": "work_relay_card_link_failed"}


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
