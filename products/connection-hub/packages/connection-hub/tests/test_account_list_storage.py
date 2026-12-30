"""A person's account list survives a storage read that fails, and two connections made at the same moment."""

from __future__ import annotations

import asyncio

import pytest

from connection_hub.delegated_to_kdcube import store as store_module
from connection_hub.delegated_to_kdcube.models import ConnectedAccount
from connection_hub.delegated_to_kdcube.store import AccountLockUnavailable, DelegatedToKdcubeStore
from test_account_store import _MemoryUserConfiguration
from test_account_incarnation import _AccountLocks

INDEX = store_module.ACCOUNT_INDEX_KEY


class _Backend(_MemoryUserConfiguration):
    """The ordinary read answers "nothing" when storage fails, as the host's does; the strict one raises."""

    def __init__(self):
        super().__init__()
        self.failing, self.pause = "", 0.0

    def _fails(self, key):
        return bool(self.failing) and key.startswith(self.failing)

    async def get_user_prop(self, key, **kwargs):
        value = kwargs.get("default") if self._fails(key) else await super().get_user_prop(key, **kwargs)
        await asyncio.sleep(self.pause)
        return value

    async def get_user_prop_strict(self, key, **kwargs):
        if self._fails(key):
            raise ConnectionError("synthetic storage detail")
        value = await super().get_user_prop(key, **kwargs)
        await asyncio.sleep(self.pause)
        return value


def _store(backend, locks=None):
    return DelegatedToKdcubeStore(user_id="person", backend=backend, account_lock=locks or _AccountLocks())


def _account(name, provider="google"):
    return ConnectedAccount(account_id=name, provider_id=provider, claims=("mail.read",), credential_id=f"cred_{name}")


async def _names(store):
    return sorted(item.account_id for item in await store.list_accounts())


@pytest.mark.asyncio
async def test_a_failed_read_while_connecting_keeps_the_list_and_stores_nothing():
    backend = _Backend()
    store = _store(backend)
    await store.upsert_account(_account("one"))
    await store.upsert_account(_account("two"))
    backend.failing = INDEX
    with pytest.raises(AccountLockUnavailable, match="account_storage_unavailable") as raised:
        await store.upsert_account(_account("three"))
    assert "synthetic" not in str(raised.value)
    backend.failing = ""
    assert await _names(store) == ["one", "two"]
    assert await store.get_account("three") is None
    await store.upsert_account(_account("three"))
    assert await _names(store) == ["one", "three", "two"]


@pytest.mark.asyncio
@pytest.mark.parametrize("failing", [INDEX, store_module.ACCOUNT_KEY_PREFIX])
async def test_a_failed_read_while_disconnecting_changes_nothing(failing):
    backend = _Backend()
    store = _store(backend)
    await store.upsert_account(_account("one"))
    await store.upsert_account(_account("two"))
    backend.failing = failing
    with pytest.raises(AccountLockUnavailable):
        await store.disconnect_account("one")
    backend.failing = ""
    assert await _names(store) == ["one", "two"]
    assert await store.disconnect_account("one") is True
    assert await _names(store) == ["two"]


@pytest.mark.asyncio
async def test_a_failed_read_never_pins_a_decided_removal_as_already_gone():
    backend = _Backend()
    store = _store(backend)
    kept = await store.upsert_account(_account("one"))
    await store.hold_incarnation_for_delete("one", kept.incarnation, pin="p1")
    backend.failing = store_module.ACCOUNT_KEY_PREFIX
    with pytest.raises(AccountLockUnavailable):
        await store.disconnect_incarnation("one", kept.incarnation, pin="p1")
    backend.failing = ""
    assert await store.disconnect_incarnation("one", kept.incarnation, pin="p1") == "disconnected"
    assert await _names(store) == []


@pytest.mark.asyncio
async def test_a_repeated_removal_takes_away_the_hold_a_failed_read_left():
    backend = _Backend()
    store = _store(backend)
    kept = await store.upsert_account(_account("one"))
    await store.hold_incarnation_for_delete("one", kept.incarnation, pin="p1")
    backend.failing = store_module.ACCOUNT_DELETE_HOLD_PREFIX
    with pytest.raises(AccountLockUnavailable):
        await store.disconnect_incarnation("one", kept.incarnation, pin="p1")
    backend.failing = ""
    assert await store.disconnect_incarnation("one", kept.incarnation, pin="p1") == "disconnected"
    await store.upsert_account(_account("one"))
    assert await _names(store) == ["one"]


@pytest.mark.asyncio
async def test_accounts_connected_and_removed_at_the_same_moment_all_count():
    backend, locks = _Backend(), _AccountLocks()
    await _store(backend, locks).upsert_account(_account("old"))
    backend.pause = 0.01
    # Each call has its own store, as each request has; only the lock is shared.
    await asyncio.wait_for(asyncio.gather(
        _store(backend, locks).upsert_account(_account("google_1")),
        _store(backend, locks).upsert_account(_account("mailbox_1", provider="mailbox")),
        _store(backend, locks).upsert_account(_account("slack_1", provider="slack")),
        _store(backend, locks).disconnect_account("old"),
    ), 5)
    assert await _names(_store(backend, locks)) == ["google_1", "mailbox_1", "slack_1"]


@pytest.mark.asyncio
async def test_a_backend_without_the_strict_read_works_as_before():
    store = _store(_MemoryUserConfiguration())
    await store.upsert_account(_account("one"))
    await store.upsert_account(_account("two"))
    assert await store.disconnect_account("one") is True
    assert await _names(store) == ["two"]
