"""A storage read that fails or comes back empty marks nothing on the account and never costs a renewed sign-in."""

from __future__ import annotations

import asyncio
import time

import pytest

from connection_hub.delegated_to_kdcube import broker as broker_module
from connection_hub.delegated_to_kdcube.broker import DelegatedToKdcubeBroker
from connection_hub.delegated_to_kdcube.operations import DelegatedToKdcubeOperations
from connection_hub.delegated_to_kdcube.refresh_lock import REFRESH_LOCK_TTL_SECONDS, LocalRefreshLock
from connection_hub.delegated_to_kdcube.store import ACCOUNT_KEY_PREFIX, AccountStorageUnavailable, \
    DelegatedToKdcubeStore
from test_github_app_provider import CLAIM, _MemoryBackend, _RotatingGitHub, _config, _connected, _expired, \
    _patch_refresh, _secret
from test_account_incarnation import _AccountLocks


class _Store(DelegatedToKdcubeStore):
    """``empty`` names which of the next credential reads come back empty (1 is the next one)."""

    empty: tuple[int, ...] = ()
    reads = 0

    async def get_credential(self, credential_id):
        self.reads += 1
        return {} if self.reads in self.empty else await super().get_credential(credential_id)


async def _built(credential, secret=_secret):
    store = _Store(user_id="person-1", backend=_MemoryBackend(), account_lock=_AccountLocks())
    account_id = await _connected(store, credential)
    store.reads = 0
    return store, account_id, DelegatedToKdcubeBroker(config=_config(), store=store, client_secret_resolver=secret,
                                                      refresh_lock=LocalRefreshLock())


async def _issue(broker, account_id):
    return await broker.ensure_claim(provider_id="github", claim=CLAIM, connector_app_id="app", account_id=account_id)


async def _state(store, account_id):
    account = await store.get_account(account_id)
    return account.status, (account.metadata or {}).get("credential_status"), (account.metadata or {}).get("last_error")


@pytest.mark.asyncio
async def test_an_empty_read_marks_nothing_and_the_next_call_works():
    store, account_id, broker = await _built({"access_token": "ghu_lasting"})
    before = await _state(store, account_id)
    store.empty = (1,)
    assert not (await _issue(broker, account_id)).ok
    assert await _state(store, account_id) == before
    assert (await _issue(broker, account_id)).ok


@pytest.mark.asyncio
async def test_an_empty_read_inside_a_renewal_ends_it_without_using_the_old_token(monkeypatch):
    github = _RotatingGitHub("ghr_0")
    _patch_refresh(monkeypatch, github)
    store, account_id, broker = await _built(_expired())
    before = await _state(store, account_id)
    store.empty = (2,)
    assert not (await _issue(broker, account_id)).ok
    assert github.calls == 0
    assert await _state(store, account_id) == before
    assert (await _issue(broker, account_id)).ok


@pytest.mark.asyncio
async def test_a_client_secret_that_reads_empty_marks_nothing(monkeypatch):
    github = _RotatingGitHub("ghr_0")
    _patch_refresh(monkeypatch, github)
    store, account_id, broker = await _built(_expired(), secret=lambda **_: "")
    before = await _state(store, account_id)
    assert not (await _issue(broker, account_id)).ok
    assert github.calls == 0 and await _state(store, account_id) == before


@pytest.mark.asyncio
async def test_a_mark_left_by_an_earlier_empty_read_is_not_shown_once_the_sign_in_reads_again():
    store, account_id, _ = await _built({"access_token": "ghu_lasting", "expires_at": int(time.time()) + 28800})
    account = await store.get_account(account_id)
    await store.set_account_status(account_id, account.status, credential_status="missing", last_error="x")
    shown = (await DelegatedToKdcubeOperations(config=_config(), store=store).catalog())["accounts"][0]
    assert shown["credential_status"] != "missing" and not shown["reconnect_required"] and not shown.get("last_error")
    store.empty = (store.reads + 1,)
    shown = (await DelegatedToKdcubeOperations(config=_config(), store=store).catalog())["accounts"][0]
    assert shown["credential_status"] == "missing"


class _FailingAccountReads(_MemoryBackend):
    """Has the strict read; ``failing`` makes the next so many strict reads of an account's record raise."""

    failing = 0

    async def get_user_prop_strict(self, key, **kwargs):
        if self.failing and key.startswith(ACCOUNT_KEY_PREFIX):
            self.failing -= 1
            raise ConnectionError("synthetic storage detail")
        return await self.get_user_prop(key, **kwargs)


async def _failing_reads(monkeypatch, *, legacy=False):
    monkeypatch.setattr(broker_module, "STORE_REFRESHED_PAUSES", (0, 0, 0))
    github = _RotatingGitHub("ghr_0")
    _patch_refresh(monkeypatch, github)
    backend = _FailingAccountReads()
    store = DelegatedToKdcubeStore(user_id="person-1", backend=backend, account_lock=_AccountLocks())
    account_id = await _connected(store, _expired())
    if legacy:
        key = store.account_prop_key(account_id)
        backend.props[key] = {**backend.props[key], "incarnation": ""}
    broker = DelegatedToKdcubeBroker(config=_config(), store=store, client_secret_resolver=_secret,
                                     refresh_lock=LocalRefreshLock())
    return github, backend, store, account_id, broker


async def _expire(store, account_id):
    credential_id = (await store.get_account(account_id)).credential_id
    await store.set_credential(credential_id, {**await store.get_credential(credential_id),
                                               "expires_at": int(time.time()) - 10})


@pytest.mark.asyncio
@pytest.mark.parametrize("legacy", [False, True])
async def test_the_provider_is_not_asked_when_the_account_cannot_be_read_before_a_renewal(monkeypatch, legacy):
    github, backend, store, account_id, broker = await _failing_reads(monkeypatch, legacy=legacy)
    before = await _state(store, account_id)
    backend.failing = 1
    if legacy:  # the first read answers, the one that gives the old record its incarnation fails
        real = store.ensure_incarnation

        async def fails(account):
            backend.failing = 1
            return await real(account)

        backend.failing = 0
        monkeypatch.setattr(store, "ensure_incarnation", fails)
    assert not (await _issue(broker, account_id)).ok
    assert github.calls == 0 and await _state(store, account_id) == before
    monkeypatch.undo()
    _patch_refresh(monkeypatch, github)
    assert (await _issue(broker, account_id)).ok


@pytest.mark.asyncio
async def test_a_renewed_sign_in_is_stored_at_the_second_try_and_used_next(monkeypatch):
    github, backend, store, account_id, broker = await _failing_reads(monkeypatch)
    real = github.refresh

    async def then_fail_twice(self, credential, **kwargs):
        refreshed = await real(self, credential, **kwargs)
        backend.failing = 2
        return refreshed

    from connection_hub.delegated_to_kdcube.providers.github import GitHubAppAdapter
    monkeypatch.setattr(GitHubAppAdapter, "refresh_credential", then_fail_twice)
    assert (await _issue(broker, account_id)).ok
    assert backend.failing == 0
    credential_id = (await store.get_account(account_id)).credential_id
    assert (await store.get_credential(credential_id))["refresh_token"] == "ghr_1"
    await _expire(store, account_id)
    _patch_refresh(monkeypatch, github)
    assert (await _issue(broker, account_id)).ok and github.calls == 2


@pytest.mark.asyncio
async def test_a_renewed_sign_in_that_cannot_be_stored_is_said_and_the_old_one_is_not_used(monkeypatch):
    github, backend, store, account_id, broker = await _failing_reads(monkeypatch)
    real = github.refresh

    async def then_fail(self, credential, **kwargs):
        refreshed = await real(self, credential, **kwargs)
        backend.failing = 99
        return refreshed

    from connection_hub.delegated_to_kdcube.providers.github import GitHubAppAdapter
    monkeypatch.setattr(GitHubAppAdapter, "refresh_credential", then_fail)
    answer = await _issue(broker, account_id)
    assert not answer.ok and backend.failing == 95, "four tries, then an end"


@pytest.mark.asyncio
async def test_a_renewal_lock_that_is_taken_marks_nothing_and_asks_nobody(monkeypatch):
    github, _, store, account_id, broker = await _failing_reads(monkeypatch)
    before = await _state(store, account_id)
    credential_id = (await store.get_account(account_id)).credential_id
    broker.refresh_lock = LocalRefreshLock(wait_seconds=0.01)
    async with broker.refresh_lock.hold(f"person-1:{credential_id}") as held:
        assert held
        assert not (await _issue(broker, account_id)).ok
    assert github.calls == 0 and await _state(store, account_id) == before
    assert (await _issue(broker, account_id)).ok


def test_the_renewals_lock_outlasts_a_slow_answer_and_the_storing():
    assert REFRESH_LOCK_TTL_SECONDS >= 3 * 30 + broker_module.STORE_REFRESHED_SECONDS + 10


@pytest.mark.asyncio
async def test_storing_a_renewed_sign_in_has_a_fixed_end(monkeypatch):
    _, _, _, _, broker = await _failing_reads(monkeypatch)
    monkeypatch.setattr(broker_module, "STORE_REFRESHED_SECONDS", 0.05)

    async def hangs():
        await asyncio.sleep(30)

    with pytest.raises(broker_module._CredentialNotReadable):
        await asyncio.wait_for(broker._store_or_repeat(hangs), 2)


@pytest.mark.asyncio
async def test_the_access_stays_when_the_account_could_not_be_removed():
    _, _, store, account_id, _ = await _failing_reads_plain()
    operations = DelegatedToKdcubeOperations(config=_config(), store=store)
    ended = []

    async def end(*args, **kwargs):
        ended.append(1)
        return True

    operations._end_access = end

    async def remove():
        raise AccountStorageUnavailable("account_storage_unavailable")

    result = await operations.disconnect_ending_access(
        await store.get_account(account_id), remove=remove, client_secret_resolver=_secret,
        refresh_lock=LocalRefreshLock())
    assert result["removed"] is False and result["retryable"] and result["status"] == 503 and not ended
    assert await store.get_account(account_id) is not None


async def _failing_reads_plain():
    backend = _FailingAccountReads()
    store = DelegatedToKdcubeStore(user_id="person-1", backend=backend, account_lock=_AccountLocks())
    return None, backend, store, await _connected(store, _expired()), None
