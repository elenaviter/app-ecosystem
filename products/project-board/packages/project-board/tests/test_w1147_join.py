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
