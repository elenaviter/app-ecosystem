# SPDX-License-Identifier: MIT
"""A disconnect ends the access at the provider too: here first, then the provider, once and briefly."""

from __future__ import annotations

import asyncio
import base64
import json
import logging
from typing import Any

import httpx
import pytest

from connection_hub.delegated_to_kdcube.broker import DelegatedToKdcubeBroker
from connection_hub.delegated_to_kdcube.models import DelegatedToKdcubeConfig
from connection_hub.delegated_to_kdcube.operations import DelegatedToKdcubeOperations
from connection_hub.delegated_to_kdcube.providers import github as github_module
from connection_hub.delegated_to_kdcube.refresh_lock import LocalRefreshLock
from connection_hub.delegated_to_kdcube.store import DelegatedToKdcubeStore
from test_github_app_provider import CLAIM, _config, _connected, _expired, _MemoryBackend, _secret

SETTINGS = "https://github.com/settings/apps/authorizations"


class _GitHub:
    """GitHub's two answers a disconnect needs: end this token, and does it still work."""

    def __init__(self, *live: str, answer: int | Exception | None = None) -> None:
        self.live = set(live)
        self.answer = answer
        self.requests: list[httpx.Request] = []
        self.watch = lambda: None

    def __call__(self, request: httpx.Request) -> httpx.Response:
        self.requests.append(request)
        self.watch()
        if isinstance(self.answer, Exception):
            raise self.answer
        if request.method == "GET" and request.url.path == "/user":
            token = request.headers["authorization"].removeprefix("Bearer ")
            return httpx.Response(200 if token in self.live else 401, json={"id": 1001, "login": "person"})
        assert (request.method, request.url.path) == ("DELETE", "/applications/Iv1.example/token")
        assert base64.b64decode(request.headers["authorization"].removeprefix("Basic ")) == b"Iv1.example:client-secret"
        token = json.loads(request.content)["access_token"]
        if self.answer or token not in self.live:
            return httpx.Response(self.answer or 422)
        self.live.discard(token)
        return httpx.Response(204)

    def deletes(self) -> int:
        return sum(request.method == "DELETE" for request in self.requests)


def _use(monkeypatch: pytest.MonkeyPatch, github: _GitHub) -> list[Any]:
    real, timeouts = httpx.AsyncClient, []

    def client(**kwargs: Any) -> httpx.AsyncClient:
        timeouts.append(kwargs.get("timeout"))
        return real(transport=httpx.MockTransport(github), **kwargs)

    monkeypatch.setattr(github_module.httpx, "AsyncClient", client)
    return timeouts


async def _setup(credential: dict[str, Any] | None = None) -> tuple[Any, Any, Any]:
    store = DelegatedToKdcubeStore(user_id="person-1", backend=_MemoryBackend())
    account_id = await _connected(store, credential or {"access_token": "ghu_live", "refresh_token": "ghr_live"})
    return DelegatedToKdcubeOperations(config=_config(), store=store), store, await store.get_account(account_id)


async def _disconnect(ops: Any, account: Any, *, remove: Any = None, lock: Any = None) -> dict[str, Any]:
    async def _remove() -> dict[str, Any]:
        return await ops.disconnect(account_id=account.account_id)

    return await ops.disconnect_ending_access(
        account, remove=remove or _remove, client_secret_resolver=_secret, refresh_lock=lock or LocalRefreshLock())


@pytest.mark.asyncio
async def test_the_token_ends_at_github_after_the_account_is_gone_here(monkeypatch):
    ops, store, account = await _setup()
    github = _GitHub("ghu_live")
    timeouts = _use(monkeypatch, github)
    gone_first: list[bool] = []
    github.watch = lambda: gone_first.append(not store._backend.secrets)
    assert ops.ends_access(account)
    result = await _disconnect(ops, account)
    assert result == {"ok": True, "removed": True, "account_id": account.account_id, "provider_access": "ended"}
    assert github.live == set() and len(github.requests) == 1 and gone_first == [True]
    assert timeouts == [5.0], "a person waits for it"
    assert await store.get_account(account.account_id) is None


@pytest.mark.asyncio
async def test_a_token_that_had_already_ended_counts_as_ended(monkeypatch):
    ops, _, account = await _setup()
    _use(monkeypatch, _GitHub())
    assert (await _disconnect(ops, account))["provider_access"] == "ended"


@pytest.mark.asyncio
@pytest.mark.parametrize("answer", [500, 401, httpx.ConnectTimeout("no answer for ghu_live"), httpx.ConnectError("down ghu_live")])
async def test_when_github_does_not_confirm_the_account_is_gone_and_the_person_is_told(monkeypatch, caplog, answer):
    caplog.set_level(logging.DEBUG)
    ops, store, account = await _setup()
    github = _GitHub("ghu_live", answer=answer)
    _use(monkeypatch, github)
    result = await _disconnect(ops, account)
    assert result["ok"] is True and result["removed"] is True
    assert result["provider_access"] == "not_confirmed" and result["provider_settings_url"] == SETTINGS
    assert "GitHub did not confirm" in result["message"]
    assert github.deletes() == 1, "asked once, never again"
    assert await store.get_account(account.account_id) is None and not store._backend.secrets
    for secret in ("ghu_live", "ghr_live", "client-secret"):
        assert secret not in str(result) and secret not in caplog.text


@pytest.mark.asyncio
async def test_a_refused_removal_leaves_the_access_as_it_is(monkeypatch):
    ops, _, account = await _setup()
    github = _GitHub("ghu_live")
    _use(monkeypatch, github)

    async def refused() -> dict[str, Any]:
        return {"ok": False, "removed": False, "error": "account_binding_not_pruned"}

    assert await _disconnect(ops, account, remove=refused) == await refused()
    assert github.requests == []


@pytest.mark.asyncio
@pytest.mark.parametrize("fails", [False, True])
async def test_a_removal_left_unfinished_still_ends_the_access(monkeypatch, fails):
    ops, _, account = await _setup()
    github = _GitHub("ghu_live")
    _use(monkeypatch, github)

    async def unfinished() -> dict[str, Any]:
        if fails:
            raise RuntimeError("store outage")
        return {"ok": False, "removed": False, "error": "card_transaction_pending"}

    if fails:
        with pytest.raises(RuntimeError, match="store outage"):
            await _disconnect(ops, account, remove=unfinished)
    else:
        assert (await _disconnect(ops, account, remove=unfinished))["error"] == "card_transaction_pending"
    assert github.live == set()


@pytest.mark.asyncio
async def test_a_refresh_under_way_finishes_first_and_its_new_token_is_the_one_that_ends(monkeypatch):
    ops, store, account = await _setup(_expired())
    github = _GitHub("ghu_new")
    _use(monkeypatch, github)
    refreshing = asyncio.Event()

    async def refresh(self: Any, credential: dict[str, Any], **_: Any) -> dict[str, Any]:
        refreshing.set()
        await asyncio.sleep(0.02)
        return {**credential, "access_token": "ghu_new", "refresh_token": "ghr_new", "expires_at": 9999999999}

    monkeypatch.setattr(github_module.GitHubAppAdapter, "refresh_credential", refresh)
    lock = LocalRefreshLock()
    broker = DelegatedToKdcubeBroker(config=_config(), store=store, client_secret_resolver=_secret, refresh_lock=lock)
    issue = asyncio.create_task(broker.ensure_claim(
        provider_id="github", claim=CLAIM, connector_app_id="app", account_id=account.account_id))
    await refreshing.wait()
    result = await _disconnect(ops, account, lock=lock)
    await issue
    assert result["provider_access"] == "ended" and github.live == set()


async def _connect_again(monkeypatch: pytest.MonkeyPatch, ops: Any, *, lock: LocalRefreshLock) -> dict[str, Any]:
    from connection_hub.delegated_to_kdcube import operations as operations_module

    async def state(*_: Any, **__: Any) -> dict[str, Any]:
        return {"user_id": "person-1", "provider_id": "github", "connector_app_id": "app", "claims": [CLAIM]}

    async def exchange(self: Any, **_: Any) -> dict[str, Any]:
        return {"access_token": "ghu_again", "refresh_token": "ghr_again"}

    monkeypatch.setattr(operations_module, "consume_oauth_state", state)
    monkeypatch.setattr(github_module.GitHubAppAdapter, "exchange_code", exchange)
    return await ops.complete_oauth(code="code", state="state", callback_url="https://example.com/callback",
                                    state_store=None, state_secret="state-secret", client_secret_resolver=_secret,
                                    refresh_lock=lock)


@pytest.mark.asyncio
async def test_connecting_again_ends_the_token_it_replaces(monkeypatch):
    ops, store, account = await _setup()
    github = _GitHub("ghu_live", "ghu_again")
    _use(monkeypatch, github)
    again = await _connect_again(monkeypatch, ops, lock=LocalRefreshLock())
    assert again["account"]["account_id"] == account.account_id
    assert github.live == {"ghu_again"}
    assert (await store.get_credential(account.credential_id))["access_token"] == "ghu_again"


@pytest.mark.asyncio
async def test_connecting_again_during_a_refresh_leaves_only_the_new_connection_working(monkeypatch):
    ops, store, account = await _setup(_expired())
    github = _GitHub("ghu_new", "ghu_again")
    _use(monkeypatch, github)
    refreshing = asyncio.Event()

    async def refresh(self: Any, credential: dict[str, Any], **_: Any) -> dict[str, Any]:
        refreshing.set()
        await asyncio.sleep(0.02)
        return {**credential, "access_token": "ghu_new", "refresh_token": "ghr_new", "expires_at": 9999999999}

    monkeypatch.setattr(github_module.GitHubAppAdapter, "refresh_credential", refresh)
    lock = LocalRefreshLock()
    broker = DelegatedToKdcubeBroker(config=_config(), store=store, client_secret_resolver=_secret, refresh_lock=lock)
    issue = asyncio.create_task(broker.ensure_claim(
        provider_id="github", claim=CLAIM, connector_app_id="app", account_id=account.account_id))
    await refreshing.wait()
    await _connect_again(monkeypatch, ops, lock=lock)
    await issue
    assert github.live == {"ghu_again"}
    assert (await store.get_credential(account.credential_id))["access_token"] == "ghu_again"


@pytest.mark.asyncio
async def test_an_account_whose_provider_is_not_configured_any_more_is_not_told_to_end(monkeypatch):
    ops, _, account = await _setup()
    ops.config = DelegatedToKdcubeConfig(enabled=True, providers={})
    assert not ops.ends_access(account)
