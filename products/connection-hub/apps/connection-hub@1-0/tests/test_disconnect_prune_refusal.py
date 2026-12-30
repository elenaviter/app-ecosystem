"""Real app-handler ordering tests, not mounted or atomicity proof."""
import asyncio
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock

import pytest

from test_issuer_read_entrypoint import entry, module


def authenticated_entry(m):
    return entry(m, authority={"platform_user_id": "actual-human"})


def host(monkeypatch, *, account=SimpleNamespace(provider_id="slack"), prune=None):
    m = module()
    operations = MagicMock()
    operations.store.get_account = AsyncMock(return_value=account)
    operations.ends_access = MagicMock(return_value=False)
    operations.disconnect = AsyncMock(return_value={
        "ok": True, "removed": True, "account_id": "account-1",
    })
    factory = MagicMock(return_value=operations)
    service = MagicMock()
    service.prune_account_from_grants = AsyncMock(return_value=prune)
    # With Card transactions off the transactional disconnect declines (None): the ordered path runs.
    service.disconnect_account_in_transaction = AsyncMock(return_value=None)
    service.account_disconnect_refusal = AsyncMock(return_value=None)
    service_factory = AsyncMock(return_value=service)
    monkeypatch.setattr(m, "_delegated_to_kdcube_operations", factory)
    monkeypatch.setattr(m, "_automation_access_service", service_factory)
    return m, operations, factory, service, service_factory


@pytest.mark.asyncio
@pytest.mark.parametrize("prune", [
    {"ok": False, "pruned": 0, "grants": [], "not_pruned": [], "reason": "grants_unreadable"},
    {"ok": False, "pruned": 1, "grants": ["done"], "not_pruned": ["blocked"]},
    {"ok": True, "pruned": 0, "grants": [], "not_pruned": ["blocked"]},
    {"pruned": 0, "grants": [], "not_pruned": []},  # Old package response is insufficient.
    {"ok": 1, "pruned": 0, "grants": [], "not_pruned": []},
    {"ok": True, "pruned": 0, "grants": []},
    {"ok": True, "pruned": 0, "grants": [], "not_pruned": None},
    {"ok": True, "pruned": -1, "grants": [], "not_pruned": []},
    {"ok": True, "pruned": True, "grants": ["done"], "not_pruned": []},
    {"ok": True, "pruned": 1, "grants": [], "not_pruned": []},
    {"ok": True, "pruned": 2, "grants": ["done", "done"], "not_pruned": []},
    {"ok": True, "pruned": 1, "grants": [""], "not_pruned": []},
    None, [], "unavailable",
])
async def test_failed_partial_or_malformed_pruning_never_disconnects(monkeypatch, prune):
    m, operations, _, service, _ = host(monkeypatch, prune=prune)
    result = await m.ConnectionHubEntrypoint.delegated_to_kdcube_disconnect(
        authenticated_entry(m), account_id="account-1",
    )
    assert result["ok"] is False
    assert result["removed"] is False
    assert result["error"] == "account_binding_not_pruned"
    assert result["retryable"] is True
    service.prune_account_from_grants.assert_awaited_once()
    operations.disconnect.assert_not_awaited()


@pytest.mark.asyncio
@pytest.mark.parametrize("failure", ["operations", "read", "service", "prune"])
async def test_unavailable_dependency_refuses_without_deleting_account(monkeypatch, failure):
    m, operations, factory, service, service_factory = host(monkeypatch)
    dependency = {"operations": factory, "read": operations.store.get_account,
                  "service": service_factory,
                  "prune": service.prune_account_from_grants}[failure]
    dependency.side_effect = RuntimeError("private diagnostic must not reach response")
    result = await m.ConnectionHubEntrypoint.delegated_to_kdcube_disconnect(
        authenticated_entry(m), account_id="account-1",
    )
    assert result["ok"] is False and result["removed"] is False
    assert result["error"] == "account_binding_not_pruned" and result["retryable"] is True
    assert "private diagnostic" not in str(result)
    operations.disconnect.assert_not_awaited()


@pytest.mark.asyncio
@pytest.mark.parametrize("dependency", ["read", "prune"])
async def test_cancellation_propagates_before_disconnect(monkeypatch, dependency):
    m, operations, _, service, _ = host(monkeypatch)
    pending = operations.store.get_account if dependency == "read" else service.prune_account_from_grants
    pending.side_effect = asyncio.CancelledError()
    with pytest.raises(asyncio.CancelledError):
        await m.ConnectionHubEntrypoint.delegated_to_kdcube_disconnect(authenticated_entry(m), account_id="account-1")
    operations.disconnect.assert_not_awaited()


@pytest.mark.asyncio
@pytest.mark.parametrize("provider", [None, "", "  ", 42])
async def test_provider_cannot_be_supplied_by_caller_when_store_cannot_identify_it(monkeypatch, provider):
    m, operations, _, service, service_factory = host(
        monkeypatch, account=SimpleNamespace(provider_id=provider),
    )
    result = await m.ConnectionHubEntrypoint.delegated_to_kdcube_disconnect(
        authenticated_entry(m), data={"provider": "forged", "account_id": "account-1"},
    )
    assert result["ok"] is False and result["retryable"] is True
    operations.disconnect.assert_not_awaited()
    service_factory.assert_not_awaited()
    service.prune_account_from_grants.assert_not_awaited()


@pytest.mark.asyncio
async def test_absent_account_is_a_non_mutating_not_removed_result(monkeypatch):
    m, operations, _, _, service_factory = host(monkeypatch, account=None)
    result = await m.ConnectionHubEntrypoint.delegated_to_kdcube_disconnect(authenticated_entry(m), account_id="account-1")
    assert result == {"ok": False, "removed": False, "account_id": "account-1"}
    operations.disconnect.assert_not_awaited()
    service_factory.assert_not_awaited()


@pytest.mark.asyncio
@pytest.mark.parametrize("grants", [[], ["grant-1", "grant-2"]])
async def test_verified_pruning_precedes_disconnect_with_actual_actor_and_success_metadata(monkeypatch, grants):
    pruned = {"ok": True, "pruned": len(grants), "grants": grants, "not_pruned": []}
    m, operations, factory, service, service_factory = host(monkeypatch, prune=pruned)
    request = object()
    calls = []

    async def prune(**kwargs):
        calls.append("prune")
        return pruned

    async def disconnect(**kwargs):
        assert calls == ["prune"]
        calls.append("disconnect")
        return {"ok": True, "removed": True, "account_id": "account-1"}

    service.prune_account_from_grants.side_effect = prune
    operations.disconnect.side_effect = disconnect
    e = authenticated_entry(m)
    result = await m.ConnectionHubEntrypoint.delegated_to_kdcube_disconnect(
        e, data={"account_id": "account-1", "provider": "forged"},
        user_id="forged", request=request,
    )
    factory.assert_called_once_with(e, "actual-human")
    service_factory.assert_awaited_once_with(e, request)
    service.prune_account_from_grants.assert_awaited_once_with(
        grantor_subject="actual-human", provider_id="slack", account_id="account-1",
    )
    operations.disconnect.assert_awaited_once_with(account_id="account-1")
    assert calls == ["prune", "disconnect"]
    assert result["removed"] is True
    if grants:
        assert result["bindings_cleared"] == len(grants)
        assert result["bindings_cleared_grants"] == grants
    else:
        assert "bindings_cleared" not in result


@pytest.mark.asyncio
async def test_disconnect_failure_after_successful_prune_is_not_reported_as_success(monkeypatch):
    m, operations, _, _, _ = host(monkeypatch, prune={
        "ok": True, "pruned": 0, "grants": [], "not_pruned": [],
    })
    operations.disconnect.side_effect = RuntimeError("disconnect failed")
    with pytest.raises(RuntimeError, match="disconnect failed"):
        await m.ConnectionHubEntrypoint.delegated_to_kdcube_disconnect(authenticated_entry(m), account_id="account-1")


@pytest.mark.asyncio
@pytest.mark.parametrize("authenticated,account_id,error", [
    (False, "account-1", "delegated_to_kdcube_requires_authenticated_user"),
    (True, "", "account_id_required"),
])
async def test_authentication_and_account_validation_precede_dependencies(monkeypatch, authenticated, account_id, error):
    m, operations, factory, _, service_factory = host(monkeypatch)
    e = authenticated_entry(m)
    if not authenticated:
        e.comm_context.user.user_id = ""
        e.comm_context.user.identity_authority = {}
    result = await m.ConnectionHubEntrypoint.delegated_to_kdcube_disconnect(e, account_id=account_id)
    assert result["ok"] is False and result["error"] == error
    factory.assert_not_called()
    operations.disconnect.assert_not_awaited()
    service_factory.assert_not_awaited()


@pytest.mark.asyncio
@pytest.mark.parametrize("answer", [
    {"ok": True, "removed": True, "bindings_cleared": 1, "bindings_cleared_grants": ["grant-1"]},
    {"ok": False, "error": "card_transaction_pending", "removed": False, "retryable": True, "status": 503},
])
async def test_w578_with_card_transactions_the_group_transaction_answers_and_the_ordered_path_never_runs(
        monkeypatch, answer):
    m, operations, _, service, _ = host(monkeypatch)
    service.disconnect_account_in_transaction = AsyncMock(return_value=answer)
    service.account_disconnect_refusal = AsyncMock(return_value=None)
    result = await m.ConnectionHubEntrypoint.delegated_to_kdcube_disconnect(
        authenticated_entry(m), account_id="account-1",
    )
    assert result == {**answer, "account_id": "account-1"}
    service.disconnect_account_in_transaction.assert_awaited_once_with(
        grantor_subject="actual-human", provider_id="slack", account_id="account-1")
    service.prune_account_from_grants.assert_not_awaited()
    operations.disconnect.assert_not_awaited()


@pytest.mark.asyncio
async def test_w578_a_failing_group_transaction_refuses_without_the_ordered_path(monkeypatch):
    m, operations, _, service, _ = host(monkeypatch)
    service.disconnect_account_in_transaction = AsyncMock(side_effect=RuntimeError("down"))
    service.account_disconnect_refusal = AsyncMock(return_value=None)
    result = await m.ConnectionHubEntrypoint.delegated_to_kdcube_disconnect(
        authenticated_entry(m), account_id="account-1",
    )
    assert result["error"] == "account_binding_not_pruned" and result["reason"] == "account_transaction_unavailable"
    assert result["removed"] is False and result["status"] == 503
    service.prune_account_from_grants.assert_not_awaited()
    operations.disconnect.assert_not_awaited()


def test_w578_every_account_store_the_app_builds_carries_the_shared_redis_account_lock(monkeypatch):
    from connection_hub.delegated_to_kdcube.account_lock import RedisAccountLock

    m = module()
    monkeypatch.setattr(m, "_runtime_tenant_project", lambda _e: ("tenant-a", "project-b"))
    entrypoint = SimpleNamespace(redis=object())
    store = m._delegated_to_kdcube_store(entrypoint, "user-1")
    assert isinstance(store._account_lock, RedisAccountLock)
    assert store._account_lock.prefix == "connection-hub:tenant-a:project-b:account-lock:"


@pytest.mark.asyncio
async def test_a_provider_that_ends_access_is_told_after_the_same_verified_removal(monkeypatch):
    pruned = {"ok": True, "pruned": 1, "grants": ["grant-1"], "not_pruned": []}
    m, operations, _, service, _ = host(monkeypatch, account=SimpleNamespace(provider_id="github"), prune=pruned)
    operations.ends_access.return_value = True
    lock, secret = object(), AsyncMock(return_value="client-secret")
    monkeypatch.setattr(m, "_delegated_to_kdcube_refresh_lock", lambda _entry: lock)
    monkeypatch.setattr(m, "_delegated_to_kdcube_client_secret", secret)

    async def ending(account, *, remove, client_secret_resolver, refresh_lock):
        assert account.provider_id == "github" and refresh_lock is lock
        assert await client_secret_resolver(provider_id="github", connector_app_id="app", connector_app=None) == "client-secret"
        return {**await remove(), "provider_access": "ended"}

    operations.disconnect_ending_access = ending
    result = await m.ConnectionHubEntrypoint.delegated_to_kdcube_disconnect(authenticated_entry(m), account_id="account-1")
    service.prune_account_from_grants.assert_awaited_once()
    operations.disconnect.assert_awaited_once_with(account_id="account-1")
    assert result["removed"] is True and result["provider_access"] == "ended"
    assert result["bindings_cleared_grants"] == ["grant-1"]


def linked(monkeypatch, m, page, *, broken=()):
    """Two projects use the account, one by each kind of link; ``broken``: how often ending them fails first."""
    page.pg_pool, fails, ended = object(), list(broken), []
    lent = [{"loan_id": "doc", "provider_id": "slack", "account_id": "account-1"}, {"loan_id": "no", "provider_id": "slack", "account_id": "b"}]
    served = [{"loan_id": "post", "connector_id": "platform:mail:slack:account-1"}, {"loan_id": "own", "connector_id": "a-server"}]

    class Lent:
        async def open_of_lender(self, owner):
            return [one for one in lent if one["loan_id"] not in ended]

        async def end_account(self, **whose):
            if fails:
                raise fails.pop()
            ended.append("doc")

    class Served:
        async def open_of_lender(self, owner):
            return [one for one in served if one["loan_id"] not in ended]

    async def end(_entry, *whose):
        assert whose == ("actual-human", "slack", "account-1")
        ended.append("post")
    monkeypatch.setattr(m, "_project_account_stores", lambda _entry: (Lent(),))
    monkeypatch.setattr(m, "_project_server_loans", lambda _entry: Served())
    monkeypatch.setattr(m, "is_platform", lambda name: name.startswith("platform:"))
    monkeypatch.setattr(m, "account_of", lambda name: tuple(name.split(":")[2:]) if name.startswith("platform:") else ("", ""))
    monkeypatch.setattr(m, "_end_platform_loans", end)
    monkeypatch.setattr(m.asyncio, "sleep", AsyncMock())
    return ended


LINKS = ("connection-hub-loan:doc", "connection-hub-loan:post")


@pytest.mark.asyncio
@pytest.mark.parametrize("refusing, answer", [
    ("account_disconnect_refusal", {"ok": False, "removed": False, "error": "card_transactions_direct_write_refused", "held_by": ["CLI"], "status": 409}),
    ("disconnect_account_in_transaction", {"ok": False, "removed": False, "error": "account_uses_changed", "status": 409}),
    ("disconnect_account_in_transaction", {"ok": False, "removed": False, "error": "account_binding_not_pruned", "status": 409})])
async def test_a_remove_that_is_refused_leaves_every_link_as_it_was(monkeypatch, refusing, answer):
    m, operations, _, service, _ = host(monkeypatch)
    getattr(service, refusing).return_value = answer
    page = authenticated_entry(m)
    ended = linked(monkeypatch, m, page)
    assert await m.ConnectionHubEntrypoint.delegated_to_kdcube_disconnect(page, account_id="account-1") == {**answer, "account_id": "account-1"}
    assert ended == [] and getattr(service, refusing).await_args.kwargs["links"] == LINKS
    operations.disconnect.assert_not_awaited()


@pytest.mark.asyncio
@pytest.mark.parametrize("answer, broken, left", [
    ({"ok": True, "removed": True}, [], False), ({"ok": True, "removed": True}, [OSError(), OSError()], False),
    ({"ok": True, "removed": True}, [OSError(), OSError(), OSError()], True),
    ({"ok": False, "removed": False, "error": "card_transaction_pending", "status": 503}, [], False)])
async def test_the_links_end_after_the_account_is_gone_or_may_be(monkeypatch, answer, broken, left):
    m, _, _, service, _ = host(monkeypatch)
    page = authenticated_entry(m)
    ended = linked(monkeypatch, m, page, broken=broken)

    async def gone(**_):
        assert ended == [], "the account first"
        return answer
    service.disconnect_account_in_transaction = gone
    result = await m.ConnectionHubEntrypoint.delegated_to_kdcube_disconnect(page, data={"account_id": "account-1", "uses": "u" * 64})
    assert result == {**answer, "account_id": "account-1", **({"links_left": True} if left else {})}
    assert ended == ([] if left else ["doc", "post"])


@pytest.mark.asyncio
@pytest.mark.parametrize("stands, ends", [(None, True), (SimpleNamespace(), False), (OSError(), False)])
async def test_a_link_left_behind_ends_at_the_next_look_and_only_when_its_account_is_surely_gone(monkeypatch, stands, ends):
    m, operations, _, _, _ = host(monkeypatch)
    page = authenticated_entry(m)
    ended = linked(monkeypatch, m, page)

    async def account(account_id, *, for_write):
        assert for_write, "the strict read"
        if isinstance(stands, Exception):
            raise stands
        return stands if account_id == "account-1" else SimpleNamespace()
    operations.store.get_account = account
    await m._end_links_left_behind(page, "actual-human")
    assert ended == (["doc", "post"] if ends else [])


@pytest.mark.asyncio
async def test_looking_removes_nothing_and_the_confirmed_list_goes_along(monkeypatch):
    m, operations, _, service, _ = host(monkeypatch)
    service.account_uses = AsyncMock(return_value={"used_by": ["CLI"], "uses": "u" * 64})
    page = authenticated_entry(m)
    remove = lambda **more: m.ConnectionHubEntrypoint.delegated_to_kdcube_disconnect(page, data={"account_id": "account-1", **more})
    look = lambda name: m.ConnectionHubEntrypoint.delegated_to_kdcube_disconnect(page, data={"look": name})
    assert await look("account-1") == {"ok": True, "look": True, "account_id": "account-1", "used_by": ["CLI"], "uses": "u" * 64}
    assert (await remove(look=True))["look"] is True, "whatever stands there"
    assert (await look(""))["error"] == "account_id_required"
    service.disconnect_account_in_transaction.assert_not_awaited()
    operations.disconnect.assert_not_awaited()
    await remove(uses="u" * 64)
    assert service.account_disconnect_refusal.await_args.kwargs["uses"] == "u" * 64
    assert service.disconnect_account_in_transaction.await_args.kwargs["uses"] == "u" * 64
    await remove(uses=["u"])
    assert "uses" not in service.disconnect_account_in_transaction.await_args.kwargs, "no list was confirmed"
    service.account_uses = AsyncMock(side_effect=RuntimeError("down"))
    assert (await look("account-1"))["reason"] == "account_transaction_unavailable"
