"""W1147: the device flow's prompt goes to the board under a join id; the new Card then closes the join."""

from __future__ import annotations

import asyncio
import io
from types import SimpleNamespace

import pytest

from project_board.client import join
from project_board.contract.errors import DomainError

JOIN_ID = "jn_a1B2c3D4e5F6g7H8i9J0k1L2m3N4o5"   # 32 characters, as the board mints
PROMPT = SimpleNamespace(verification_uri="https://hub.example/device", user_code="ABCD-1234",
                         verification_uri_complete="https://hub.example/device?c=ABCD-1234", expires_in=600,
                         device_code="secret-device-code")


class Board:
    def __init__(self, *, report_error=None, complete_error=None):
        self.reports: list[dict] = []
        self.completes: list[dict] = []
        self.report_error, self.complete_error = report_error, complete_error

    async def report(self, payload):
        self.reports.append(dict(payload))
        if self.report_error:
            raise self.report_error

    async def complete(self, payload):
        self.completes.append(dict(payload))
        if self.complete_error:
            raise self.complete_error


def _authorize(*, prompt=PROMPT, confirm_after=0.05, calls=None):
    async def authorize(config_path, *, profile_name, wait_seconds, device, device_presenter):
        if calls is not None:
            calls.append({"profile": profile_name, "device": device})
        if prompt is not None:
            device_presenter(prompt)
        await asyncio.sleep(confirm_after)
        return {"profile": profile_name, "access_id": "aut-new"}
    return authorize


def _run(board, out=None, **kwargs):
    return asyncio.run(join.authorize_with_join(
        "/nowhere/relay.json", profile_name="p1", join_id=kwargs.pop("join_id", JOIN_ID), machine_label="studio-mac",
        report=board.report, complete=board.complete, authorize=kwargs.pop("authorize", _authorize()),
        os_user=kwargs.pop("os_user", "builder"),
        out=out or io.StringIO(), **kwargs))


def test_the_prompt_goes_to_the_board_and_the_new_card_closes_the_join(caplog):
    board, out, calls = Board(), io.StringIO(), []
    with caplog.at_level("INFO"):
        result = _run(board, out=out, authorize=_authorize(calls=calls))
    assert calls == [{"profile": "p1", "device": True}]
    [sent] = board.reports
    assert set(sent) == {"join_id", "machine_label", "os_user", "user_code", "verification_uri", "expires_at"}
    assert (sent["join_id"], sent["machine_label"], sent["os_user"], sent["user_code"]) == (
        JOIN_ID, "studio-mac", "builder", "ABCD-1234")
    assert sent["verification_uri"] == "https://hub.example/device" and sent["expires_at"].endswith("Z")
    assert board.completes == [{"join_id": JOIN_ID}]
    assert result["joined"] is True and result["join"] == join.join_fingerprint(JOIN_ID)
    # Nothing to copy here: no code, no link, no device secret, and never the join id.
    assert out.getvalue() == join.WAITING_LINE + "\n"
    for text in (out.getvalue(), caplog.text, repr(result)):
        assert "ABCD-1234" not in text and "hub.example" not in text and "secret-device-code" not in text
        assert JOIN_ID not in text
    assert "outcome=prompted" in caplog.text and "outcome=joined" in caplog.text


def test_a_refused_report_ends_the_flow_at_once_with_the_boards_code(caplog):
    board = Board(report_error=DomainError("work_join_expired", "This line has expired. Copy it again.", status=410))
    with caplog.at_level("INFO"), pytest.raises(DomainError) as refused:
        _run(board, authorize=_authorize(confirm_after=30))   # the Hub would wait; the refusal does not
    assert refused.value.code == "work_join_expired" and board.completes == []
    assert "outcome=refused code=work_join_expired" in caplog.text and "step=report" in caplog.text


def test_a_second_prompt_in_one_flow_is_never_sent(caplog):
    board = Board()

    async def authorize(config_path, *, profile_name, wait_seconds, device, device_presenter):
        device_presenter(PROMPT)
        device_presenter(SimpleNamespace(**{**vars(PROMPT), "user_code": "WXYZ-0000"}))
        await asyncio.sleep(0.01)
        return {"profile": profile_name}

    with caplog.at_level("INFO"):
        _run(board, authorize=authorize)
    assert [r["user_code"] for r in board.reports] == ["ABCD-1234"]
    assert "code=work_join_already_prompted" in caplog.text


def test_a_device_flow_failure_is_logged_and_nothing_completes(caplog):
    board = Board()

    async def authorize(config_path, *, profile_name, wait_seconds, device, device_presenter):
        device_presenter(PROMPT)
        await asyncio.sleep(0.01)
        raise DomainError("oauth_device_expired", "The approval was not given in time.", status=408)

    with caplog.at_level("INFO"), pytest.raises(DomainError) as failed:
        _run(board, authorize=authorize)
    assert failed.value.code == "oauth_device_expired" and board.completes == []
    assert "outcome=failed code=oauth_device_expired" in caplog.text


def test_a_refused_complete_is_logged_with_its_code(caplog):
    board = Board(complete_error=DomainError("work_join_declined", "The person declined this machine.", status=409))
    with caplog.at_level("INFO"), pytest.raises(DomainError) as refused:
        _run(board)
    assert refused.value.code == "work_join_declined"
    assert "outcome=refused code=work_join_declined" in caplog.text and "step=complete" in caplog.text


def test_a_flow_that_asked_nothing_is_not_a_join():
    board = Board()
    with pytest.raises(DomainError) as refused:
        _run(board, authorize=_authorize(prompt=None))
    assert refused.value.code == "work_join_not_prompted" and board.reports == board.completes == []


@pytest.mark.parametrize("value", ["", "short", "x" * 20, "has space in it here 0123456", "x" * 65, "semi;colon-0123456789abcdef"])
def test_a_broken_line_is_refused_before_anything_runs(value, caplog):
    board, calls = Board(), []
    with caplog.at_level("INFO"), pytest.raises(DomainError) as refused:
        _run(board, join_id=value, authorize=_authorize(calls=calls))
    assert refused.value.code == "work_join_id_invalid" and calls == [] and board.reports == []
    assert "Copy the whole line" in str(refused.value)
    if value:
        assert value not in caplog.text


def test_the_first_card_path_passes_the_presenter_through(monkeypatch, tmp_path):
    from project_board.client import authorization
    seen = {}

    async def fake(config_path, **kwargs):
        seen.update(kwargs)
        return {}

    monkeypatch.setattr(authorization, "_authorize_worker_profile", fake)
    presenter = object()
    asyncio.run(authorization.authorize_worker_profile(tmp_path / "r.json", profile_name="p", device=True,
                                                       device_presenter=presenter))
    assert seen["device_presenter"] is presenter


def test_the_os_user_defaults_to_the_local_login_name(monkeypatch):
    monkeypatch.setattr(join.getpass, "getuser", lambda: "local-login")
    board = Board()
    _run(board, os_user=None)
    assert board.reports[0]["os_user"] == "local-login"


# The board's public answers (project_join_info, project_join_report): a refusal is HTTP 200 with ok:false in the body.

def test_a_public_refusal_in_the_body_is_raised_with_its_code_and_logged(caplog):
    with caplog.at_level("INFO"), pytest.raises(DomainError) as refused:
        join.public_answer({"ok": False, "code": "work_join_expired", "message": "This line was used or has lapsed.",
                            "status": 410}, step="report", join="abc")
    assert (refused.value.code, refused.value.status) == ("work_join_expired", 410)
    assert "This line was used" in str(refused.value)
    assert "outcome=refused code=work_join_expired join=abc step=report" in caplog.text


def test_a_public_answer_that_is_neither_is_invalid():
    for body in (None, "text", {}, {"ok": False}, {"ok": "yes"}, []):
        with pytest.raises(DomainError) as refused:
            join.public_answer(body, step="info")
        assert refused.value.code == "work_join_answer_invalid", body
    assert join.public_answer({"ok": True, "state": "prompted"}, step="report") == {"state": "prompted"}
    with pytest.raises(DomainError) as odd:
        join.public_answer({"ok": False, "code": "work_join_not_found", "status": 200}, step="info")
    assert odd.value.status == 409   # a refusal never reads as success, whatever status it names


def test_join_info_names_the_kind_and_the_project(caplog):
    with caplog.at_level("INFO"):
        info = join.join_info({"ok": True, "state": "open", "kind": "resident", "project_ref": "work:project:p1",
                               "expires_at": "2026-12-05T11:00:00Z"})
    assert (info.kind, info.project_ref, info.state) == ("resident", "work:project:p1", "open")
    assert "outcome=read" in caplog.text and "kind=resident" in caplog.text
    for body in ({"ok": True, "kind": "coordinator", "project_ref": "work:project:p1"},
                 {"ok": True, "kind": "worker", "project_ref": "p1"}):
        with pytest.raises(DomainError) as refused:
            join.join_info(body)
        assert refused.value.code == "work_join_info_invalid"


# A resident join: the machine's resident Card for the project, completed naming its host.

def _resident_authorize(calls):
    async def authorize(config_path, *, project_ref, wait_seconds, device, device_presenter):
        calls.append({"project": project_ref, "device": device})
        device_presenter(PROMPT)
        await asyncio.sleep(0.01)
        return {"profile": "resident-p1", "access_id": "aut-res"}
    return authorize


def test_a_resident_join_makes_the_resident_card_and_completes_with_its_host(caplog):
    board, calls = Board(), []
    with caplog.at_level("INFO"):
        result = asyncio.run(join.authorize_with_join(
            "/nowhere/relay.json", join_id=JOIN_ID, machine_label="studio-mac", report=board.report,
            complete=board.complete, authorize=_resident_authorize(calls), os_user="builder", out=io.StringIO(),
            kind="resident", project_ref="work:project:p1", host_id="host-0a1b2c"))
    assert calls == [{"project": "work:project:p1", "device": True}]
    assert board.completes == [{"join_id": JOIN_ID, "host_id": "host-0a1b2c"}]
    assert result["joined"] is True and result["kind"] == "resident"
    assert "outcome=joined" in caplog.text and "kind=resident" in caplog.text and JOIN_ID not in caplog.text


@pytest.mark.parametrize("kwargs,code", [
    ({"kind": "resident", "project_ref": "", "host_id": "h1"}, "work_join_resident_incomplete"),
    ({"kind": "resident", "project_ref": "work:project:p1", "host_id": " "}, "work_join_resident_incomplete"),
    ({"kind": "coordinator"}, "work_join_kind_invalid"),
    ({"kind": "worker", "profile_name": ""}, "work_join_profile_missing"),
])
def test_an_incomplete_join_is_refused_before_any_approval(kwargs, code, caplog):
    board, calls = Board(), []
    params = {"profile_name": "p1", **kwargs}
    with caplog.at_level("INFO"), pytest.raises(DomainError) as refused:
        asyncio.run(join.authorize_with_join(
            "/nowhere/relay.json", join_id=JOIN_ID, machine_label="m", report=board.report, complete=board.complete,
            authorize=_authorize(calls=calls), out=io.StringIO(), os_user="u", **params))
    assert refused.value.code == code and calls == [] and board.reports == []
    assert f"code={code}" in caplog.text


def test_a_resident_join_uses_the_resident_authorization_by_default(monkeypatch):
    from project_board.client import authorization
    calls = []
    monkeypatch.setattr(authorization, "authorize_resident_profile", _resident_authorize(calls))
    board = Board()
    asyncio.run(join.authorize_with_join(
        "/nowhere/relay.json", join_id=JOIN_ID, machine_label="m", report=board.report, complete=board.complete,
        out=io.StringIO(), os_user="u", kind="resident", project_ref="work:project:p1", host_id="h1"))
    assert calls == [{"project": "work:project:p1", "device": True}]


def test_the_attach_wait_runs_between_approval_and_complete(caplog):
    board, order = Board(), []

    async def attached():
        order.append(("attach", len(board.reports), len(board.completes)))

    _run(board, before_complete=attached)
    assert order == [("attach", 1, 0)] and board.completes == [{"join_id": JOIN_ID}]

    failing = Board()

    async def never():
        raise DomainError("work_join_attach_timeout", "This agent did not connect in time.", status=504)

    with caplog.at_level("INFO"), pytest.raises(DomainError) as stopped:
        _run(failing, before_complete=never)
    assert stopped.value.code == "work_join_attach_timeout" and failing.completes == []
    assert "outcome=failed code=work_join_attach_timeout" in caplog.text and "step=attach" in caplog.text


def test_add_a_machine_on_a_removed_machine_that_still_holds_its_card_asks_for_a_new_approval():
    # W1174 walk on 1956: the board removed the machine, so the held Card is replaced by a new approval.
    board, calls = Board(), []
    refusals = [DomainError("work_machine_removed", "This machine was removed from the board.", status=409)]
    complete_on_board = board.complete

    async def complete(payload):
        if not payload["join_id"] and refusals:
            raise refusals.pop()
        await complete_on_board(payload)

    async def authorize(config_path, *, wait_seconds, device, device_presenter, replace_card=False):
        calls.append(replace_card)
        if replace_card:
            device_presenter(PROMPT)
            await asyncio.sleep(0.01)
            return {"action": "authorized", "profile": "problem-board-machine-x"}
        return {"action": "already_authorized", "profile": "problem-board-machine-x"}

    result = asyncio.run(join.authorize_with_join(
        "/nowhere/relay.json", join_id=JOIN_ID, machine_label="studio-mac", report=board.report,
        complete=complete, authorize=authorize, os_user="builder", out=io.StringIO(), kind="machine"))
    assert calls == [False, True] and result["joined"] is True
    assert [r["user_code"] for r in board.reports] == ["ABCD-1234"] and board.completes == [{"join_id": JOIN_ID}]


@pytest.mark.parametrize("answer", [None, DomainError("work_machine_host_taken", "Taken.", status=409)])
def test_a_held_machine_card_the_board_did_not_refuse_as_removed_is_kept(answer):
    # claude-e-main: on a shared OS account, another person's line must never revoke a working Card.
    board, calls = Board(), []

    async def complete(payload):
        board.completes.append(dict(payload))
        if answer is not None:
            raise answer

    async def authorize(config_path, *, wait_seconds, device, device_presenter, replace_card=False):
        calls.append(replace_card)
        return {"action": "already_authorized", "profile": "problem-board-machine-x"}

    with pytest.raises(DomainError) as refused:
        asyncio.run(join.authorize_with_join(
            "/nowhere/relay.json", join_id=JOIN_ID, machine_label="studio-mac", report=board.report,
            complete=complete, authorize=authorize, os_user="builder", out=io.StringIO(), kind="machine"))
    assert refused.value.code == "work_join_not_prompted" and calls == [False]
    assert board.completes == [{"join_id": ""}], "the probe closes nothing"


def test_a_reused_card_for_an_agent_is_still_not_a_join():
    board = Board()
    with pytest.raises(DomainError) as refused:
        _run(board, authorize=_authorize(prompt=None))
    assert refused.value.code == "work_join_not_prompted"
