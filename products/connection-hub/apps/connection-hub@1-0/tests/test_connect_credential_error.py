"""A key a person typed stands in no log and in no answer, also when an error carries it."""

from __future__ import annotations

import asyncio
import json
import logging
from pathlib import Path
from types import SimpleNamespace

import pytest

from kdcube_ai_app.apps.chat.sdk.runtime.dynamic_module_loader import load_dynamic_module_for_path

KEY = "made-up-key-7f3a"


FAILED = "The connection could not be completed. Start the connection again."


@pytest.mark.parametrize("error, answer", [
    (ValueError("connector app is required"), {"error": "invalid_delegated_to_kdcube_request", "message": "connector app is required"}),
    (json.JSONDecodeError(f"bad {KEY}", KEY, 0), {"error": "invalid_delegated_to_kdcube_request", "message": FAILED}),
    (OSError(f"no room for {KEY}"), {"error": "account_connect_failed", "status": 503, "retryable": True, "message": FAILED}),
])
def test_the_kind_is_logged_and_only_our_own_sentence_is_answered(monkeypatch, caplog, error, answer):
    _name, module = load_dynamic_module_for_path(Path(__file__).resolve().parents[1] / "entrypoint.py")

    async def connect(_payload):
        raise error from RuntimeError(KEY)
    monkeypatch.setattr(module, "_platform_user_id", lambda *_args, **_more: "ana")
    monkeypatch.setattr(module, "_delegated_to_kdcube_operations", lambda *_args: SimpleNamespace(
        connect_credential=connect, config=SimpleNamespace(enabled=False)))
    entry = next(value for value in vars(module).values()
                 if isinstance(value, type) and hasattr(value, "delegated_to_kdcube_connect_credential"))
    with caplog.at_level(logging.DEBUG):
        done = asyncio.run(entry.delegated_to_kdcube_connect_credential(SimpleNamespace(), data={"credential": {"token": KEY}}))
    assert done == {"ok": False, **answer}
    assert f"connect credential failed: {type(error).__name__} at test_connect_credential_error.py:" in caplog.text
    assert KEY not in caplog.text and KEY not in str(done)


def test_a_refused_password_is_never_saved(monkeypatch, caplog):
    _name, module = load_dynamic_module_for_path(Path(__file__).resolve().parents[1] / "entrypoint.py")
    saved = []

    async def connect(payload):
        saved.append(payload)
        return {"ok": True}

    async def check(owner, provider, payload):
        assert (owner, provider) == ("ana", "the provider")
        if payload["app_password"] == KEY:
            raise module.other_mailbox.MailboxRefused("mailbox_password_refused")
    config = SimpleNamespace(enabled=True, provider=lambda _id: "the provider")
    monkeypatch.setattr(module, "_platform_user_id", lambda *_args, **_more: "ana")
    monkeypatch.setattr(module, "_other_mailboxes", lambda _entry: SimpleNamespace(check=check))
    monkeypatch.setattr(module, "_delegated_to_kdcube_operations", lambda *_args: SimpleNamespace(
        connect_credential=connect, config=config))
    entry = next(value for value in vars(module).values()
                 if isinstance(value, type) and hasattr(value, "delegated_to_kdcube_connect_credential"))

    def press(password):
        return asyncio.run(entry.delegated_to_kdcube_connect_credential(
            SimpleNamespace(), data={"provider_id": "icloud_mail", "app_password": password}))
    with caplog.at_level(logging.DEBUG):
        refused = press(KEY)
        assert refused.pop("message").startswith("The mail server didn't take this address and password.")
        assert refused == {"ok": False, "error": "mailbox_password_refused", "status": 409}
    assert not saved and KEY not in caplog.text
    assert press("the right one") == {"ok": True} and len(saved) == 1
