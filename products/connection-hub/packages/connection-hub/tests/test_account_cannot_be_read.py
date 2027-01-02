# SPDX-License-Identifier: MIT
# Copyright (c) 2026 Elena Viter

"""A sign-in that can't be read is never taken for a missing one: nobody is asked to connect again, nothing is changed."""

from __future__ import annotations

import time
from types import SimpleNamespace

import pytest

from connection_hub.delegated_to_kdcube import operations as operations_module
from connection_hub.delegated_to_kdcube.broker import DelegatedToKdcubeBroker
from connection_hub.delegated_to_kdcube.models import USER_ACTIONABLE_REASONS
from connection_hub.delegated_to_kdcube.operations import DelegatedToKdcubeOperations
from connection_hub.delegated_to_kdcube.preflight import connected_account_consent_payload
from connection_hub.delegated_to_kdcube.providers.github import GitHubAppAdapter
from connection_hub.delegated_to_kdcube.refresh_lock import LocalRefreshLock
from connection_hub.delegated_to_kdcube.store import CredentialUnreadable, DelegatedToKdcubeStore
from test_account_incarnation import _AccountLocks
from test_github_app_provider import CLAIM, _config, _connected, _expired, _MemoryBackend, _patch_refresh, \
    _RotatingGitHub, _secret

CODE = "temporarily_unavailable"
SAID = "This account can't be read just now. Try again in a moment."


class _Refused(Exception):
    retryable = False


PASSES, REFUSED = ConnectionError("synthetic storage detail"), _Refused("synthetic storage detail")
EITHER = pytest.mark.parametrize("failure, retryable", [(PASSES, True), (REFUSED, False)], ids=["passes", "refused"])


class _Backend(_MemoryBackend):
    """Has the strict read. ``failures`` are raised by the next strict reads, one each; None lets one through."""

    def __init__(self):
        super().__init__()
        self.failures = []

    async def get_secret_strict(self, key, **kwargs):
        failure = self.failures.pop(0) if self.failures else None
        if failure is not None:
            raise failure
        return await self.get_secret(key, **kwargs)


async def _world(credential=None):
    backend = _Backend()
    store = DelegatedToKdcubeStore(user_id="person-1", backend=backend, account_lock=_AccountLocks())
    account_id = await _connected(store, credential or {"access_token": "ghu_1", "expires_at": int(time.time()) + 28800})
    lock = LocalRefreshLock()
    return SimpleNamespace(
        backend=backend, store=store, account_id=account_id, lock=lock,
        ops=DelegatedToKdcubeOperations(config=_config(), store=store),
        broker=DelegatedToKdcubeBroker(config=_config(), store=store, client_secret_resolver=_secret, refresh_lock=lock))


async def _ask(world):
    return await world.broker.ensure_claim(provider_id="github", claim=CLAIM, connector_app_id="app", account_id=world.account_id)


def _kept(world):
    return dict(world.backend.props), dict(world.backend.secrets)


def _is_ours(verdict, retryable):
    said = verdict.to_dict()
    assert not verdict.ok and not verdict.consent_required and CODE not in USER_ACTIONABLE_REASONS
    assert (said["error"], said["message"], said["retryable"], said["retry_hint"]) == (CODE, SAID, retryable, False)


@pytest.mark.asyncio
@EITHER
async def test_the_store_raises_its_own_error_without_the_storages_words(caplog, failure, retryable):
    world = await _world()
    account = await world.store.get_account(world.account_id)
    world.backend.failures = [failure]
    with pytest.raises(CredentialUnreadable) as caught:
        await world.store.get_credential(account.credential_id)
    assert caught.value.retryable is retryable and "synthetic" not in str(caught.value) + caplog.text
    assert ("a fault of the deployment" in caplog.text) is not retryable
    world.backend.secrets.clear()
    assert await world.store.get_credential(account.credential_id) == {}, "nothing stored is still an empty answer"


@pytest.mark.asyncio
@EITHER
async def test_a_claim_says_try_again_and_changes_nothing(failure, retryable):
    world = await _world()
    before = _kept(world)
    world.backend.failures = [failure]
    _is_ours(await _ask(world), retryable)
    assert _kept(world) == before
    assert (await _ask(world)).ok
    world.backend.secrets.clear()
    missing = await _ask(world)
    assert missing.error == "reconnect_required" and missing.consent_required and "retryable" not in missing.to_dict()


@pytest.mark.asyncio
@EITHER
async def test_a_failed_read_inside_a_renewal_uses_no_token(monkeypatch, failure, retryable):
    github = _RotatingGitHub("ghr_0")
    _patch_refresh(monkeypatch, github)
    world = await _world(_expired())
    before = _kept(world)
    world.backend.failures = [None, failure]
    _is_ours(await _ask(world), retryable)
    assert github.calls == 0 and _kept(world) == before
    assert (await _ask(world)).ok and github.calls == 1


@pytest.mark.asyncio
@EITHER
async def test_the_list_of_accounts_asks_for_no_new_sign_in(failure, retryable):
    world = await _world()
    world.backend.failures = [failure]
    shown = (await world.ops.catalog())["accounts"][0]
    assert shown["credential_status"] == CODE and shown["reconnect_required"] is False and shown["credential_message"] == SAID
    assert (await world.ops.catalog())["accounts"][0]["credential_status"] not in (CODE, "missing")
    world.backend.secrets.clear()
    assert (await world.ops.catalog())["accounts"][0]["credential_status"] == "missing"


async def _sign_in_again(monkeypatch, world, *, named=False, exchanged=None):
    async def state(*_, **__):
        return {"user_id": "person-1", "provider_id": "github", "connector_app_id": "app", "claims": [CLAIM],
                **({"account_id": world.account_id} if named else {})}

    async def exchange(self, **_):
        if exchanged is not None:
            exchanged.append("ghu_2")
        return {"access_token": "ghu_2"}

    async def profile(self, **_):
        return {"external_subject": "1001", "display_name": "person"}

    monkeypatch.setattr(operations_module, "consume_oauth_state", state)
    monkeypatch.setattr(GitHubAppAdapter, "exchange_code", exchange)
    monkeypatch.setattr(GitHubAppAdapter, "fetch_profile", profile)
    return await world.ops.complete_oauth(
        code="code", state="state", callback_url="https://example.com/callback", state_store=None, state_secret="s",
        client_secret_resolver=_secret, signed_in_user_id="person-1", refresh_lock=world.lock)


@pytest.mark.asyncio
@EITHER
async def test_a_new_sign_in_is_not_written_over_one_that_cannot_be_read(monkeypatch, failure, retryable):
    world = await _world()
    ended = []

    async def end(self, account, credential, **_):
        ended.append(credential.get("access_token"))
        return True

    monkeypatch.setattr(DelegatedToKdcubeOperations, "_end_access", end)
    before = _kept(world)
    world.backend.failures = [failure]
    with pytest.raises(CredentialUnreadable) as caught:
        await _sign_in_again(monkeypatch, world)
    assert caught.value.approved_at_provider and caught.value.retryable is retryable
    assert _kept(world) == before and ended == []
    # Is the account named already, the failure is met before the provider is asked; a later one is still met.
    for failures, asked in (([failure], []), ([None, failure], ["ghu_2"])):
        world.backend.failures, exchanged = failures, []
        with pytest.raises(CredentialUnreadable) as caught:
            await _sign_in_again(monkeypatch, world, named=True, exchanged=exchanged)
        assert exchanged == asked and caught.value.approved_at_provider is bool(asked)
        assert _kept(world) == before and ended == []
    assert (await _sign_in_again(monkeypatch, world))["ok"] and ended == ["ghu_1"]


@pytest.mark.asyncio
@EITHER
async def test_a_disconnect_waits_for_a_passing_failure_and_not_for_a_refusal(failure, retryable):
    world = await _world()
    account = await world.store.get_account(world.account_id)

    async def remove():
        return await world.ops.disconnect(account_id=world.account_id)

    world.backend.failures = [failure]
    result = await world.ops.disconnect_ending_access(
        account, remove=remove, client_secret_resolver=_secret, refresh_lock=world.lock)
    still_there = await world.store.get_account(world.account_id) is not None
    if retryable:
        assert result == world.ops.disconnect_not_now() and still_there
    else:
        assert result["removed"] and not still_there
        assert result["provider_access"] == "not_confirmed" and result["provider_settings_url"]


def _payload(*failures):
    return connected_account_consent_payload(
        tenant="t", project="p", connection_hub_bundle_id="connection-hub@1-0",
        missing=[{"ok": False, "tool_name": "one", "failures": list(failures)}])


def test_a_tools_answer_has_no_consent_and_a_question_for_the_person_goes_first():
    ours = {"provider_id": "github", "claim": CLAIM, "error": CODE, "message": SAID, "retryable": True}
    answer = _payload(ours)
    assert answer["error"] == {"code": CODE, "message": SAID, "retryable": True} and "consent" not in answer
    assert _payload(ours, {**ours, "retryable": False})["error"]["retryable"] is False
    asked = _payload(ours, {"provider_id": "google", "claim": "docs", "error": "connect_required", "retry_hint": True})
    assert asked["consent"]["reason"] == "connect_required" and asked["consent"]["provider_id"] == "google"


def test_a_consent_names_only_what_the_person_can_allow():
    """One account of one provider: reading mail can't be told just now, writing files was never allowed."""
    google = {"provider_id": "google", "connector_app_id": "app", "account_id": "acc-1"}
    missing = [
        {"ok": False, "tool_name": "mail.read", "failures": [
            {**google, "claim": "gmail:read", "error": CODE, "message": SAID, "retryable": True}]},
        {"ok": False, "tool_name": "files.save", "failures": [
            {**google, "claim": "drive:write", "error": "claim_upgrade_required", "retry_hint": True},
            {**google, "claim": "drive:read", "error": CODE, "message": SAID, "retryable": True}]},
    ]
    answer = connected_account_consent_payload(
        tenant="t", project="p", connection_hub_bundle_id="connection-hub@1-0", missing=missing)
    consent = answer["consent"]
    assert (consent["reason"], consent["claims"], consent["tools"]) == ("claim_upgrade_required", ["drive:write"], ["files.save"])
    assert "gmail" not in consent["url"] and "gmail" not in answer["error"]["message"] and "drive:read" not in consent["url"]
    assert answer["missing"] == missing and answer["tools"] == ["mail.read", "files.save"]


@pytest.mark.asyncio
@EITHER
async def test_an_agent_that_asks_for_its_owners_github_key_hears_the_same(failure, retryable):
    from test_project_github_key import AGENT, PERSON, PROJECT_REF, _allow, _issuer, _key, _ready_owner

    access, old = await _ready_owner()
    store = DelegatedToKdcubeStore(user_id=old.user_id, backend=_Backend())
    store._backend.props, store._backend.secrets = old._backend.props, old._backend.secrets
    issuer = _issuer(access, store, _allow(), audit := [])
    store._backend.failures = [failure]
    answer = await issuer.issue(grantor_subject=PERSON, access_id=AGENT, project_ref=PROJECT_REF,
                                repository="example-org/app-ecosystem")
    assert (answer["error"], answer["status"], answer["retryable"]) == ("github_temporarily_unavailable", 503, retryable)
    assert audit[-1]["outcome"] == "refused"
    store._backend.failures = [failure]
    state = await _key(access, store).status(project_ref=PROJECT_REF, request_id="r")
    assert state["connection_state"] == "connected" and state["reason"] == CODE and state["retryable"] is retryable
