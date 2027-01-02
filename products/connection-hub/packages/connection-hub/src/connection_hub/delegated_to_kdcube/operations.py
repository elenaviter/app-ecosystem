# SPDX-License-Identifier: MIT
# Copyright (c) 2026 Elena Viter

"""Connection Hub operations for delegated to KDCube.

This module contains the application-independent operation layer. Bundle
entrypoints should expose thin routes over these methods instead of reading
Connection Hub user props/secrets directly.
"""

from __future__ import annotations

import logging

import inspect
import time
from typing import Any, Awaitable, Callable, Mapping
from urllib.parse import urlencode

from connection_hub.connect_return import require_person_who_started
from connection_hub.delegated_to_kdcube.adapters import resolve_adapter
from connection_hub.delegated_to_kdcube.broker import DelegatedToKdcubeBroker
from connection_hub.delegated_to_kdcube.models import (
    CONNECTION_HUB_BUNDLE_ID,
    REASON_TEMPORARILY_UNAVAILABLE,
    TEMPORARILY_UNAVAILABLE_MESSAGE,
    ConnectedAccount,
    IntegrationProvider,
    DelegatedToKdcubeConfig,
    as_dict,
    as_str,
    as_str_list,
)
from connection_hub.delegated_to_kdcube.oauth import (
    OAuthStateStore,
    consume_oauth_state,
    create_oauth_state,
    state_digest,
)
from connection_hub.delegated_to_kdcube.refresh_lock import RefreshLock, default_refresh_lock
from connection_hub.delegated_to_kdcube.store import (
    AccountLockUnavailable,
    CredentialUnreadable,
    DelegatedToKdcubeStore,
    account_id_for,
    credential_id_for,
)


SECRET_INPUT_KEYS = {
    "access_token",
    "refresh_token",
    "id_token",
    "app_password",
    "password",
    "api_key",
    "token",
    "secret",
}


def _clean_claims(provider: IntegrationProvider, connector_app_id: str, raw: Any) -> tuple[str, ...]:
    # Fail CLOSED: an empty selection stays empty (the caller rejects it), never
    # defaults to the connector app's whole ceiling. A connect must request only
    # the claims the user actually ticked - a dropped/empty selection must not
    # silently request read+send when the user chose read.
    requested = set(as_str_list(raw))
    known = set(provider.claims)
    selected = tuple(sorted(item for item in requested if item in known))
    unknown = sorted(item for item in requested if item not in known)
    if unknown:
        raise ValueError(f"unknown provider claim: {', '.join(unknown)}")
    app = provider.connector_apps.get(as_str(connector_app_id))
    if app and app.allowed_claims:
        outside = sorted(item for item in selected if item not in set(app.allowed_claims))
        if outside:
            raise ValueError(f"claim is outside connector app ceiling: {', '.join(outside)}")
    return selected


def _credential_from_payload(payload: Mapping[str, Any]) -> dict[str, Any]:
    raw = as_dict(payload.get("credential"))
    for key in SECRET_INPUT_KEYS:
        value = payload.get(key)
        if as_str(value):
            raw[key] = value
    return {str(key): value for key, value in raw.items() if value not in (None, "")}


def _build_url(base_url: str, params: Mapping[str, Any]) -> str:
    separator = "&" if "?" in base_url else "?"
    return f"{base_url}{separator}{urlencode({k: v for k, v in params.items() if v not in (None, '')})}"


async def _resolve_client_secret(
    resolver: Callable[..., Any],
    *,
    provider_id: str,
    connector_app_id: str,
    connector_app: Any,
) -> str:
    value = resolver(provider_id=provider_id, connector_app_id=connector_app_id, connector_app=connector_app)
    if inspect.isawaitable(value):
        value = await value
    return as_str(value)


LOGGER = logging.getLogger("kdcube.connections.delegated_to_kdcube")


class NothingGranted(ValueError):
    """The person finished the sign-in and allowed none of the requested claims."""

    def __init__(self, provider_label: str, left_out: list[str]) -> None:
        super().__init__("nothing_granted")
        self.provider_label = provider_label
        self.left_out = left_out


def _sign_in(adapter_id: str) -> str:
    """``window``: the provider's own page asks. ``password``: Connection Hub's page takes one. ``""``: nobody can connect it."""
    try:
        return "password" if resolve_adapter(adapter_id).kind == "app_password" else "window"
    except KeyError:
        return ""


class DelegatedToKdcubeOperations:
    """Operation facade used by Connection Hub routes and tests."""

    def __init__(
        self,
        *,
        config: DelegatedToKdcubeConfig,
        store: DelegatedToKdcubeStore,
        consent_granted_notifier: Callable[..., Any] | None = None,
        connects_new: Callable[[str, str], Awaitable[bool]] | None = None,
    ) -> None:
        self.config = config
        self.store = store
        # Asked with provider and account id before an account that isn't there is stored. The id is made from the account,
        # so one that was removed comes back under it: what was allowed to the earlier one must have ended. False: it is not
        # certain, and nothing is connected.
        self.connects_new = connects_new
        # Called (best-effort) after a consent persists, with the granted
        # facts — the hub binds it to author `connections.consent.granted`
        # conversation events for pending demands (see consent_demand.py).
        self.consent_granted_notifier = consent_granted_notifier

    async def _notify_consent_granted(
        self,
        *,
        provider_id: str,
        connector_app_id: str,
        claims: tuple[str, ...],
        account_id: str,
    ) -> None:
        if self.consent_granted_notifier is None:
            return
        try:
            LOGGER.info(
                "[delegated.ops] consent notifier start user=%s provider=%s connector=%s account=%s claims=%s",
                self.store.user_id,
                provider_id,
                connector_app_id,
                account_id,
                ",".join(claims),
            )
            result = self.consent_granted_notifier(
                provider_id=provider_id,
                connector_app_id=connector_app_id,
                claims=list(claims),
                account_id=account_id,
            )
            if hasattr(result, "__await__"):
                await result
            LOGGER.info(
                "[delegated.ops] consent notifier done user=%s provider=%s connector=%s account=%s",
                self.store.user_id,
                provider_id,
                connector_app_id,
                account_id,
            )
        except Exception:
            LOGGER.warning("[delegated.consent] granted notifier failed (best-effort)", exc_info=True)

    async def catalog(self, *, provider_id: str = "") -> dict[str, Any]:
        accounts = await self.store.list_accounts(provider_id=provider_id)
        LOGGER.info(
            "[delegated.ops] catalog user=%s provider=%s enabled=%s accounts=%s",
            self.store.user_id,
            provider_id or "*",
            self.config.enabled,
            len(accounts),
        )
        providers = self.config.to_dict(include_client_ids=True)["providers"]
        for position, (key, provider) in enumerate(self.config.providers.items()):
            # the order of the settings, and how a person connects an account
            providers[key].update(position=position, sign_in=_sign_in(provider.adapter))
        return {
            "ok": True,
            "enabled": self.config.enabled,
            "providers": providers,
            "accounts": [await self._public_account(account) for account in accounts],
        }

    async def _public_account(self, account: ConnectedAccount) -> dict[str, Any]:
        data = account.public_dict()
        try:
            credential = await self.store.get_credential(account.credential_id)
        except CredentialUnreadable:
            health = {
                "credential_status": REASON_TEMPORARILY_UNAVAILABLE,
                "credential_kind": "unknown",
                "credential_refreshable": False,
                "credential_expires_at": 0,
                "reconnect_required": False,
                "credential_message": TEMPORARILY_UNAVAILABLE_MESSAGE,
            }
        else:
            health = self._credential_health(account, credential)
        data.update(health)
        # A persisted live rejection outranks timestamp-derived health: a
        # provider may refuse a token whose stored expiry still looks valid.
        metadata = dict(account.metadata or {})
        persisted = as_str(metadata.get("credential_status"))
        # "missing" is never taken from the record: what was just read says it better.
        if persisted in {"reconnect_required", "revoked"}:
            data["credential_status"] = persisted
            data["reconnect_required"] = persisted != "revoked"
            data["credential_message"] = (
                "The provider rejected the stored credential. Reconnect this account."
                if persisted == "reconnect_required"
                else data.get("credential_message") or ""
            )
        for key in () if persisted == "missing" else ("credential_status_at", "last_error", "last_error_at"):
            value = metadata.get(key)
            if value:
                data[key] = value
        return data

    def _credential_health(self, account: ConnectedAccount, credential: dict[str, Any]) -> dict[str, Any]:
        if not credential:
            return {
                "credential_status": "missing",
                "credential_kind": "missing",
                "credential_refreshable": False,
                "credential_expires_at": 0,
                "reconnect_required": True,
                "credential_message": "Credential is missing. Reconnect this account.",
            }
        provider = self.config.provider(account.provider_id)
        adapter = None
        if provider and provider.adapter:
            try:
                resolved = resolve_adapter(provider.adapter)
                connector_app = provider.connector_apps.get(account.connector_app_id)
                adapter = resolved.bind(provider=provider, connector_app=connector_app)
            except Exception:
                adapter = None
        oauth = bool(credential.get("oauth") or credential.get("access_token"))
        expires_at = 0
        refreshable = False
        if adapter is not None:
            expires_at = adapter.credential_expires_at(credential)
            refreshable = adapter.credential_refreshable(credential)
        else:
            try:
                expires_at = int(credential.get("expires_at") or 0)
            except Exception:
                expires_at = 0
            refreshable = bool(str(credential.get("refresh_token") or "").strip())
        if not oauth:
            return {
                "credential_status": "active",
                "credential_kind": "static_secret",
                "credential_refreshable": False,
                "credential_expires_at": 0,
                "reconnect_required": False,
                "credential_message": "Credential is stored.",
            }
        if not expires_at:
            if refreshable:
                return {
                    "credential_status": "refreshable",
                    "credential_kind": "oauth",
                    "credential_refreshable": True,
                    "credential_expires_at": 0,
                    "reconnect_required": False,
                    "credential_message": "OAuth credential has a refresh token; KDCube will refresh it on next use.",
                }
            return {
                "credential_status": "active",
                "credential_kind": "oauth",
                "credential_refreshable": refreshable,
                "credential_expires_at": 0,
                "reconnect_required": False,
                "credential_message": "OAuth credential is stored.",
            }
        now = int(time.time())
        if expires_at <= now and not refreshable:
            return {
                "credential_status": "reconnect_required",
                "credential_kind": "oauth",
                "credential_refreshable": False,
                "credential_expires_at": expires_at,
                "reconnect_required": True,
                "credential_message": "OAuth access expired and no refresh token is stored. Reconnect this account.",
            }
        if expires_at <= now:
            return {
                "credential_status": "refreshable",
                "credential_kind": "oauth",
                "credential_refreshable": True,
                "credential_expires_at": expires_at,
                "reconnect_required": False,
                "credential_message": "OAuth access expired; KDCube will refresh it on next use.",
            }
        if expires_at <= now + 300:
            return {
                "credential_status": "expires_soon",
                "credential_kind": "oauth",
                "credential_refreshable": refreshable,
                "credential_expires_at": expires_at,
                "reconnect_required": False,
                "credential_message": "OAuth access expires soon.",
            }
        return {
            "credential_status": "active",
            "credential_kind": "oauth",
            "credential_refreshable": refreshable,
            "credential_expires_at": expires_at,
            "reconnect_required": False,
            "credential_message": "OAuth credential is active.",
        }

    async def connect_credential(self, payload: Mapping[str, Any]) -> dict[str, Any]:
        provider_id = as_str(payload.get("provider_id"))
        connector_app_id = as_str(payload.get("connector_app_id"))
        provider = self.config.provider(provider_id)
        LOGGER.info(
            "[delegated.ops] connect credential start user=%s provider=%s connector=%s account=%s requested_claims=%s",
            self.store.user_id,
            provider_id,
            connector_app_id,
            as_str(payload.get("account_id")) or "<new>",
            len(as_str_list(payload.get("claims"))),
        )
        if not self.config.enabled:
            raise ValueError("delegated-to-KDCube connections are not enabled")
        if provider is None or not provider.enabled:
            raise ValueError(f"provider is not enabled: {provider_id or '<missing>'}")
        if not connector_app_id:
            raise ValueError("connector app is required")
        if connector_app_id not in provider.connector_apps:
            raise ValueError(f"connector app is not configured: {connector_app_id}")
        credential = _credential_from_payload(payload)
        claims = _clean_claims(provider, connector_app_id, payload.get("claims"))
        if not claims:
            raise ValueError("at least one provider claim is required")
        if not credential:
            raise ValueError("credential is required")
        LOGGER.info(
            "[delegated.ops] connect credential claims resolved user=%s provider=%s connector=%s claims=%s",
            self.store.user_id,
            provider_id,
            connector_app_id,
            ",".join(claims),
        )

        account = ConnectedAccount(
            account_id=as_str(payload.get("account_id")),
            provider_id=provider_id,
            connector_app_id=connector_app_id,
            external_subject=as_str(payload.get("external_subject")),
            display_name=as_str(payload.get("display_name") or payload.get("label")),
            email=as_str(payload.get("email")),
            workspace=as_str(payload.get("workspace") or payload.get("team") or payload.get("tenant")),
            claims=claims,
            credential_id=as_str(payload.get("credential_id")),
            metadata=as_dict(payload.get("metadata")),
        )
        from .store import AccountDisconnectPending

        unavailable = {"ok": False, "error": "account_storage_unavailable", "retryable": True, "status": 503,
                       "message": "It could not be connected. Try again."}
        if self.connects_new is not None:
            account_id = account.account_id or account_id_for(
                provider_id=provider_id, connector_app_id=connector_app_id,
                external_subject=account.external_subject, workspace=account.workspace)
            if (await self.store.get_account(account_id, for_write=True) is None
                    and not await self.connects_new(provider_id, account_id)):
                return unavailable
        try:
            stored = await self.store.upsert_account(account)
        except AccountLockUnavailable:
            return unavailable
        except AccountDisconnectPending:
            # A disconnect of this account is being decided; the person retries.
            return {"ok": False, "error": "account_disconnect_pending", "retryable": True, "status": 409,
                    "message": "This account is being disconnected. Try connecting it again in a moment."}
        credential_id = stored.credential_id or credential_id_for(stored.account_id)
        credential_with_metadata = {
            "provider_id": provider_id,
            "connector_app_id": connector_app_id,
            "claims": list(claims),
            **credential,
        }
        # An app password or password is only usable with its login. The form
        # sends the login as the account's email (an account attribute), so a
        # credential stored without it would fail every IMAP/SMTP call with
        # "missing username": complete the record here.
        if any(key in credential for key in ("app_password", "password")) and not as_str(credential.get("username")):
            login = as_str(payload.get("username") or payload.get("email") or stored.email)
            if login:
                credential_with_metadata["username"] = login
        await self.store.set_credential(credential_id, credential_with_metadata)
        LOGGER.info(
            "[delegated.ops] connect credential persisted user=%s provider=%s connector=%s account=%s credential=%s claims=%s",
            self.store.user_id,
            provider_id,
            connector_app_id,
            stored.account_id,
            credential_id,
            ",".join(stored.claims),
        )
        if credential_id != stored.credential_id:
            try:
                stored = await self.store.upsert_account(
                    ConnectedAccount(
                        account_id=stored.account_id,
                        provider_id=stored.provider_id,
                        connector_app_id=stored.connector_app_id,
                        external_subject=stored.external_subject,
                        display_name=stored.display_name,
                        email=stored.email,
                        workspace=stored.workspace,
                        claims=stored.claims,
                        credential_id=credential_id,
                        status=stored.status,
                        connected_at=stored.connected_at,
                        metadata=stored.metadata,
                    )
                )
            except AccountLockUnavailable:
                return unavailable
            except AccountDisconnectPending:
                return {"ok": False, "error": "account_disconnect_pending", "retryable": True, "status": 409,
                        "message": "This account is being disconnected. Try connecting it again in a moment."}
        # The grant is an authored conversation event: notify (best-effort)
        # so pending demands in chat conversations learn the consent landed.
        await self._notify_consent_granted(
            provider_id=provider_id,
            connector_app_id=connector_app_id,
            claims=claims,
            account_id=stored.account_id,
        )
        return {"ok": True, "account": stored.public_dict()}

    async def start_oauth(
        self,
        payload: Mapping[str, Any],
        *,
        user_id: str,
        callback_url: str,
        state_store: OAuthStateStore,
        state_secret: str,
        ttl_seconds: int = 900,
        source: str = "connection_hub_widget",
    ) -> dict[str, Any]:
        provider_id = as_str(payload.get("provider_id"))
        connector_app_id = as_str(payload.get("connector_app_id"))
        provider = self.config.provider(provider_id)
        LOGGER.info(
            "[delegated.oauth] start request user=%s provider=%s connector=%s account=%s requested_claims=%s source=%s",
            user_id,
            provider_id,
            connector_app_id,
            as_str(payload.get("account_id")) or "<new>",
            len(as_str_list(payload.get("claims"))),
            source,
        )
        if not self.config.enabled:
            raise ValueError("delegated-to-KDCube connections are not enabled")
        if provider is None or not provider.enabled:
            raise ValueError(f"provider is not enabled: {provider_id or '<missing>'}")
        if not connector_app_id:
            raise ValueError("connector app is required")
        connector_app = provider.connector_apps.get(connector_app_id)
        if connector_app is None or not connector_app.enabled:
            raise ValueError(f"connector app is not enabled: {connector_app_id}")
        if not connector_app.client_id:
            raise ValueError(f"OAuth client id is not configured for connector app: {connector_app_id}")
        adapter = resolve_adapter(provider.adapter).bind(provider=provider, connector_app=connector_app)
        if not adapter.oauth_enabled:
            raise ValueError(f"provider adapter does not support OAuth: {provider.adapter}")
        claims = _clean_claims(provider, connector_app_id, payload.get("claims"))
        if not claims:
            raise ValueError("at least one provider claim is required")
        # Re-approving an existing account ADDS to its held claims by default:
        # the authorize request carries scopes for the union, and the callback
        # records the union — an incremental consent never drops access the
        # user already approved. claims_mode="replace" makes the requested set
        # authoritative (the hub's manage form: unticking removes a claim).
        claims_mode = as_str(payload.get("claims_mode") or "add").lower()
        account_id = as_str(payload.get("account_id"))
        if account_id and claims_mode != "replace":
            existing = await self.store.get_account(account_id)
            if (
                existing is not None
                and existing.provider_id == provider_id
                and (not existing.connector_app_id or existing.connector_app_id == connector_app_id)
            ):
                app_ceiling = set(connector_app.allowed_claims or ())
                held = tuple(
                    item
                    for item in (existing.claims or ())
                    if item in set(provider.claims) and (not app_ceiling or item in app_ceiling)
                )
                claims = tuple(sorted({*claims, *held}))
        LOGGER.info(
            "[delegated.oauth] start claims resolved user=%s provider=%s connector=%s claims=%s mode=%s",
            user_id,
            provider_id,
            connector_app_id,
            ",".join(claims),
            claims_mode,
        )
        redirect_uri = connector_app.redirect_uri or as_str(callback_url)
        if not redirect_uri:
            raise ValueError("OAuth callback URL is not available")
        scopes = adapter.provider_scopes_for_claims(list(claims), provider.claims)
        state = await create_oauth_state(
            state_store,
            secret=state_secret,
            user_id=user_id,
            provider_id=provider_id,
            connector_app_id=connector_app_id,
            claims=claims,
            account_id=account_id,
            claims_mode=claims_mode,
            return_hint=as_str(payload.get("return_hint") or payload.get("return_to")),
            source=source,
            ttl_seconds=ttl_seconds,
        )
        params = {
            "response_type": "code",
            "client_id": connector_app.client_id,
            "redirect_uri": redirect_uri,
            "state": state["state"],
        }
        scope_param = adapter.authorize_scope_param()
        if scopes:
            params[scope_param] = " ".join(scopes)
        for key, value in adapter.authorize_extra_params().items():
            params.setdefault(key, value)
        LOGGER.info(
            "[delegated.oauth] start ok user=%s provider=%s connector=%s state_id=%s scope_count=%s requested_scopes=[%s] redirect_uri=%s",
            user_id,
            provider_id,
            connector_app_id,
            state["state_id"],
            len(scopes),
            " ".join(scopes),
            redirect_uri,
        )
        return {
            "ok": True,
            "provider_id": provider_id,
            "connector_app_id": connector_app_id,
            "authorize_url": _build_url(adapter.authorize_url, params),
            "state_id": state["state_id"],
            "redirect_uri": redirect_uri,
            "claims": list(claims),
            "provider_scopes": scopes,
        }

    async def complete_oauth(
        self,
        *,
        code: str,
        state: str,
        callback_url: str,
        state_store: OAuthStateStore,
        state_secret: str,
        client_secret_resolver: Callable[..., Any],
        signed_in_user_id: str,
        consumed_state: Mapping[str, Any] | None = None,
        refresh_lock: RefreshLock | None = None,
    ) -> dict[str, Any]:
        LOGGER.info(
            "[delegated.oauth] callback begin user=%s state=%s code_present=%s",
            self.store.user_id,
            state_digest(state),
            bool(code),
        )
        # The callback consumes an opaque state itself to learn whose store to
        # open; it hands the consumed payload over instead of consuming twice.
        payload = (
            dict(consumed_state)
            if consumed_state is not None
            else await consume_oauth_state(state_store, state=state, secret=state_secret)
        )
        user_id = as_str(payload.get("user_id"))
        if user_id != self.store.user_id:
            raise ValueError("OAuth state user does not match integration store")
        # Before the exchange, so that a refused return leaves nothing at the provider either.
        require_person_who_started(started_by=user_id, signed_in=signed_in_user_id)
        provider_id = as_str(payload.get("provider_id"))
        connector_app_id = as_str(payload.get("connector_app_id"))
        account_id = as_str(payload.get("account_id"))
        claims_mode = as_str(payload.get("claims_mode") or "add").lower() or "add"
        LOGGER.info(
            "[delegated.oauth] state consumed user=%s provider=%s connector=%s account=%s claims=%s mode=%s state=%s",
            user_id,
            provider_id,
            connector_app_id,
            account_id or "<new>",
            ",".join(as_str_list(payload.get("claims"))),
            claims_mode,
            state_digest(state),
        )
        provider = self.config.provider(provider_id)
        if provider is None or not provider.enabled:
            raise ValueError(f"provider is not enabled: {provider_id or '<missing>'}")
        connector_app = provider.connector_apps.get(connector_app_id)
        if connector_app is None or not connector_app.enabled:
            raise ValueError(f"connector app is not enabled: {connector_app_id}")
        adapter = resolve_adapter(provider.adapter).bind(provider=provider, connector_app=connector_app)
        client_secret = await _resolve_client_secret(
            client_secret_resolver,
            provider_id=provider_id,
            connector_app_id=connector_app_id,
            connector_app=connector_app,
        )
        redirect_uri = connector_app.redirect_uri or as_str(callback_url)
        if account_id and adapter.access_settings_url:
            # The sign-in this one replaces has to be read below. Known already, it is tried before the
            # exchange, so that a read that fails leaves nothing at the provider either.
            known = await self.store.get_account(account_id)
            if known is not None:
                await self.store.get_credential(known.credential_id or credential_id_for(account_id))
        token = await adapter.exchange_code(
            code=code,
            redirect_uri=redirect_uri,
            client_id=connector_app.client_id,
            client_secret=client_secret,
        )
        access_token = as_str(token.get("access_token"))
        if not access_token:
            raise ValueError("OAuth token response did not include access_token")
        # Google returns the ACTUALLY-granted scopes in the token response's
        # `scope`. It can be narrower than requested (granular consent, or a
        # scope not registered on the OAuth consent screen), which is exactly
        # how "insufficient authentication scopes" happens at call time. Only
        # the claims it covers are kept, below. Log requested-vs-granted verbatim.
        LOGGER.info(
            "[delegated.oauth] token exchanged user=%s provider=%s connector=%s has_access_token=%s has_refresh_token=%s expires_in=%s granted_scope=[%s] requested_claims=[%s] state=%s",
            user_id,
            provider_id,
            connector_app_id,
            bool(access_token),
            bool(token.get("refresh_token")),
            token.get("expires_in") or token.get("expires_at") or "",
            as_str(token.get("scope")),
            ",".join(as_str_list(payload.get("claims"))),
            state_digest(state),
        )
        profile = await adapter.fetch_profile(access_token=access_token, token=token)
        if not profile:
            profile = await adapter.normalize_profile(token)
        LOGGER.info(
            "[delegated.oauth] profile resolved user=%s provider=%s connector=%s external_subject=%s workspace=%s display=%s state=%s",
            user_id,
            provider_id,
            connector_app_id,
            bool(profile.get("external_subject") or profile.get("sub") or profile.get("id")),
            bool(profile.get("workspace")),
            bool(profile.get("display_name") or profile.get("name") or profile.get("email")),
            state_digest(state),
        )
        requested = as_str_list(payload.get("claims"))
        claims = tuple(adapter.granted_claims(requested, provider.claims, token.get("scope")))
        left_out = [
            provider.claims[claim].label or claim
            for claim in requested if claim not in claims and claim in provider.claims
        ]
        if requested and not claims:
            # Nothing is stored, and an account that is connected already stays as it is.
            raise NothingGranted(adapter.label or provider_id, left_out)
        credential = {
            "oauth": True,
            **token,
        }
        external_subject = profile.get("external_subject") or profile.get("sub") or profile.get("id")
        replaced_id = account_id or account_id_for(
            provider_id=provider_id,
            connector_app_id=connector_app_id,
            external_subject=as_str(external_subject),
            workspace=as_str(profile.get("workspace")),
        )
        # Connecting again replaces the stored token. A provider that can end
        # access is told to end the replaced one, or a later disconnect,
        # which knows only the stored token, would leave it working. The
        # refresh lock is held from the read to the end, so no refresh stores
        # a newer token in between, which nobody would end.
        replaced = await self.store.get_account(replaced_id) if adapter.access_settings_url else None
        credential_id = (replaced.credential_id if replaced is not None else "") or credential_id_for(replaced_id)
        async with (refresh_lock or default_refresh_lock()).hold(f"{self.store.user_id}:{credential_id}"):
            try:
                replaced_credential = await self.store.get_credential(credential_id) if replaced is not None else {}
            except CredentialUnreadable as exc:
                # Nothing is saved here. What the provider gave is not ended: that can end the whole approval,
                # and with it the connection in use.
                exc.approved_at_provider = True
                raise
            connected = await self.connect_credential(
                {
                    "provider_id": provider_id,
                    "connector_app_id": connector_app_id,
                    "external_subject": external_subject,
                    "email": profile.get("email"),
                    "display_name": profile.get("display_name") or profile.get("name"),
                    "workspace": profile.get("workspace"),
                    "claims": claims,
                    "account_id": account_id,
                    "claims_mode": claims_mode,
                    "credential": credential,
                    "metadata": {
                        "oauth_source": payload.get("source"),
                        "oauth_state_id": state_digest(state),
                        "workspace_label": profile.get("workspace_label"),
                    },
                }
            )
            if (connected.get("ok") and as_str(replaced_credential.get("access_token"))
                    and replaced_credential["access_token"] != access_token):
                await self._end_access(replaced, replaced_credential, client_secret_resolver=client_secret_resolver)
        stored_account = connected.get("account") if isinstance(connected.get("account"), dict) else {}
        LOGGER.info(
            "[delegated.oauth] consent persisted: account=%s provider=%s connector=%s claims=%s user=%s",
            stored_account.get("account_id"),
            provider_id,
            connector_app_id,
            ",".join(stored_account.get("claims") or []),
            user_id,
        )
        return {
            "ok": True,
            "provider_id": provider_id,
            "connector_app_id": connector_app_id,
            "user_id": user_id,
            "account": connected.get("account"),
            "provider_label": adapter.label or provider_id,
            "left_out": left_out,
            "return_hint": as_str(payload.get("return_hint")),
        }

    def _access_adapter(self, account: ConnectedAccount) -> tuple[Any, Any]:
        """The adapter and connector app of an account; ``(None, None)`` when the configuration has them no more."""
        provider = self.config.provider(account.provider_id)
        connector_app = provider.connector_apps.get(account.connector_app_id) if provider is not None else None
        if connector_app is None:
            return None, None
        try:
            adapter = resolve_adapter(provider.adapter)
        except KeyError:
            return None, None
        return adapter.bind(provider=provider, connector_app=connector_app), connector_app

    def ends_access(self, account: ConnectedAccount) -> bool:
        """True when this account's provider can be told that the access it gave ends."""
        adapter, _ = self._access_adapter(account)
        return bool(adapter is not None and adapter.access_settings_url)

    @staticmethod
    def disconnect_not_now() -> dict[str, Any]:
        return {"ok": False, "removed": False, "error": "account_storage_unavailable", "retryable": True, "status": 503}

    async def disconnect_ending_access(
        self,
        account: ConnectedAccount,
        *,
        remove: Callable[[], Any],
        client_secret_resolver: Callable[..., Any],
        refresh_lock: RefreshLock,
    ) -> dict[str, Any]:
        """``remove`` the account here, then end the access it gave at the provider.

        The connection ends here at once, whatever the provider does; the
        provider is called once and not again. The refresh lock is held for
        both, so no refresh takes a new token in between. When the provider
        does not confirm, the person is told, with its own settings page. A
        removal that was refused leaves the access as it is; one that is still
        being finished, or failed on the way, ends it, because nobody here may
        know of the credential afterwards.
        """
        adapter, _ = self._access_adapter(account)
        credential_id = account.credential_id or credential_id_for(account.account_id)
        async with refresh_lock.hold(f"{self.store.user_id}:{credential_id}"):
            try:
                credential = await self.store.get_credential(credential_id)
            except CredentialUnreadable as exc:
                if exc.retryable:
                    return self.disconnect_not_now()  # nothing was removed; a moment later the access can be ended too
                credential = {}  # no waiting helps: it ends here, and the person is told to end it at the provider
            try:
                result = dict(await remove())
            except AccountLockUnavailable:
                return self.disconnect_not_now()  # nothing was removed, so the access stays as it is
            except Exception:
                await self._end_access(account, credential, client_secret_resolver=client_secret_resolver)
                raise
            if not result.get("removed") and result.get("error") != "card_transaction_pending":
                return result
            ended = await self._end_access(account, credential, client_secret_resolver=client_secret_resolver)
        if ended:
            return {**result, "provider_access": "ended"}
        result.update({"provider_access": "not_confirmed", "provider_settings_url": adapter.access_settings_url})
        if result.get("removed"):
            label = adapter.label or account.provider_id
            result["message"] = (f"Disconnected here, and our key is deleted. End the access at {label} too, in your {label} settings."
                                 if not adapter.can_end_access else
                                 f"Disconnected here. {label} did not confirm that the access it gave has ended, "
                                 f"so it can work for some hours more. End it now in your {label} settings.")
        return result

    async def _end_access(
        self, account: ConnectedAccount, credential: dict[str, Any], *, client_secret_resolver: Callable[..., Any]
    ) -> bool:
        """True only when the provider confirms; a failure is logged by its kind alone, never with the credential."""
        ended, reason = False, ""
        try:
            adapter, connector_app = self._access_adapter(account)
            if adapter is not None and not adapter.can_end_access:
                return False
            client_secret = await _resolve_client_secret(
                client_secret_resolver,
                provider_id=account.provider_id,
                connector_app_id=account.connector_app_id,
                connector_app=connector_app,
            )
            ended = bool(credential) and await adapter.end_access(
                credential, client_id=connector_app.client_id, client_secret=client_secret)
        except Exception as exc:  # noqa: BLE001 - not confirmed; the disconnect goes on
            reason = type(exc).__name__
        LOGGER.info("[delegated.ops] provider access end: account=%s provider=%s confirmed=%s reason=%s",
                    account.account_id, account.provider_id, ended, reason)
        return ended

    async def disconnect(self, *, account_id: str) -> dict[str, Any]:
        removed = await self.store.disconnect_account(account_id)
        return {"ok": removed, "removed": removed, "account_id": as_str(account_id)}

    async def resolve(
        self,
        *,
        provider_id: str = "",
        claim: str = "",
        connector_app_id: str = "",
        account_id: str = "",
    ) -> dict[str, Any]:
        broker = DelegatedToKdcubeBroker(config=self.config, store=self.store)
        result = await broker.ensure_claim(
            provider_id=provider_id,
            connector_app_id=connector_app_id,
            claim=claim,
            account_id=account_id,
        )
        return result.to_dict(include_credential=False)


def operations_for_user(
    *,
    user_id: str,
    config: DelegatedToKdcubeConfig,
    bundle_id: str = CONNECTION_HUB_BUNDLE_ID,
    store: DelegatedToKdcubeStore | None = None,
    store_factory: Callable[..., DelegatedToKdcubeStore] | None = None,
    consent_granted_notifier: Callable[..., Any] | None = None,
) -> DelegatedToKdcubeOperations:
    resolved_store = store
    if resolved_store is None:
        if store_factory is None:
            raise RuntimeError(
                "operations_for_user requires a connected-account store factory"
            )
        resolved_store = store_factory(user_id=user_id, bundle_id=bundle_id)
    return DelegatedToKdcubeOperations(
        config=config,
        store=resolved_store,
        consent_granted_notifier=consent_granted_notifier,
    )


__all__ = ["DelegatedToKdcubeOperations", "operations_for_user"]
