"""W2585: the project host reads the launch consents in force for the people it names; nobody else can."""

from __future__ import annotations

import asyncio
import sys
from pathlib import Path
from types import SimpleNamespace

import pytest

from kdcube_ai_app.apps.chat.sdk.runtime.dynamic_module_loader import load_dynamic_module_for_path

BUNDLE_ROOT = Path(__file__).resolve().parents[1]
_name, _entrypoint = load_dynamic_module_for_path(BUNDLE_ROOT / "entrypoint.py")
service = sys.modules[_entrypoint.agent_launch_pool.__module__]

BOARD, PROJECT = "problem-board@1-0", "work:project:one"
SCOPE = {"machines": ["studio"], "accounts": [{"runtime": "codex", "account": "ana@example.test"}],
         "actions": ["run"], "capacity": 2, "expires_at": None}


@pytest.fixture
def read(monkeypatch):
    asked = []

    class Store:
        async def read_live(self, *, project_ref, owner_subjects):
            asked.append((project_ref, owner_subjects))
            return {"ana": {"grant_id": "g1", "version": "2026.12.22.1900.0001", "scope": SCOPE}}

    monkeypatch.setattr(service, "launch_consent_store", lambda *_: Store())
    monkeypatch.setattr(service, "project_membership_config", lambda _: SimpleNamespace(provider_bundle_id=BOARD))

    def call(data, *, caller=BOARD, pool=object()):
        monkeypatch.setattr(service, "current_peer_caller_bundle_id", lambda: caller)
        return asyncio.run(service.agent_launch_pool(SimpleNamespace(pg_pool=pool), data, tenant_project=("t", "p")))

    call.asked = asked
    return call


def test_the_host_reads_each_live_consent_with_its_accounts(read):
    answer = read({"project_ref": PROJECT, "owner_subjects": ["ana", "ben"]})
    assert answer == {"ok": True, "consents": [
        {"owner_subject": "ana", "grant_id": "g1", "grant_version": "2026.12.22.1900.0001",
         "may_rotate_shared": True, **SCOPE}]}
    assert read.asked == [(PROJECT, ["ana", "ben"])]


def test_the_host_is_told_of_no_permission_that_cannot_be_kept_here(read, monkeypatch):
    monkeypatch.setattr(service, "card_succession_store", None)
    [consent] = read({"project_ref": PROJECT, "owner_subjects": ["ana"]})["consents"]
    assert "may_rotate_shared" not in consent


@pytest.mark.parametrize("caller", ["", None, "another-app@1-0"])
def test_nobody_but_the_project_host_reads_them(read, caller):
    answer = read({"project_ref": PROJECT, "owner_subjects": ["ana"]}, caller=caller)
    assert (answer["error"], answer["status"]) == ("agent_launch_consent_project_host_required", 403)
    assert read.asked == []


@pytest.mark.parametrize("data", [
    {}, {"project_ref": "one", "owner_subjects": ["ana"]}, {"project_ref": PROJECT, "owner_subjects": "ana"},
    {"project_ref": PROJECT, "owner_subjects": [""]}, {"project_ref": PROJECT, "owner_subjects": ["a"] * 201},
])
def test_a_malformed_read_is_refused(read, data):
    assert read(data)["error"] == "agent_launch_consent_request_invalid"
    assert read.asked == []


def test_no_database_says_so_and_nobody_named_reads_nothing(read):
    assert read({"project_ref": PROJECT, "owner_subjects": ["ana"]}, pool=None)["status"] == 503
    assert read({"project_ref": PROJECT, "owner_subjects": []}) == {"ok": True, "consents": []}
    assert read.asked == []
