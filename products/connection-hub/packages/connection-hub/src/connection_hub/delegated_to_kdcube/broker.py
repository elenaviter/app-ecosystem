# SPDX-License-Identifier: MIT
# Copyright (c) 2026 Elena Viter

"""Credential broker for delegated to KDCube."""

from __future__ import annotations

import asyncio
import logging

from typing import Any, Callable, Mapping

from connection_hub.delegated_to_kdcube.adapters import (
    resolve_adapter,
)

from connection_hub.delegated_to_kdcube.models import (
    CREDENTIAL_ACTIVE,
    CREDENTIAL_RECONNECT_REQUIRED,
    REASON_ACCOUNT_REQUIRED,
    REASON_AGENT_GRANT_REQUIRED,
    REASON_CLAIM_UPGRADE_REQUIRED,
    REASON_CONNECT_REQUIRED,
    REASON_RECONNECT_REQUIRED,
    REASON_TEMPORARILY_UNAVAILABLE,
    TEMPORARILY_UNAVAILABLE_MESSAGE,
    ClaimResolution,
    CredentialHandle,
    DelegatedToKdcubeConfig,
    ToolClaimPolicy,
    account_choice,
    as_str,
    as_str_list,
)
from connection_hub.delegated_to_kdcube.refresh_lock import (
    RefreshLock,
    default_refresh_lock,
)
from connection_hub.delegated_to_kdcube.store import AccountLockUnavailable, CredentialUnreadable, DelegatedToKdcubeStore


LOGGER = logging.getLogger("kdcube.connections.delegated_to_kdcube")

StoreFactory = Callable[..., DelegatedToKdcubeStore]


def _scope_summary(scope: Mapping[str, Any], *, limit: int = 6) -> str:
    parts: list[str] = []
    for account_id, claims in sorted(dict(scope or {}).items()):
        claim_list = sorted(str(item) for item in (claims or ()) if str(item or "").strip())
        shown = ",".join(claim_list[:limit])
        if len(claim_list) > limit:
            shown += f",+{len(claim_list) - limit}"
        parts.append(f"{account_id}:[{shown}]")
    return "; ".join(parts) or "-"


# Three repeats of a store that failed, with these pauses; all of it ends inside the renewal's own lock.
STORE_REFRESHED_PAUSES = (0.2, 0.8, 2.0)
STORE_REFRESHED_SECONDS = 20.0


class _CredentialNotReadable(Exception):
    """The renewal could not begin or be stored for a reason of ours; the account keeps its state."""

    retryable = True


class DelegatedToKdcubeBroker:
    """Resolve provider claims for one platform user."""

    def __init__(
        self,
        *,
        config: DelegatedToKdcubeConfig,
        store: DelegatedToKdcubeStore,
        client_secret_resolver: Callable[..., Any] | None = None,
        refresh_skew_seconds: int = 120,
        refresh_lock: RefreshLock | None = None,
    ) -> None:
        self.config = config
        self.store = store
        self.client_secret_resolver = client_secret_resolver
        self.refresh_skew_seconds = max(0, int(refresh_skew_seconds or 0))
        self.refresh_lock = refresh_lock or default_refresh_lock()

    async def ensure_claim(
        self,
        *,
        provider_id: str,
        claim: str,
        connector_app_id: str | None = None,
        account_id: str | None = None,
        account_claim_scope: Mapping[str, Any] | None = None,
        purpose: str = "",
        force_refresh: bool = False,
    ) -> ClaimResolution:
        """Resolve one provider claim.

        ``account_claim_scope`` is the calling AGENT's per-account claim binding
        for this provider (`account_scope[provider_id]` on the agent grant),
        shaped ``{account_id: [claims]}``: for each connected account, the exact
        claims this agent may use ON that account. The account key ``"*"`` means
        any account; a claim entry ``"*"`` means any claim. An account may
        satisfy this claim only when it is bound AND the binding covers
        ``claim`` — so "read+write from account 1, read-only from account 2" is
        enforced here, independent of what each account is itself capable of.
        ``None`` = no restriction — passed ONLY on non-agent turns (the user's
        own trusted tools). An EMPTY mapping = a delegated (agent) turn with
        nothing bound on this provider — default-closed: every account is
        refused with the agent-grant reason until the user binds one. An agent
        never inherits the accounts the user connected. An explicit
        ``account_id`` must itself be bound for this claim.

        ``force_refresh`` refreshes the credential even when its timestamps
        look valid — the live-401 retry path uses it when the provider
        rejected a token the timestamps still trust.
        """
        del purpose
        provider_key = as_str(provider_id)
        claim_key = as_str(claim)
        connector_key = as_str(connector_app_id)
        account_key = as_str(account_id)
        # The agent's per-account claim binding for this provider:
        # {account_id: {claims}} where account "*" = any account and claim "*" =
        # any claim. None => non-agent turn, no restriction. A mapping — even an
        # EMPTY one — means a delegated caller: restrict, so an agent with no
        # binding is refused (agent-grant reason) rather than silently allowed.
        scope = {
            as_str(acc): {as_str(c) for c in (claims or ()) if as_str(c)}
            for acc, claims in dict(account_claim_scope or {}).items()
            if as_str(acc)
        }
        restrict = account_claim_scope is not None

        def _binding_allows(aid: str) -> bool:
            if not restrict:
                return True
            claims = scope.get(aid)
            if claims is None:
                claims = scope.get("*")
            if claims is None:
                return False  # the agent is not bound to this account
            if not claim_key:
                return True  # probe / connect hint: account membership is enough
            return "*" in claims or claim_key in claims

        # The agent-binding check runs AFTER provider capability is confirmed
        # (below), so a bound-but-provider-incapable account yields a provider
        # reason (connect/upgrade -> Delegated to KDCube) and a
        # provider-capable-but-unbound account yields REASON_AGENT_GRANT_REQUIRED
        # (-> the agent's grant card). Collapsing them here would misroute the
        # user, as an agent-binding miss did before.
        provider = self.config.provider(provider_key)
        if not self.config.enabled or provider is None or not provider.enabled:
            return self._needs_user_action(
                reason=REASON_CONNECT_REQUIRED,
                provider_id=provider_key,
                claim=claim_key,
                connector_app_id=connector_key,
                account_id=account_key,
                message=f"Provider {provider_key or '<missing>'} is not enabled in Connection Hub.",
            )
        if claim_key not in provider.claims:
            return ClaimResolution(
                ok=False,
                provider_id=provider_key,
                claim=claim_key,
                connector_app_id=connector_key,
                account_id=account_key,
                error="claim_not_configured",
                message=f"Claim {claim_key or '<missing>'} is not configured for provider {provider_key}.",
            )
        if connector_key:
            connector_app = provider.connector_apps.get(connector_key)
            if connector_app is None or not connector_app.enabled:
                return ClaimResolution(
                    ok=False,
                    provider_id=provider_key,
                    claim=claim_key,
                    connector_app_id=connector_key,
                    account_id=account_key,
                    error="connector_app_not_configured",
                    message=f"Connector app {connector_key} is not configured for provider {provider_key}.",
                )
            if connector_app.allowed_claims and claim_key not in set(connector_app.allowed_claims):
                return ClaimResolution(
                    ok=False,
                    provider_id=provider_key,
                    claim=claim_key,
                    connector_app_id=connector_key,
                    account_id=account_key,
                    error="claim_outside_connector_app",
                    message=f"Claim {claim_key} is outside connector app {connector_key}.",
                )

        accounts = await self.store.list_accounts(provider_id=provider_key)
        LOGGER.info(
            "[delegated.broker] resolve claim=%s provider=%s connector=%s account_key=%s "
            "agent_scope_restrict=%s agent_scope=%s accounts=%s",
            claim_key, provider_key, connector_key or "-", account_key or "-",
            restrict,
            _scope_summary(scope),
            "; ".join(
                f"{item.account_id}(status={item.status},claims={','.join(item.claims)})"
                for item in accounts
            ) or "none",
        )
        if account_key:
            account = next(
                (
                    item for item in accounts
                    if item.account_id == account_key and (not connector_key or item.connector_app_id == connector_key)
                ),
                None,
            )
            if account is None:
                return self._needs_user_action(
                    reason=REASON_CONNECT_REQUIRED,
                    provider_id=provider_key,
                    claim=claim_key,
                    connector_app_id=connector_key,
                    account_id=account_key,
                    message=f"Connected account {account_key} is not available.",
                )
        else:
            # Accounts this agent may use for the claim: provider-capable
            # (connected + hold the claim) AND covered by the agent's binding.
            candidates = [
                item for item in accounts
                if item.connected and item.allows(claim_key) and (not connector_key or item.connector_app_id == connector_key)
                and _binding_allows(item.account_id)
            ]
            if not candidates:
                # Provider-capable accounts the agent is NOT bound to for this
                # claim: the account can do it, but this agent's grant is not
                # bound -> fix on the agent's grant card (Delegated by KDCube),
                # not the provider connection.
                capable_unbound = [
                    item for item in accounts
                    if item.connected and item.allows(claim_key)
                    and (not connector_key or item.connector_app_id == connector_key)
                    and not _binding_allows(item.account_id)
                ]
                # Accounts the agent IS bound to but which have not approved the
                # claim: the fix is a provider claim upgrade on one of them.
                bound_connected = [
                    item for item in accounts
                    if item.connected and (not connector_key or item.connector_app_id == connector_key)
                    and _binding_allows(item.account_id)
                ]
                if bound_connected:
                    # Prefer upgrading a bound account (respects the binding
                    # intent) over rebinding to a different one.
                    return self._needs_user_action(
                        reason=REASON_CLAIM_UPGRADE_REQUIRED,
                        provider_id=provider_key,
                        claim=claim_key,
                        connector_app_id=connector_key,
                        message=f"Approve {claim_key} for your connected {provider.label or provider.provider_id} account.",
                        candidates=tuple(account_choice(item) for item in bound_connected),
                    )
                if capable_unbound:
                    return self._needs_user_action(
                        reason=REASON_AGENT_GRANT_REQUIRED,
                        provider_id=provider_key,
                        claim=claim_key,
                        connector_app_id=connector_key,
                        message=f"Grant this agent {claim_key} on your connected {provider.label or provider.provider_id} account.",
                        candidates=tuple(account_choice(item) for item in capable_unbound),
                    )
                return self._needs_user_action(
                    reason=REASON_CONNECT_REQUIRED,
                    provider_id=provider_key,
                    claim=claim_key,
                    connector_app_id=connector_key,
                    message=f"Connect {provider.label or provider.provider_id} and approve {claim_key}.",
                    candidates=tuple(account_choice(item) for item in accounts),
                )
            if len(candidates) > 1:
                return self._needs_user_action(
                    reason=REASON_ACCOUNT_REQUIRED,
                    provider_id=provider_key,
                    claim=claim_key,
                    connector_app_id=connector_key,
                    message="Several connected accounts can satisfy this claim; choose an account_id.",
                    candidates=tuple(account_choice(item) for item in candidates),
                )
            account = candidates[0]

        if not account.connected:
            return self._needs_user_action(
                reason=REASON_RECONNECT_REQUIRED,
                provider_id=provider_key,
                claim=claim_key,
                connector_app_id=connector_key,
                account_id=account.account_id,
                message="The connected account has no usable credential. Reconnect it in Connection Hub.",
            )
        if not account.allows(claim_key):
            return self._needs_user_action(
                reason=REASON_CLAIM_UPGRADE_REQUIRED,
                provider_id=provider_key,
                claim=claim_key,
                connector_app_id=connector_key,
                account_id=account.account_id,
                message=f"The connected account has not approved {claim_key}.",
            )
        if restrict and not _binding_allows(account.account_id):
            # The account IS provider-capable (connected + approved the claim),
            # but THIS agent's grant is not bound for the claim on it — fix on
            # the agent's grant card (Delegated by KDCube), never the provider
            # connection (Delegated to KDCube).
            return self._needs_user_action(
                reason=REASON_AGENT_GRANT_REQUIRED,
                provider_id=provider_key,
                claim=claim_key,
                connector_app_id=connector_key,
                account_id=account.account_id,
                message=f"Grant this agent {claim_key} on account {account_choice(account).get('label') or account.account_id}.",
                candidates=(account_choice(account),),
            )

        def not_now(exc: Any) -> ClaimResolution:
            return self._temporarily_unavailable(
                provider_id=provider_key,
                claim=claim_key,
                connector_app_id=account.connector_app_id or connector_key,
                account_id=account.account_id,
                retryable=exc.retryable,
            )

        try:
            credential = await self.store.get_credential(account.credential_id)
        except CredentialUnreadable as exc:
            return not_now(exc)
        if not credential:
            # Nothing is written on the account: a store without a strict read
            # answers a passing failure like this too, and the next read answers by itself.
            return self._needs_user_action(
                reason=REASON_RECONNECT_REQUIRED,
                provider_id=provider_key,
                claim=claim_key,
                connector_app_id=connector_key,
                account_id=account.account_id,
                message="The connected account credential is missing. Reconnect the account in Connection Hub.",
            )
        try:
            credential = await self._refresh_credential_if_needed(
                provider_id=provider_key,
                claim=claim_key,
                connector_app_id=account.connector_app_id or connector_key,
                account_id=account.account_id,
                credential_id=account.credential_id,
                credential=credential,
                force=force_refresh,
            )
        except (_CredentialNotReadable, CredentialUnreadable) as exc:
            return not_now(exc)
        if credential is None:
            # Health transition is user-visible: Connection Hub must stop
            # showing this account as healthy.
            await self.store.set_account_status(
                account.account_id,
                account.status,
                credential_status=CREDENTIAL_RECONNECT_REQUIRED,
                last_error="credential expired and could not be refreshed",
            )
            return self._needs_user_action(
                reason=REASON_RECONNECT_REQUIRED,
                provider_id=provider_key,
                claim=claim_key,
                connector_app_id=account.connector_app_id or connector_key,
                account_id=account.account_id,
                message=(
                    "The connected account authorization expired and could not "
                    "be refreshed. Reconnect the account in Connection Hub."
                ),
            )
        handle = CredentialHandle(
            provider_id=provider_key,
            account_id=account.account_id,
            credential_id=account.credential_id,
            claims=account.claims,
            credential=credential,
        )
        LOGGER.info(
            "[delegated.broker] verdict=ok claim=%s provider=%s account=%s claims=%s credential_id=%s cred_granted_scope=[%s] has_access_token=%s has_refresh_token=%s",
            claim_key, provider_key, account.account_id, ",".join(account.claims),
            account.credential_id,
            as_str(credential.get("scope")) if isinstance(credential, dict) else "",
            bool(credential.get("access_token")) if isinstance(credential, dict) else False,
            bool(credential.get("refresh_token")) if isinstance(credential, dict) else False,
        )
        return ClaimResolution(
            ok=True,
            provider_id=provider_key,
            claim=claim_key,
            connector_app_id=connector_key,
            account_id=account.account_id,
            credential=handle,
            account_email=as_str(account.email),
        )

    async def _resolve_client_secret(self, *, provider_id: str, connector_app_id: str, connector_app: Any) -> str:
        if self.client_secret_resolver is None:
            return ""
        value = self.client_secret_resolver(
            provider_id=provider_id,
            connector_app_id=connector_app_id,
            connector_app=connector_app,
        )
        if hasattr(value, "__await__"):
            value = await value
        return as_str(value)

    async def _refresh_credential_if_needed(
        self,
        *,
        provider_id: str,
        claim: str,
        connector_app_id: str,
        account_id: str,
        credential_id: str,
        credential: dict[str, Any],
        force: bool = False,
    ) -> dict[str, Any] | None:
        provider = self.config.provider(provider_id)
        if provider is None or not provider.adapter:
            return None if force else credential
        try:
            resolved = resolve_adapter(provider.adapter)
        except Exception:
            return None if force else credential
        connector_app = provider.connector_apps.get(connector_app_id)
        adapter = resolved.bind(provider=provider, connector_app=connector_app)
        if not force and not adapter.credential_refresh_needed(credential, skew_seconds=self.refresh_skew_seconds):
            return credential
        if not adapter.credential_refreshable(credential):
            return None
        if connector_app is None:
            return None
        client_secret = await self._resolve_client_secret(
            provider_id=provider_id,
            connector_app_id=connector_app_id,
            connector_app=connector_app,
        )
        if not client_secret:
            # Not the provider refusing this person: nothing is marked on the account.
            raise _CredentialNotReadable
        # One refresh at a time per credential (refresh_lock.py): a provider
        # that rotates refresh tokens (GitHub Apps) invalidates the old one on
        # use, so a second concurrent refresh would lose the connection.
        async with self.refresh_lock.hold(f"{self.store.user_id}:{credential_id}") as held:
            # The connection this refresh is for, read BEFORE its token: a
            # reconnection after this point is another incarnation, which the
            # refreshed credential is then never written over.
            try:
                account = await self.store.get_account(account_id, for_write=True)
            except AccountLockUnavailable:
                raise _CredentialNotReadable from None
            incarnation = as_str(getattr(account, "incarnation", "")) if account is not None else ""
            if account is not None and not incarnation:
                incarnation = await self._legacy_incarnation(account_id)
            current = await self.store.get_credential(credential_id)
            if not current:
                # Never refresh with the credential read before the lock: another holder may have used it up.
                raise _CredentialNotReadable
            if self._refreshed_elsewhere(adapter, seen=credential, current=current):
                return current
            if not held:
                raise _CredentialNotReadable  # somebody else is still renewing it: the next call asks again
            try:
                refreshed = await adapter.refresh_credential(
                    current,
                    client_id=connector_app.client_id,
                    client_secret=client_secret,
                )
            except Exception:
                # No retry: a rejected refresh token stays rejected, and the
                # caller marks the account for reconnect.
                LOGGER.warning(
                    "[delegated.broker] refresh failed provider=%s account=%s credential_id=%s",
                    provider_id,
                    account_id,
                    credential_id,
                )
                return None
            return await self._store_refreshed(
                refreshed,
                credential=current,
                provider_id=provider_id,
                claim=claim,
                connector_app_id=connector_app_id,
                account_id=account_id,
                credential_id=credential_id,
                incarnation=incarnation,
            )

    async def _legacy_incarnation(self, account_id: str) -> str:
        """The incarnation of an account stored before incarnations existed, minted once under the account lock.

        Without one, ``set_account_credential`` cannot tell which connection a refreshed credential belongs
        to and writes nothing, and a provider that rotates refresh tokens (GitHub Apps) has already
        invalidated the old one: the connection would be lost. Minting it here, before the token is used,
        keeps the guarantee: a disconnect or reconnect after this point still makes the write a no-op.
        A store without the shared account lock cannot mint; the refresh then behaves as before.
        """

        ensure = getattr(self.store, "ensure_incarnation", None)
        if not callable(ensure):
            return ""
        try:
            return as_str(await ensure(account_id))
        except Exception as exc:
            LOGGER.warning("[delegated.broker] account incarnation unavailable account=%s", account_id)
            if isinstance(exc, AccountLockUnavailable) and exc.args == ("account_lock_unavailable",):
                return ""  # composed without the lock: as before
            # Renewing now would use up the stored token with nowhere to keep the new one.
            raise _CredentialNotReadable from None

    def _refreshed_elsewhere(self, adapter: Any, *, seen: dict[str, Any], current: dict[str, Any]) -> bool:
        """Another holder refreshed after this caller read the credential."""

        if current is seen:
            return False
        rotated = as_str(current.get("access_token")) != as_str(seen.get("access_token"))
        return rotated and not adapter.credential_refresh_needed(current, skew_seconds=self.refresh_skew_seconds)

    async def _store_refreshed(
        self,
        refreshed: dict[str, Any],
        *,
        credential: dict[str, Any],
        provider_id: str,
        claim: str,
        connector_app_id: str,
        account_id: str,
        credential_id: str,
        incarnation: str = "",
    ) -> dict[str, Any]:
        refreshed.update(
            {
                "provider_id": provider_id,
                "connector_app_id": connector_app_id,
                "claims": list(as_str_list(credential.get("claims")) or (claim,)),
                "account_id": account_id,
            }
        )
        write = getattr(self.store, "set_account_credential", None)
        if callable(write):
            # Never recreate the credential of an account disconnected meanwhile.
            if not await self._store_or_repeat(
                    lambda: write(account_id, credential_id, refreshed, incarnation=incarnation)):
                LOGGER.warning(
                    "[delegated.broker] refreshed credential not stored provider=%s account=%s credential_id=%s "
                    "reason=%s",
                    provider_id, account_id, credential_id,
                    "connection_changed" if incarnation else "incarnation_missing",
                )
                return refreshed
        else:
            await self.store.set_credential(credential_id, refreshed)
        # A successful refresh supersedes any persisted rejection: Connection
        # Hub must stop telling the user to reconnect a working account.
        await self.store.set_account_status(
            account_id,
            "",
            credential_status=CREDENTIAL_ACTIVE,
        )
        return refreshed

    async def _store_or_repeat(self, write: Any) -> bool:
        """Store a renewed credential, repeating a failed attempt: it exists nowhere else, and the old one is used up."""

        try:
            async with asyncio.timeout(STORE_REFRESHED_SECONDS):
                for pause in (*STORE_REFRESHED_PAUSES, None):
                    try:
                        return bool(await write())
                    except Exception as exc:
                        LOGGER.warning("[delegated.broker] a renewed credential could not be stored: %s",
                                       type(exc).__name__)
                    if pause is not None:
                        await asyncio.sleep(pause)
        except TimeoutError:
            LOGGER.warning("[delegated.broker] a renewed credential could not be stored in time")
        raise _CredentialNotReadable

    async def ensure_tool_claims(
        self,
        *,
        policy: ToolClaimPolicy,
        account_ids: dict[str, str] | None = None,
    ) -> dict[str, Any]:
        """Resolve all connected-account claims declared by application code."""
        tool_key = as_str(policy.tool_name)
        if not tool_key:
            return {
                "ok": False,
                "tool_name": tool_key,
                "error": "tool_policy_required",
                "message": "A tool claim policy is required.",
            }
        selections = account_ids or {}
        resolved: list[dict[str, Any]] = []
        failures: list[dict[str, Any]] = []
        for index, requirement in enumerate(policy.connected_accounts):
            # A flat requirement must resolve. An any_of group resolves when
            # ANY alternative does: the first satisfied alternative counts,
            # and only when every alternative fails do the group's failures
            # count (all of them, so the consent can say "connect one of").
            group_resolved: list[dict[str, Any]] = []
            group_failures: list[dict[str, Any]] = []
            satisfied = False
            for alternative in requirement.alternatives():
                selection_key = (
                    alternative.account_id
                    or selections.get(alternative.provider_id)
                    or selections.get(f"{alternative.provider_id}:{alternative.connector_app_id}")
                    or ""
                )
                ok_items: list[dict[str, Any]] = []
                bad_items: list[dict[str, Any]] = []
                for claim in alternative.claims:
                    result = await self.ensure_claim(
                        provider_id=alternative.provider_id,
                        connector_app_id=alternative.connector_app_id,
                        claim=claim,
                        account_id=selection_key,
                    )
                    item = {
                        "requirement_index": index,
                        **result.to_dict(include_credential=False),
                    }
                    if requirement.is_group:
                        item["any_of"] = True
                    (ok_items if result.ok else bad_items).append(item)
                if not bad_items:
                    group_resolved.extend(ok_items)
                    satisfied = True
                    if requirement.is_group:
                        break
                    continue
                group_failures.extend(bad_items)
                if not requirement.is_group:
                    # Flat requirement: every claim reports on its own, as before.
                    group_resolved.extend(ok_items)
            resolved.extend(group_resolved)
            if not satisfied:
                failures.extend(group_failures)
        if failures:
            return {
                "ok": False,
                "tool_name": tool_key,
                "error": "connection_required",
                "requirements": [item.to_dict() for item in policy.connected_accounts],
                "resolved": resolved,
                "failures": failures,
            }
        return {
            "ok": True,
            "tool_name": tool_key,
            "requirements": [item.to_dict() for item in policy.connected_accounts],
            "resolved": resolved,
        }

    def _temporarily_unavailable(
        self, *, provider_id: str, claim: str, connector_app_id: str, account_id: str, retryable: bool
    ) -> ClaimResolution:
        """A failure of ours: the account keeps its state, and the person is asked for nothing."""
        LOGGER.warning(
            "[delegated.broker] verdict=%s claim=%s provider=%s connector=%s account=%s retryable=%s",
            REASON_TEMPORARILY_UNAVAILABLE, claim, provider_id, connector_app_id or "-", account_id or "-", retryable,
        )
        return ClaimResolution(
            ok=False,
            provider_id=provider_id,
            claim=claim,
            connector_app_id=connector_app_id,
            account_id=account_id,
            error=REASON_TEMPORARILY_UNAVAILABLE,
            message=TEMPORARILY_UNAVAILABLE_MESSAGE,
            retryable=retryable,
        )

    def _needs_user_action(
        self,
        *,
        reason: str,
        provider_id: str,
        claim: str,
        connector_app_id: str = "",
        account_id: str = "",
        message: str = "",
        candidates: tuple[dict[str, Any], ...] = (),
    ) -> ClaimResolution:
        """One user-fixable resolution failure. ``reason`` is a REASON_*
        constant; retrying after the Connection Hub action should succeed,
        hence retry_hint=True."""
        LOGGER.info(
            "[delegated.broker] verdict=%s claim=%s provider=%s connector=%s account=%s: %s",
            reason, claim, provider_id, connector_app_id or "-", account_id or "-", message,
        )
        return ClaimResolution(
            ok=False,
            provider_id=provider_id,
            claim=claim,
            connector_app_id=connector_app_id,
            account_id=account_id,
            error=reason,
            message=message,
            candidates=candidates,
            retry_hint=True,
        )


def broker_for_user(
    *,
    user_id: str,
    config: DelegatedToKdcubeConfig,
    bundle_id: str = "",
    store: DelegatedToKdcubeStore | None = None,
    store_factory: StoreFactory | None = None,
    client_secret_resolver: Callable[..., Any] | None = None,
    refresh_lock: RefreshLock | None = None,
) -> DelegatedToKdcubeBroker:
    from connection_hub.delegated_to_kdcube.models import CONNECTION_HUB_BUNDLE_ID

    resolved_store = store
    if resolved_store is None:
        if store_factory is None:
            raise RuntimeError("broker_for_user requires a connected-account store factory")
        resolved_store = store_factory(
            user_id=user_id,
            bundle_id=as_str(bundle_id) or CONNECTION_HUB_BUNDLE_ID,
        )
    return DelegatedToKdcubeBroker(
        config=config,
        store=resolved_store,
        client_secret_resolver=client_secret_resolver,
        refresh_lock=refresh_lock,
    )


__all__ = ["DelegatedToKdcubeBroker", "StoreFactory", "broker_for_user"]
