"""The page of a person's accounts reads from this answer which project names each of them in its settings."""
from __future__ import annotations

from types import SimpleNamespace

import pytest

import test_issuer_read_entrypoint as beside


@pytest.mark.asyncio
async def test_each_account_has_its_names_and_what_cant_be_read_is_not_empty(monkeypatch):
    m = beside.module()
    async def named(*, grantor_subject):
        assert grantor_subject == "ana"
        return [("work:project:garden", "google", "google_ana")]
    async def away(**_):
        raise OSError("away")
    async def service(_entrypoint, _request):
        return SimpleNamespace(accounts_in_settings=reads)
    monkeypatch.setattr(m, "_automation_access_service", service)
    reads = named
    assert await m._accounts_in_settings(None, None, "ana") == [
        {"project_ref": "work:project:garden", "provider_id": "google", "account_id": "google_ana"}]
    reads = away
    assert await m._accounts_in_settings(None, None, "ana") is None
