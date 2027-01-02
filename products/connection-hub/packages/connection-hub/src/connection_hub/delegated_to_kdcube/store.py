# SPDX-License-Identifier: MIT
# Copyright (c) 2026 Elena Viter

"""Connection Hub-owned delegated to KDCube storage.

Connected account metadata lives in user properties. Provider credentials live
in user secrets. Callers should use the broker/client, not these keys directly.
"""

from __future__ import annotations

import contextlib
import hashlib
import json
import logging
import re
import secrets
import uuid
from typing import Any, Iterable, Protocol

from connection_hub.delegated_to_kdcube.models import (
    CONNECTION_HUB_BUNDLE_ID,
    STATUS_REVOKED,
    ConnectedAccount,
    as_str,
    utc_now,
)

LOGGER = logging.getLogger("kdcube.connections.delegated_to_kdcube")

ACCOUNT_INDEX_KEY = "delegated_to_kdcube.account_index"
ACCOUNT_INDEX_LOCK = "account-index"  # never an account id: those are "<provider>_<digest>"
ACCOUNT_KEY_PREFIX = "delegated_to_kdcube.accounts"
CREDENTIAL_KEY_PREFIX = "delegated_to_kdcube.credentials"
# The pinned outcome of one disconnect's account deletion, by its effect identity.
ACCOUNT_DELETE_PIN_PREFIX = "delegated_to_kdcube.account_delete."
# A staged disconnect's hold on one account incarnation, until its decision.
ACCOUNT_DELETE_HOLD_PREFIX = "delegated_to_kdcube.account_delete_hold."


class AccountLockUnavailable(RuntimeError):
    """An incarnation operation was asked of a store composed without the shared account lock."""


class AccountStorageUnavailable(AccountLockUnavailable):
    """A stored record could not be read before a write; nothing was written, and the call may be repeated.

    Whoever answers a lock that is unavailable with "try again" answers this one the same way.
    """


class CredentialUnreadable(AccountStorageUnavailable):
    """An account's sign-in could not be read: whether one is stored is not known, so it is never taken for none.

    ``retryable`` is False when the storage refused this process the read: a fault of ours that no repeat repairs.
    ``approved_at_provider`` is True when it ended a sign-in whose approval the provider may have recorded already.
    """

    approved_at_provider = False

    def __init__(self, *, retryable: bool = True) -> None:
        super().__init__("account_storage_unavailable")
        self.retryable = retryable


class AccountDisconnectPending(RuntimeError):
    """A reconnect while a staged disconnect holds this account's incarnation; retry after its decision."""

    def __init__(self, reason: str = "account_disconnect_pending") -> None:
        super().__init__(reason)
        self.reason = reason


class UserConfigurationStore(Protocol):
    """Host storage for one user's properties and server-side secrets."""

    async def get_user_prop(self, key: str, **kwargs: Any) -> Any: ...

    async def set_user_prop(self, key: str, value: Any, **kwargs: Any) -> None: ...

    async def delete_user_prop(self, key: str, **kwargs: Any) -> None: ...

    async def set_user_secret(self, key: str, value: str, **kwargs: Any) -> None: ...

    async def get_secret(self, key: str, **kwargs: Any) -> Any: ...

    async def delete_user_secret(self, key: str, **kwargs: Any) -> None: ...

    def clear_secret_cache(self, **kwargs: Any) -> None: ...


def safe_segment(raw: str, *, fallback: str = "item") -> str:
    value = re.sub(r"[^a-zA-Z0-9_.:-]+", "-", str(raw or "")).strip("-")
    return value or fallback


def account_id_for(*, provider_id: str, connector_app_id: str = "", external_subject: str = "", workspace: str = "") -> str:
    seed = "|".join([provider_id, connector_app_id, workspace, external_subject])
    digest = hashlib.sha256(seed.encode("utf-8")).hexdigest()[:16] if seed.strip("|") else uuid.uuid4().hex[:16]
    return f"{safe_segment(provider_id, fallback='provider')}_{digest}"


def credential_id_for(account_id: str) -> str:
    return f"cred_{hashlib.sha256(as_str(account_id).encode('utf-8')).hexdigest()[:24]}"


def _decode_jsonish(value: Any) -> Any:
    if not isinstance(value, str):
        return value
    try:
        return json.loads(value)
    except Exception:
        return value


def _as_prop_list(value: Any) -> list[Any]:
    raw = value
    for _ in range(2):
        decoded = _decode_jsonish(raw)
        if decoded is raw:
            break
        raw = decoded
    return raw if isinstance(raw, list) else []


def _as_prop_dict(value: Any) -> dict[str, Any]:
    raw = value
    for _ in range(2):
        decoded = _decode_jsonish(raw)
        if decoded is raw:
            break
        raw = decoded
    return raw if isinstance(raw, dict) else {}


class DelegatedToKdcubeStore:
    def __init__(
        self,
        *,
        user_id: str,
        backend: UserConfigurationStore,
        bundle_id: str = CONNECTION_HUB_BUNDLE_ID,
        account_lock: Any = None,
    ) -> None:
        self.user_id = as_str(user_id)
        if not self.user_id:
            raise ValueError("user_id is required for delegated to KDCube storage")
        self.bundle_id = as_str(bundle_id) or CONNECTION_HUB_BUNDLE_ID
        self._backend = backend
        # Account_lock(user_id, account_id) -> async context manager, the
        # composition's shared mutation lock for one account record. Every
        # account write takes it; the incarnation operations refuse without it.
        self._account_lock = account_lock

    def bind_account_lock(self, account_lock: Any) -> None:
        """Bind the composition's shared account lock to a store built without it."""
        self._account_lock = account_lock

    def _account_section(self, account_id: str):
        if self._account_lock is None:
            return contextlib.nullcontext()
        return self._account_lock(self.user_id, account_id)

    # ── user prop helpers ───────────────────────────────────────────────────

    async def _prop(self, key: str, default: Any = None) -> Any:
        return await self._backend.get_user_prop(
            key,
            user_id=self.user_id,
            bundle_id=self.bundle_id,
            default=default,
        )

    async def _prop_for_write(self, key: str, default: Any = None) -> Any:
        """A read that a write depends on: a failed read raises and never looks like "nothing stored".

        A backend without ``get_user_prop_strict`` answers with its ordinary read.
        """
        read = getattr(self._backend, "get_user_prop_strict", None)
        if not callable(read):
            return await self._prop(key, default)
        try:
            return await read(key, user_id=self.user_id, bundle_id=self.bundle_id, default=default)
        except Exception as exc:
            LOGGER.warning("[delegated.store] a record could not be read before a write: %s", type(exc).__name__)
            raise AccountStorageUnavailable("account_storage_unavailable") from None

    def _index_section(self):
        """The one lock of this user's account list. Taken last, inside an account's own section, never around one."""
        return self._account_section(ACCOUNT_INDEX_LOCK)

    async def _set_prop(self, key: str, value: Any) -> None:
        await self._backend.set_user_prop(
            key,
            value,
            user_id=self.user_id,
            bundle_id=self.bundle_id,
        )

    async def _delete_prop(self, key: str) -> None:
        await self._backend.delete_user_prop(
            key,
            user_id=self.user_id,
            bundle_id=self.bundle_id,
        )

    async def _index(self, *, for_write: bool = False) -> list[str]:
        read = self._prop_for_write if for_write else self._prop
        raw = _as_prop_list(await read(ACCOUNT_INDEX_KEY, default=[]))
        out: list[str] = []
        seen: set[str] = set()
        for item in raw:
            value = as_str(item)
            if value and value not in seen:
                seen.add(value)
                out.append(value)
        return out

    async def _write_index(self, account_ids: Iterable[str]) -> None:
        cleaned: list[str] = []
        seen: set[str] = set()
        for item in account_ids:
            value = as_str(item)
            if value and value not in seen:
                seen.add(value)
                cleaned.append(value)
        await self._set_prop(ACCOUNT_INDEX_KEY, cleaned)

    @staticmethod
    def account_prop_key(account_id: str) -> str:
        return f"{ACCOUNT_KEY_PREFIX}.{safe_segment(account_id, fallback='account')}"

    @staticmethod
    def credential_secret_key(credential_id: str) -> str:
        return f"{CREDENTIAL_KEY_PREFIX}.{safe_segment(credential_id, fallback='credential')}"

    # ── account metadata ────────────────────────────────────────────────────

    async def list_accounts(self, *, provider_id: str = "") -> list[ConnectedAccount]:
        wanted = as_str(provider_id)
        index = await self._index()
        accounts: list[ConnectedAccount] = []
        skipped_missing = 0
        skipped_provider = 0
        skipped_malformed = 0
        for account_id in index:
            raw = _as_prop_dict(await self._prop(self.account_prop_key(account_id), default=None))
            if not raw:
                skipped_missing += 1
                continue
            account = ConnectedAccount.from_dict(raw)
            if not account.account_id:
                skipped_malformed += 1
                continue
            if wanted and account.provider_id != wanted:
                skipped_provider += 1
                continue
            accounts.append(account)
        sorted_accounts = sorted(accounts, key=lambda item: (item.provider_id, item.display_name or item.account_id))
        LOGGER.info(
            "[delegated.store] list accounts user=%s provider=%s index=%s returned=%s skipped_missing=%s skipped_provider=%s skipped_malformed=%s",
            self.user_id,
            wanted or "*",
            len(index),
            len(sorted_accounts),
            skipped_missing,
            skipped_provider,
            skipped_malformed,
        )
        return sorted_accounts

    async def get_account(self, account_id: str, *, for_write: bool = False) -> ConnectedAccount | None:
        read = self._prop_for_write if for_write else self._prop
        raw = _as_prop_dict(await read(self.account_prop_key(account_id), default=None))
        if not raw:
            LOGGER.info(
                "[delegated.store] get account user=%s account=%s found=False",
                self.user_id,
                account_id,
            )
            return None
        account = ConnectedAccount.from_dict(raw)
        found = account if account.account_id else None
        LOGGER.info(
            "[delegated.store] get account user=%s account=%s found=%s provider=%s connector=%s claims=%s",
            self.user_id,
            account_id,
            bool(found),
            found.provider_id if found else "",
            found.connector_app_id if found else "",
            len(found.claims) if found else 0,
        )
        return found

    async def upsert_account(self, account: ConnectedAccount) -> ConnectedAccount:
        account_id = as_str(account.account_id) or account_id_for(
            provider_id=account.provider_id,
            connector_app_id=account.connector_app_id,
            external_subject=account.external_subject,
            workspace=account.workspace,
        )
        async with self._account_section(account_id):
            hold = await self._prop_for_write(self.account_delete_hold_key(account_id))
            if isinstance(hold, dict) and hold.get("incarnation"):
                # A reconnect would keep the held
                # incarnation and be deleted by the staged disconnect's effect.
                raise AccountDisconnectPending()
            return await self._upsert_account(account)

    async def _upsert_account(self, account: ConnectedAccount) -> ConnectedAccount:
        account_id = as_str(account.account_id) or account_id_for(
            provider_id=account.provider_id,
            connector_app_id=account.connector_app_id,
            external_subject=account.external_subject,
            workspace=account.workspace,
        )
        now = utc_now()
        # Every upsert is a connection established by
        # fresh consent, so it is a NEW incarnation, a reconnect included. A
        # disconnect planned against the previous one then refuses at STAGE
        # (account_incarnation_moved) instead of deleting this connection. A
        # caller-carried incarnation is never used; status changes keep it.
        incarnation = secrets.token_hex(16)
        stored = ConnectedAccount(
            account_id=account_id,
            provider_id=account.provider_id,
            connector_app_id=account.connector_app_id,
            external_subject=account.external_subject,
            display_name=account.display_name,
            email=account.email,
            workspace=account.workspace,
            claims=account.claims,
            credential_id=account.credential_id or credential_id_for(account_id),
            status=account.status,
            connected_at=account.connected_at or now,
            updated_at=now,
            metadata=dict(account.metadata or {}),
            incarnation=incarnation,
        )
        async with self._index_section():
            index = await self._index(for_write=True)  # read first: a failed read leaves everything as it was
            await self._set_prop(self.account_prop_key(account_id), stored.to_dict())
            await self._write_index([*index, account_id])
        LOGGER.info(
            "[delegated.store] upsert account user=%s account=%s provider=%s connector=%s claims=%s credential=%s status=%s",
            self.user_id,
            stored.account_id,
            stored.provider_id,
            stored.connector_app_id,
            len(stored.claims),
            stored.credential_id,
            stored.status,
        )
        return stored

    async def disconnect_account(self, account_id: str, *, delete_credential: bool = True) -> bool:
        async with self._account_section(account_id):
            return await self._disconnect_account(account_id, delete_credential=delete_credential)

    async def _disconnect_account(self, account_id: str, *, delete_credential: bool = True) -> bool:
        existing = await self.get_account(account_id, for_write=True)
        if existing is None:
            return False
        async with self._index_section():
            index = await self._index(for_write=True)
            await self._delete_prop(self.account_prop_key(account_id))
            await self._write_index([item for item in index if item != existing.account_id])
        if delete_credential and existing.credential_id:
            await self.delete_credential(existing.credential_id)
        return True

    def _require_account_lock(self) -> None:
        if self._account_lock is None:
            raise AccountLockUnavailable("account_lock_unavailable")

    async def ensure_incarnation(self, account_id: str) -> str:
        """The stored account's incarnation, minting one for a legacy record that has none ("" if absent).

        Under the account lock: minted once at a stored record without one,
        persisted and reread, so the identity a disconnect binds is the stored one.
        """
        self._require_account_lock()
        async with self._account_section(account_id):
            existing = await self.get_account(account_id, for_write=True)
            if existing is None:
                return ""
            if not existing.incarnation:
                await self._set_prop(self.account_prop_key(account_id),
                                     {**existing.to_dict(), "incarnation": secrets.token_hex(16)})
            reread = await self.get_account(account_id, for_write=True)
            return reread.incarnation if reread is not None else ""

    def account_delete_pin_key(self, pin: str) -> str:
        return f"{ACCOUNT_DELETE_PIN_PREFIX}{as_str(pin)}"

    def account_delete_hold_key(self, account_id: str) -> str:
        return f"{ACCOUNT_DELETE_HOLD_PREFIX}{as_str(account_id)}"

    async def hold_incarnation_for_delete(self, account_id: str, incarnation: str, *, pin: str) -> None:
        """A staged disconnect holds exactly this incarnation until its decision (the effect's STAGE).

        Refuses (``AccountDisconnectPending``) when the stored account is not
        that incarnation, so a disconnect never stages against a connection it
        did not bind; another pin's hold refuses as well. While held, a
        reconnect of the account is refused, retryably.
        """
        self._require_account_lock()
        async with self._account_section(account_id):
            key = self.account_delete_hold_key(account_id)
            hold = await self._prop_for_write(key)
            if isinstance(hold, dict) and hold.get("incarnation"):
                if hold.get("pin") == pin and hold.get("incarnation") == incarnation:
                    return  # a replay of this stage
                raise AccountDisconnectPending("account_disconnect_held")
            existing = await self.get_account(account_id, for_write=True)
            if existing is None or existing.incarnation != incarnation:
                raise AccountDisconnectPending("account_incarnation_moved")
            await self._set_prop(key, {"incarnation": incarnation, "pin": as_str(pin)})

    async def release_incarnation_hold(self, account_id: str, *, pin: str) -> None:
        """An ABORT releases only this disconnect's hold."""
        self._require_account_lock()
        async with self._account_section(account_id):
            await self._drop_own_hold(account_id, pin)

    async def disconnect_incarnation(self, account_id: str, incarnation: str, *, pin: str,
                                     delete_credential: bool = True) -> str:
        """Disconnect exactly this incarnation of the account; never a later reconnection.

        ``pin`` is the decision's effect identity. Under the account lock the
        first completed outcome is pinned and every replay returns it, without
        looking at the account again: ``disconnected``, ``account_absent``
        (already gone when first applied) or ``account_reconnected`` (another
        incarnation was stored; left as it is). A ``deleting`` pin, left by a
        crash between the pin and the deletion, finishes the deletion of that
        incarnation if it is still there and pins ``disconnected``.
        """
        self._require_account_lock()
        if not as_str(pin) or not as_str(incarnation):
            raise ValueError("account delete pin and incarnation are required")
        key = self.account_delete_pin_key(pin)
        async with self._account_section(account_id):
            pinned = await self._prop_for_write(key)
            if isinstance(pinned, dict) and pinned.get("state") in ("disconnected", "account_absent",
                                                                      "account_reconnected"):
                await self._drop_own_hold(account_id, pin)  # one left by a first pass that ended after the outcome
                return pinned["state"]
            existing = await self.get_account(account_id, for_write=True)
            resuming = isinstance(pinned, dict) and pinned.get("state") == "deleting"
            if existing is not None and existing.incarnation == incarnation:
                await self._set_prop(key, {"state": "deleting", "account_id": account_id,
                                           "incarnation": incarnation, "credential_id": existing.credential_id})
                await self._disconnect_account(account_id, delete_credential=delete_credential)
                outcome = "disconnected"
            elif resuming:
                if existing is None:
                    # A crash inside the deletion (record gone, index or credential
                    # not yet): finish exactly that cleanup. A reconnection would be
                    # a stored record of another incarnation, which owns the same
                    # deterministic credential id, so nothing is touched then.
                    async with self._index_section():
                        index = await self._index(for_write=True)
                        await self._write_index([item for item in index if item != account_id])
                    credential_id = as_str(pinned.get("credential_id"))
                    if delete_credential and credential_id:
                        await self.delete_credential(credential_id)
                outcome = "disconnected"
            else:
                outcome = "account_absent" if existing is None else "account_reconnected"
            await self._set_prop(key, {"state": outcome, "account_id": account_id, "incarnation": incarnation})
            await self._drop_own_hold(account_id, pin)  # decided and applied: a reconnect may proceed
            return outcome

    async def _drop_own_hold(self, account_id: str, pin: str) -> None:
        key = self.account_delete_hold_key(account_id)
        hold = await self._prop_for_write(key)
        if isinstance(hold, dict) and hold.get("pin") == pin:
            await self._delete_prop(key)

    async def set_account_status(
        self,
        account_id: str,
        status: str,
        *,
        credential_status: str = "",
        last_error: str = "",
    ) -> ConnectedAccount | None:
        async with self._account_section(account_id):
            return await self._set_account_status(account_id, status, credential_status=credential_status,
                                                  last_error=last_error)

    async def _set_account_status(
        self,
        account_id: str,
        status: str,
        *,
        credential_status: str = "",
        last_error: str = "",
    ) -> ConnectedAccount | None:
        """Persist a health transition on one account.

        ``status`` is the account lifecycle status (connected/revoked).
        ``credential_status`` and ``last_error`` land in metadata so
        Connection Hub can show truthful health (reconnect_required, missing,
        …) and the most recent provider symptom without a separate probe.
        """
        existing = await self.get_account(account_id)
        if existing is None:
            return None
        metadata = dict(existing.metadata or {})
        if credential_status:
            metadata["credential_status"] = as_str(credential_status)
            metadata["credential_status_at"] = utc_now()
        if last_error:
            metadata["last_error"] = as_str(last_error)
            metadata["last_error_at"] = utc_now()
        updated = ConnectedAccount(
            account_id=existing.account_id,
            provider_id=existing.provider_id,
            connector_app_id=existing.connector_app_id,
            external_subject=existing.external_subject,
            display_name=existing.display_name,
            email=existing.email,
            workspace=existing.workspace,
            claims=existing.claims,
            credential_id=existing.credential_id,
            status=as_str(status) or existing.status,
            connected_at=existing.connected_at,
            updated_at=utc_now(),
            metadata=metadata,
            incarnation=existing.incarnation,
        )
        # A status write never recreates a record.
        # It writes only while the same incarnation is still stored, so a
        # writer that read before a disconnect deleted the account cannot put
        # it back (the shared account lock closes the remaining gap).
        current = await self.get_account(account_id)
        if current is None or current.incarnation != existing.incarnation:
            return None
        await self._set_prop(self.account_prop_key(account_id), updated.to_dict())
        return updated

    async def mark_revoked(self, account_id: str) -> ConnectedAccount | None:
        return await self.set_account_status(
            account_id,
            STATUS_REVOKED,
            credential_status="revoked",
        )

    # ── credentials ─────────────────────────────────────────────────────────

    async def set_credential(self, credential_id: str, credential: dict[str, Any]) -> None:
        if not credential_id:
            raise ValueError("credential_id is required")
        await self._backend.set_user_secret(
            self.credential_secret_key(credential_id),
            json.dumps(dict(credential or {}), sort_keys=True, ensure_ascii=True),
            user_id=self.user_id,
            bundle_id=self.bundle_id,
        )
        LOGGER.info(
            "[delegated.store] credential written user=%s credential=%s provider=%s connector=%s claims=%s has_access_token=%s has_refresh_token=%s",
            self.user_id,
            credential_id,
            credential.get("provider_id") or "",
            credential.get("connector_app_id") or "",
            len(credential.get("claims") or []) if isinstance(credential.get("claims"), list) else 0,
            bool(credential.get("access_token")),
            bool(credential.get("refresh_token")),
        )

    async def set_account_credential(self, account_id: str, credential_id: str,
                                     credential: dict[str, Any], *, incarnation: str = "") -> bool:
        """Write a refreshed credential only while the connection it was refreshed for is stored.

        Under the account lock. ``incarnation`` is the connection the refresh
        read before its token: a refresh that finishes after a disconnect
        (record gone) or after a reconnection (another incarnation, which owns
        the same deterministic credential id) writes nothing (False), so no old
        secret outlives the disconnect or overwrites the fresh consent. Without
        an incarnation nothing proves which connection it is for: no write.
        """
        async with self._account_section(account_id):
            existing = await self.get_account(account_id, for_write=True)
            if (existing is None or not incarnation or existing.incarnation != incarnation
                    or existing.credential_id != credential_id):
                return False
            await self.set_credential(credential_id, credential)
            return True

    async def get_credential(self, credential_id: str) -> dict[str, Any]:
        """The stored sign-in, or ``{}`` when there is none. Storage that can't be read raises ``CredentialUnreadable``.

        A backend without ``get_secret_strict`` answers with its ordinary read, which can't tell the two apart.
        """
        if not credential_id:
            return {}
        # Consent (connect / claim upgrade / reconnect) rewrites this secret,
        # and it may complete in ANOTHER process (the Connection Hub API
        # worker) whose cache invalidation cannot reach this process. The
        # process-local secret cache (120s TTL) would otherwise hand the
        # runtime a pre-consent credential right after the user approved — and
        # the broker's failure paths persist reconnect_required onto the
        # account from that stale read. Credentials are consent-critical:
        # read through the cache, always.
        try:
            self._backend.clear_secret_cache(
                user_id=self.user_id,
                bundle_id=self.bundle_id,
            )
        except Exception:
            LOGGER.debug("delegated credential cache clear unavailable", exc_info=True)
        secret_key = f"u:{self.credential_secret_key(credential_id)}"
        read = getattr(self._backend, "get_secret_strict", None)
        if callable(read):
            try:
                raw = await read(secret_key, user_id=self.user_id, bundle_id=self.bundle_id)
            except Exception as exc:
                # An error may say by itself that no repeat helps; any other failure can pass.
                retryable = getattr(exc, "retryable", True) is not False
                LOGGER.log(
                    logging.WARNING if retryable else logging.ERROR,
                    "[delegated.store] credential unreadable: credential_id=%s user=%s error=%s%s",
                    credential_id, self.user_id, type(exc).__name__,
                    "" if retryable else " (the secret storage refuses us the read: a fault of the deployment)",
                )
                raise CredentialUnreadable(retryable=retryable) from None
        else:
            raw = await self._backend.get_secret(secret_key, user_id=self.user_id, bundle_id=self.bundle_id)
        if not raw:
            LOGGER.info(
                "[delegated.store] credential read: credential_id=%s present=False user=%s",
                credential_id, self.user_id,
            )
            return {}
        try:
            parsed = json.loads(raw)
        except Exception:
            LOGGER.warning(
                "[delegated.store] credential read: credential_id=%s present=True parse=failed user=%s",
                credential_id, self.user_id,
            )
            return {}
        value = dict(parsed or {}) if isinstance(parsed, dict) else {}
        LOGGER.info(
            "[delegated.store] credential read: credential_id=%s present=True claims=%s provider=%s user=%s",
            credential_id,
            ",".join(value.get("claims") or []) if isinstance(value.get("claims"), list) else "?",
            value.get("provider_id") or "?",
            self.user_id,
        )
        return value

    async def delete_credential(self, credential_id: str) -> None:
        if not credential_id:
            return
        await self._backend.delete_user_secret(
            self.credential_secret_key(credential_id),
            user_id=self.user_id,
            bundle_id=self.bundle_id,
        )


__all__ = [
    "ACCOUNT_INDEX_KEY",
    "AccountStorageUnavailable",
    "ACCOUNT_KEY_PREFIX",
    "CREDENTIAL_KEY_PREFIX",
    "CredentialUnreadable",
    "DelegatedToKdcubeStore",
    "UserConfigurationStore",
    "account_id_for",
    "credential_id_for",
    "safe_segment",
]
