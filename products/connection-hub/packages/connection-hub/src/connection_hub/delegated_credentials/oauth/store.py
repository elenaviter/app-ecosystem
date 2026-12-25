# SPDX-License-Identifier: MIT
# Copyright (c) 2026 Elena Viter

"""OAuth protocol state and durable authority composition.

Authorization codes and consent handoffs are short-lived, run-bound Redis
records. Long-lived clients, refresh generations, and access bindings delegate
to the configured authority store. Redis remains the live migration source
until an explicit migration and cutover supplies PostgreSQL authority.
"""
from __future__ import annotations

import hashlib
import json
import secrets
import time
from typing import Any, Dict, List, Mapping, Optional

from connection_hub.authority_inventory import delegation_edges_provenance, delegation_provenance

from connection_hub.delegated_credentials.oauth.authority_store import (
    OAuthAuthorityStore,
    RefreshCardIncarnationMoved,
    RefreshTokenReuseDetected,
    RefreshTokenState,
)
from connection_hub.delegated_credentials.oauth.clients import (
    DYNAMIC_CLIENT_ID_PREFIX,
    public_native_grant_types,
)
from connection_hub.delegated_credentials.resource_operations import (
    normalize_resource_grants,
    normalize_resource_operations,
    project_legacy_operations,
)

# Authorization codes are exchanged immediately by the client.
AUTH_CODE_TTL_SECONDS = 60

# Generous refresh lifetime: a routine may run daily or only occasionally and
# must still be able to refresh rather than re-consent.
REFRESH_TTL_SECONDS = 180 * 24 * 3600

# DCR client registrations carry a SLIDING TTL: every read re-arms it, so a
# connector in use never expires, while abandoned registrations (every retried
# `claude mcp add` mints a fresh dcr-* client) age out instead of accumulating
# forever. Must comfortably outlive REFRESH_TTL_SECONDS - a valid refresh token
# must never point at an expired client record.
CLIENT_TTL_SECONDS = 210 * 24 * 3600

# Consent CSRF tokens live only for the duration a human spends on the screen.
CSRF_TTL_SECONDS = 600

# A Connection Hub card-editor consent is a browser handoff rather than an
# inline form. Its opaque draft id carries no authority by itself and lives
# only long enough for the owner to review and save the card.
CONSENT_DRAFT_TTL_SECONDS = 15 * 60


_ATOMIC_GETDEL = """
local value = redis.call('GET', KEYS[1])
if not value then
    return nil
end
redis.call('DEL', KEYS[1])
return value
"""

_ATOMIC_GET_AND_EXPIRE = """
local value = redis.call('GET', KEYS[1])
if not value then
    return nil
end
redis.call('EXPIRE', KEYS[1], ARGV[1])
return value
"""

_ATOMIC_ROTATE_REFRESH_TOKEN = """
local current = redis.call('GET', KEYS[1])
if not current then
    return 0
end
if current ~= ARGV[1] then
    return -1
end
if redis.call('EXISTS', KEYS[2]) == 1 then
    return -2
end
redis.call('DEL', KEYS[1])
redis.call('SETEX', KEYS[2], ARGV[3], ARGV[2])
return 1
"""

_ATOMIC_ROLLBACK_REFRESH_TOKEN_ROTATION = """
local prior = redis.call('GET', KEYS[1])
if prior then
    return -1
end
local replacement = redis.call('GET', KEYS[2])
if not replacement then
    return 0
end
if replacement ~= ARGV[2] then
    return -2
end
local ttl = redis.call('TTL', KEYS[2])
if ttl <= 0 then
    return -3
end
redis.call('DEL', KEYS[2])
redis.call('SETEX', KEYS[1], ttl, ARGV[1])
return 1
"""


class GrantStoreUnavailable(RuntimeError):
    """The shared OAuth state store could not complete an operation."""

    def __init__(self, operation: str):
        self.operation = str(operation or "unknown")
        super().__init__(f"OAuth grant store unavailable during {self.operation}")


class GrantStore:
    def __init__(
        self,
        redis: Any,
        tenant: str,
        project: str,
        *,
        auth_code_ttl: int = AUTH_CODE_TTL_SECONDS,
        refresh_ttl: int = REFRESH_TTL_SECONDS,
        authority_store: OAuthAuthorityStore | None = None,
    ):
        self._r = redis
        self._tenant = tenant
        self._project = project
        self._auth_code_ttl = auth_code_ttl
        self._refresh_ttl = refresh_ttl
        self._authority_store = authority_store

    async def _redis_call(
        self,
        operation: str,
        method_name: str,
        *args: Any,
        **kwargs: Any,
    ) -> Any:
        try:
            method = getattr(self._r, method_name)
            return await method(*args, **kwargs)
        except GrantStoreUnavailable:
            raise
        except Exception as exc:
            raise GrantStoreUnavailable(operation) from exc

    async def _authority_call(
        self,
        operation: str,
        method_name: str,
        *args: Any,
        **kwargs: Any,
    ) -> Any:
        if self._authority_store is None:
            raise GrantStoreUnavailable(f"{operation}.authority_not_configured")
        try:
            method = getattr(self._authority_store, method_name)
            return await method(*args, **kwargs)
        except RefreshTokenReuseDetected:
            raise
        except RefreshCardIncarnationMoved:
            raise
        except GrantStoreUnavailable:
            raise
        except Exception as exc:
            raise GrantStoreUnavailable(operation) from exc

    def _key(self, kind: str, token: str) -> str:
        return f"{self._tenant}:{self._project}:kdcube:oauth:{kind}:{token}"

    # --------------------------- authorization codes ---------------------------

    async def create_auth_code(
        self,
        *,
        client_id: str,
        redirect_uri: str,
        code_challenge: str,
        sub: str,
        scopes: List[str],
        operations: Optional[List[str]] = None,
        resource_grants: Optional[Mapping[str, Any]] = None,
        resource_operations: Optional[Mapping[str, Any]] = None,
        resource: Optional[str] = None,
        registry_access_id: str = "",
        card_kind: str = "",
        identity_scope: str = "",
        credential: Optional[Dict[str, Any]] = None,
        grantor_authority: Optional[Dict[str, Any]] = None,
        delegation_edges: Optional[List[Dict[str, Any]]] = None,
        named_services: Optional[Dict[str, Any]] = None,
        named_service_operations: Any = None,
        catalog_version: str = "",
        account_scope: Optional[Dict[str, Any]] = None,
        client_metadata: Optional[Dict[str, Any]] = None,
        properties: Optional[Mapping[str, Any]] = None,
        card_label: str = "",
        invocation_policies: Optional[Mapping[str, Any]] = None,
        expected_card_revision: Optional[int] = None,
    ) -> str:
        code = secrets.token_urlsafe(32)
        operation_map = (
            normalize_resource_operations(resource_operations)
            if resource_operations is not None
            else project_legacy_operations(
                {resource or "": scopes} if resource else {}, operations or []
            )
        )
        grant_map = normalize_resource_grants(resource_grants)
        if not grant_map and resource:
            grant_map = normalize_resource_grants({resource: scopes})
        payload = {
            "client_id": client_id,
            "redirect_uri": redirect_uri,
            "code_challenge": code_challenge,
            "sub": sub,
            "scopes": scopes,
            "operations": list(operations or []),
            "resource_grants": {
                key: list(value) for key, value in grant_map.items()
            },
            "resource_operations": {
                key: list(value) for key, value in operation_map.items()
            },
            "resource": resource or "",
            "registry_access_id": str(registry_access_id or "").strip(),
            "card_kind": str(card_kind or "").strip(),
            "identity_scope": identity_scope or "",
            "credential": credential or {},
            "grantor_authority": delegation_provenance(grantor_authority),
            "delegation_edges": delegation_edges_provenance(delegation_edges),
            "named_services": named_services or {},
            # The operator's operation choice and the catalog generation it was
            # made against; carried to token exchange so the card is born with
            # an explicit selection rather than an absent one.
            "named_service_operations": named_service_operations,
            "catalog_version": catalog_version or "",
            # Per-account claim picks made on the consent screen; carried to
            # token exchange so the registry card is born with the binding.
            "account_scope": dict(account_scope or {}),
            "client_metadata": dict(client_metadata or {}),
            "properties": dict(properties or {}),
            "card_label": str(card_label or "").strip(),
            "invocation_policies": (
                dict(invocation_policies)
                if invocation_policies is not None
                else None
            ),
        }
        if expected_card_revision is not None:
            payload["expected_card_revision"] = int(expected_card_revision)
        await self._redis_call(
            "authorization_code.create",
            "setex",
            self._key("code", code),
            self._auth_code_ttl,
            json.dumps(payload),
        )
        return code

    async def consume_auth_code(self, code: str) -> Optional[Dict[str, Any]]:
        raw = await self._redis_call(
            "authorization_code.consume",
            "eval",
            _ATOMIC_GETDEL,
            1,
            self._key("code", code),
        )
        if raw is None:
            return None
        try:
            payload = json.loads(raw)
        except Exception:
            return None
        return payload if isinstance(payload, dict) else None

    # ----------------------------- refresh tokens -----------------------------

    async def create_refresh_token(
        self,
        *,
        client_id: str,
        sub: str,
        scopes: List[str],
        operations: Optional[List[str]] = None,
        resource_grants: Optional[Mapping[str, Any]] = None,
        resource_operations: Optional[Mapping[str, Any]] = None,
        resource: Optional[str] = None,
        identity_scope: str = "",
        credential: Optional[Dict[str, Any]] = None,
        grantor_authority: Optional[Dict[str, Any]] = None,
        delegation_edges: Optional[List[Dict[str, Any]]] = None,
        named_services: Optional[Dict[str, Any]] = None,
        registry_access_id: str = "",
        card_kind: str = "",
        client_metadata: Optional[Dict[str, Any]] = None,
        cap_expires_at: Optional[int] = None,
        card_revision: int = 0,
    ) -> str:
        """Issue a refresh token. W585: ``cap_expires_at`` (the Card's absolute
        deadline, epoch seconds) and ``card_revision`` are stored on the new
        family by the SQL authority; the Redis fallback bounds the TTL by the
        cap. A cap already passed issues nothing (``refresh_cap_passed``)."""
        if cap_expires_at is not None and (type(cap_expires_at) is not int or cap_expires_at <= 0):
            raise ValueError("refresh_cap_invalid")
        if type(card_revision) is not int or card_revision < 0:
            raise ValueError("refresh_card_revision_invalid")
        ttl = int(self._refresh_ttl)
        if cap_expires_at is not None:
            remaining = cap_expires_at - int(time.time())
            if remaining <= 0:
                raise ValueError("refresh_cap_passed")
            ttl = min(ttl, remaining)
        rt = secrets.token_urlsafe(40)
        operation_map = (
            normalize_resource_operations(resource_operations)
            if resource_operations is not None
            else project_legacy_operations(
                {resource or "": scopes} if resource else {}, operations or []
            )
        )
        grant_map = normalize_resource_grants(resource_grants)
        if not grant_map and resource:
            grant_map = normalize_resource_grants({resource: scopes})
        payload = {
            "registry_access_id": str(registry_access_id or "").strip(),
            "card_kind": str(card_kind or "").strip(),
            "client_id": client_id,
            "sub": sub,
            "scopes": scopes,
            "operations": list(operations or []),
            "resource_grants": {
                key: list(value) for key, value in grant_map.items()
            },
            "resource_operations": {
                key: list(value) for key, value in operation_map.items()
            },
            "resource": resource or "",
            "identity_scope": identity_scope or "",
            "credential": credential or {},
            "grantor_authority": delegation_provenance(grantor_authority),
            "delegation_edges": delegation_edges_provenance(delegation_edges),
            "named_services": named_services or {},
            "client_metadata": dict(client_metadata or {}),
        }
        if self._authority_store is not None:
            return await self._authority_call(
                "refresh_token.create",
                "create_refresh_token",
                payload,
                ttl_seconds=self._refresh_ttl,
                **({"cap_expires_at": cap_expires_at} if cap_expires_at is not None else {}),
                **({"card_revision": card_revision} if card_revision else {}),
            )
        await self._redis_call(
            "refresh_token.create",
            "setex",
            self._key("refresh", rt),
            ttl,
            json.dumps(payload),
        )
        return rt

    async def get_refresh_token_state(
        self,
        refresh_token: str,
        *,
        refresh_request_fingerprint: str = "",
    ) -> Optional[RefreshTokenState]:
        """The live generation, or the consumed one a retried refresh replaces (W408).

        ``refresh_request_fingerprint`` binds a retry to the request it
        retries (``authority_store.refresh_request_fingerprint``). Only the
        durable authority store recognises a retry. Without it, or on the
        legacy Redis path, a consumed token is reuse as always.
        """

        token = str(refresh_token or "").strip()
        if not token:
            return None
        if self._authority_store is not None:
            if refresh_request_fingerprint:
                return await self._authority_call(
                    "refresh_token.read",
                    "get_refresh_token_state",
                    token,
                    refresh_request_fingerprint=refresh_request_fingerprint,
                )
            return await self._authority_call(
                "refresh_token.read",
                "get_refresh_token_state",
                token,
            )
        raw = await self._redis_call(
            "refresh_token.read",
            "get",
            self._key("refresh", token),
        )
        if raw is None:
            return None
        try:
            payload = json.loads(raw)
        except Exception:
            return None
        if not isinstance(payload, dict):
            return None
        return RefreshTokenState(token=token, raw=raw, record=payload)

    async def validate_refresh_token(self, refresh_token: str) -> Optional[Dict[str, Any]]:
        state = await self.get_refresh_token_state(refresh_token)
        return dict(state.record) if state is not None else None

    async def revoke_refresh_token(self, refresh_token: str) -> bool:
        token = str(refresh_token or "").strip()
        if not token:
            return False
        if self._authority_store is not None:
            return bool(
                await self._authority_call(
                    "refresh_token.revoke",
                    "revoke_refresh_token",
                    token,
                )
            )
        return bool(
            await self._redis_call(
                "refresh_token.revoke",
                "delete",
                self._key("refresh", token),
            )
        )

    @property
    def redis(self) -> Any:
        return self._r

    @property
    def refresh_ttl(self) -> int:
        return self._refresh_ttl

    @property
    def profile_devices(self) -> Any:
        """Return the durable profile-device authority for host adapters."""

        authority = self._authority_store
        profile_devices = getattr(authority, "profile_devices", None)
        if profile_devices is None:
            raise GrantStoreUnavailable("profile_devices.authority_not_configured")
        return profile_devices

    # ------------------------------ consent CSRF ------------------------------

    async def create_csrf_token(
        self,
        sub: str,
        *,
        context: Optional[Dict[str, Any]] = None,
    ) -> str:
        """Mint a single-use CSRF token bound to the user and consent context."""
        token = secrets.token_urlsafe(32)
        await self._redis_call(
            "consent_csrf.create",
            "setex",
            self._key("csrf", token),
            CSRF_TTL_SECONDS,
            json.dumps({"sub": sub, "context": dict(context or {})}),
        )
        return token

    async def consume_csrf_token(self, token: Optional[str], sub: str) -> bool:
        """True iff ``token`` exists, is bound to ``sub``, and was not used before."""
        ok, _reason = await self.consume_csrf_token_with_reason(token, sub)
        return ok

    async def consume_csrf_token_with_reason(self, token: Optional[str], sub: str) -> tuple[bool, str]:
        """Consume a CSRF token and return a non-secret diagnostic reason."""
        ok, reason, _context = await self.consume_csrf_token_context(token, sub)
        return ok, reason

    async def consume_csrf_token_context(
        self,
        token: Optional[str],
        sub: str,
    ) -> tuple[bool, str, Dict[str, Any]]:
        """Consume a CSRF token and return its server-authored consent context."""
        if not token:
            return False, "missing", {}
        raw = await self._redis_call(
            "consent_csrf.consume",
            "eval",
            _ATOMIC_GETDEL,
            1,
            self._key("csrf", token),
        )
        if raw is None:
            return False, "not_found", {}
        try:
            payload = json.loads(raw)
            stored_sub = payload.get("sub")
        except Exception:
            return False, "malformed_record", {}
        if stored_sub != sub:
            return False, "subject_mismatch", {}
        context = payload.get("context")
        return True, "ok", dict(context) if isinstance(context, dict) else {}

    # --------------------------- consent drafts ---------------------------

    @staticmethod
    def _subject_context(
        raw: Any,
        *,
        sub: str,
    ) -> tuple[bool, str, Dict[str, Any]]:
        if raw is None:
            return False, "not_found", {}
        try:
            payload = json.loads(raw)
        except Exception:
            return False, "malformed_record", {}
        if not isinstance(payload, dict):
            return False, "malformed_record", {}
        if payload.get("sub") != sub:
            return False, "subject_mismatch", {}
        context = payload.get("context")
        if not isinstance(context, dict):
            return False, "malformed_record", {}
        return True, "ok", dict(context)

    async def create_consent_draft(
        self,
        sub: str,
        *,
        context: Optional[Dict[str, Any]] = None,
    ) -> str:
        """Create an opaque, owner-bound handoff into the card editor."""

        token = secrets.token_urlsafe(32)
        await self._redis_call(
            "consent_draft.create",
            "setex",
            self._key("consent-draft", token),
            CONSENT_DRAFT_TTL_SECONDS,
            json.dumps({"sub": sub, "context": dict(context or {})}),
        )
        return token

    async def read_consent_draft_context(
        self,
        token: Optional[str],
        sub: str,
    ) -> tuple[bool, str, Dict[str, Any]]:
        """Read a draft for rendering without consuming its one decision."""

        if not token:
            return False, "missing", {}
        raw = await self._redis_call(
            "consent_draft.read",
            "get",
            self._key("consent-draft", token),
        )
        return self._subject_context(raw, sub=sub)

    async def consume_consent_draft_context(
        self,
        token: Optional[str],
        sub: str,
    ) -> tuple[bool, str, Dict[str, Any]]:
        """Consume the single approve-or-deny decision for a draft."""

        if not token:
            return False, "missing", {}
        raw = await self._redis_call(
            "consent_draft.consume",
            "eval",
            _ATOMIC_GETDEL,
            1,
            self._key("consent-draft", token),
        )
        return self._subject_context(raw, sub=sub)

    # ------------------------- dynamic client registration -------------------------

    async def register_client(
        self,
        *,
        redirect_uris: List[str],
        grant_types: Optional[List[str]] = None,
        application_type: str = "native",
        metadata: Optional[Dict[str, Any]] = None,
    ) -> Dict[str, Any]:
        client_id = DYNAMIC_CLIENT_ID_PREFIX + secrets.token_urlsafe(16)
        record = {
            "client_id": client_id,
            "redirect_uris": list(redirect_uris),
            # W414: a public native client always holds the device grant.
            "grant_types": public_native_grant_types(
                grant_types,
                application_type=application_type,
                token_endpoint_auth_method="none",
            ),
            "token_endpoint_auth_method": "none",
            "application_type": application_type,
            "metadata": metadata or {},
        }
        if self._authority_store is not None:
            return await self._authority_call(
                "dynamic_client.register",
                "register_client",
                record,
                ttl_seconds=CLIENT_TTL_SECONDS,
            )
        # Sliding TTL (see CLIENT_TTL_SECONDS): long-lived for a connector in
        # use, finite for the registration junk repeated reconnects leave.
        await self._redis_call(
            "dynamic_client.register",
            "setex",
            self._key("client", client_id),
            CLIENT_TTL_SECONDS,
            json.dumps(record),
        )
        return record

    async def card_continuity_proven(
        self,
        *,
        refresh_token: str,
        client_id: str,
        access_id: str,
    ) -> bool:
        """Whether the refresh token proves the requester held this Card (W414).

        Only the durable PostgreSQL authority keeps every generation of a
        family. The Redis migration source has no generation records, so it
        answers "not proven" for every request and fails closed: on that
        backend no device login re-authorizes an existing Card.
        """

        if self._authority_store is None:
            return False
        return await self._authority_call(
            "device.card_continuity",
            "card_continuity_proven",
            refresh_token=refresh_token,
            client_id=client_id,
            access_id=access_id,
        )

    async def get_client_record(self, client_id: str) -> Optional[Dict[str, Any]]:
        if self._authority_store is not None:
            return await self._authority_call(
                "dynamic_client.read",
                "get_client_record",
                client_id,
                ttl_seconds=CLIENT_TTL_SECONDS,
            )
        raw = await self._redis_call(
            "dynamic_client.read",
            "eval",
            _ATOMIC_GET_AND_EXPIRE,
            1,
            self._key("client", client_id),
            CLIENT_TTL_SECONDS,
        )
        if raw is None:
            return None
        try:
            payload = json.loads(raw)
        except Exception:
            return None
        return payload if isinstance(payload, dict) else None

    # ----------------------- client metadata documents -----------------------

    def _client_metadata_key(self, client_id: str) -> str:
        digest = hashlib.sha256(client_id.encode("utf-8")).hexdigest()
        return self._key("client-metadata", digest)

    async def cache_client_metadata_document(
        self,
        client_id: str,
        client: Dict[str, Any],
        *,
        ttl_seconds: int,
    ) -> None:
        payload = {"status": "ok", "client": dict(client or {})}
        await self._redis_call(
            "client_metadata.cache",
            "setex",
            self._client_metadata_key(client_id),
            max(1, int(ttl_seconds)),
            json.dumps(payload),
        )

    async def get_client_metadata_cache(self, client_id: str) -> Optional[Dict[str, Any]]:
        raw = await self._redis_call(
            "client_metadata.read",
            "get",
            self._client_metadata_key(client_id),
        )
        if raw is None:
            return None
        try:
            payload = json.loads(raw)
        except Exception:
            return None
        return payload if isinstance(payload, dict) else None

    async def delete_client_metadata_cache(self, client_id: str) -> bool:
        return bool(
            await self._redis_call(
                "client_metadata.delete",
                "delete",
                self._client_metadata_key(client_id),
            )
        )

    async def rotate_refresh_token(
        self,
        refresh_token: str,
        *,
        scopes: Optional[List[str]] = None,
        operations: Optional[List[str]] = None,
        resource_grants: Optional[Mapping[str, Any]] = None,
        resource_operations: Optional[Mapping[str, Any]] = None,
        resource: Optional[str] = None,
        card_kind: Optional[str] = None,
        state: Optional[RefreshTokenState] = None,
        refresh_request_fingerprint: str = "",
        expires_at_cap: Optional[int] = None,
        card_incarnation: Optional[int] = None,
    ) -> Optional[str]:
        """Rotate a refresh token and persist any freshly resolved authority.

        Pointer-backed callers resolve the current grant card before rotation.
        Their replacement record keeps that live snapshot for observability and
        consistency, while the pointer remains the authority on every use.

        W585: ``expires_at_cap`` (the Card's absolute deadline) bounds the
        successor. On the SQL authority it is combined with the family's own
        stored cap, and ``card_incarnation`` is checked, in the successor's
        transaction. The Redis fallback has no family rows: it bounds the
        successor's TTL by the cap and cannot check an incarnation.
        """
        token = str(refresh_token or "").strip()
        if expires_at_cap is not None and (type(expires_at_cap) is not int or expires_at_cap <= 0):
            raise ValueError("refresh_cap_invalid")
        current = state or await self.get_refresh_token_state(
            token, refresh_request_fingerprint=refresh_request_fingerprint
        )
        if current is None:
            return None
        if current.token != token:
            raise ValueError("refresh token state does not match the token being rotated")

        rec = current.record
        replacement = {
            "registry_access_id": str(rec.get("registry_access_id") or "").strip(),
            "card_kind": (
                str(rec.get("card_kind") or "").strip()
                if card_kind is None
                else str(card_kind or "").strip()
            ),
            "client_id": rec["client_id"],
            "sub": rec["sub"],
            "scopes": list(rec.get("scopes") or []) if scopes is None else list(scopes),
            "operations": (
                list(rec.get("operations") or [])
                if operations is None
                else list(operations)
            ),
            "resource_grants": (
                dict(rec.get("resource_grants") or {})
                if resource_grants is None
                else {
                    key: list(value)
                    for key, value in normalize_resource_grants(
                        resource_grants
                    ).items()
                }
            ),
            "resource_operations": (
                dict(rec.get("resource_operations") or {})
                if resource_operations is None
                else {
                    key: list(value)
                    for key, value in normalize_resource_operations(
                        resource_operations
                    ).items()
                }
            ),
            "resource": (
                rec.get("resource") or ""
                if resource is None
                else str(resource or "").strip()
            ),
            "identity_scope": rec.get("identity_scope") or "",
            "credential": rec.get("credential") or {},
            "grantor_authority": delegation_provenance(rec.get("grantor_authority")),
            "delegation_edges": delegation_edges_provenance(rec.get("delegation_edges")),
            "named_services": rec.get("named_services") or {},
            "client_metadata": dict(rec.get("client_metadata") or {}),
        }
        if rec.get("resources"):
            # An original-exchange family (W676) names its plan's Card selectors
            # here; the refresh reads them, so rotation keeps them and the
            # family never narrows after its first refresh (W929).
            replacement["resources"] = [str(value) for value in rec.get("resources") or () if str(value or "").strip()]
        encoded_replacement = json.dumps(replacement)

        if self._authority_store is not None:
            return await self._authority_call(
                "refresh_token.rotate",
                "rotate_refresh_token",
                token,
                replacement,
                ttl_seconds=self._refresh_ttl,
                expected_generation=current.raw,
                **(
                    {"refresh_request_fingerprint": refresh_request_fingerprint}
                    if refresh_request_fingerprint
                    else {}
                ),
                **({"expires_at_cap": expires_at_cap} if expires_at_cap is not None else {}),
                **({"card_incarnation": card_incarnation} if card_incarnation is not None else {}),
            )

        redis_ttl = int(self._refresh_ttl)
        if expires_at_cap is not None:
            remaining = expires_at_cap - int(time.time())
            if remaining <= 0:
                return None  # refresh_cap_passed: no successor
            redis_ttl = min(redis_ttl, remaining)

        # A generated-token collision must not consume the old token. The Lua
        # transition checks the replacement key before deleting the old key.
        for _attempt in range(3):
            new_token = secrets.token_urlsafe(40)
            if new_token == token:
                continue
            result = await self._redis_call(
                "refresh_token.rotate",
                "eval",
                _ATOMIC_ROTATE_REFRESH_TOKEN,
                2,
                self._key("refresh", token),
                self._key("refresh", new_token),
                current.raw,
                encoded_replacement,
                redis_ttl,
            )
            code = int(result)
            if code == 1:
                return new_token
            if code in {0, -1}:
                return None
            if code != -2:
                raise GrantStoreUnavailable("refresh_token.rotate")
        raise GrantStoreUnavailable("refresh_token.rotate")

    async def rollback_refresh_token_rotation(
        self,
        refresh_token: str,
        replacement_token: str,
        *,
        state: RefreshTokenState,
    ) -> bool:
        """Restore a consumed token after its replacement was not delivered.

        This is a conditional compensation, not a general token revival. Both
        generations must still be exactly the transition represented by
        ``state``; otherwise the newer authority decision wins.
        """

        token = str(refresh_token or "").strip()
        replacement = str(replacement_token or "").strip()
        if (
            not token
            or not replacement
            or token == replacement
            or state.token != token
        ):
            return False
        replacement_state = await self.get_refresh_token_state(replacement)
        if replacement_state is None:
            return False
        binding_fields = (
            "registry_access_id",
            "card_kind",
            "client_id",
            "sub",
            "identity_scope",
        )
        if any(
            str(state.record.get(field) or "")
            != str(replacement_state.record.get(field) or "")
            for field in binding_fields
        ):
            return False

        if self._authority_store is not None:
            return bool(
                await self._authority_call(
                    "refresh_token.rotation_rollback",
                    "rollback_refresh_token_rotation",
                    token,
                    replacement,
                    expected_generation=state.raw,
                    expected_replacement_generation=replacement_state.raw,
                )
            )

        result = await self._redis_call(
            "refresh_token.rotation_rollback",
            "eval",
            _ATOMIC_ROLLBACK_REFRESH_TOKEN_ROTATION,
            2,
            self._key("refresh", token),
            self._key("refresh", replacement),
            state.raw,
            replacement_state.raw,
        )
        code = int(result)
        if code == 1:
            return True
        if code in {0, -1, -2, -3}:
            return False
        raise GrantStoreUnavailable("refresh_token.rotation_rollback")

    # ---------------------- access-token operation grant ----------------------

    def _agrant_key(self, access_token: str) -> str:
        digest = hashlib.sha256(access_token.encode("utf-8")).hexdigest()
        return self._key("agrant", digest)

    async def bind_access_grant(
        self,
        access_token: str,
        operations: List[str],
        ttl_seconds: int,
        *,
        credential: Optional[Dict[str, Any]] = None,
        grantor_authority: Optional[Dict[str, Any]] = None,
        delegation_edges: Optional[List[Dict[str, Any]]] = None,
        named_services: Optional[Dict[str, Any]] = None,
        resource_grants: Optional[Mapping[str, Any]] = None,
        resource_operations: Optional[Mapping[str, Any]] = None,
        registry_access_id: str = "",
    ) -> None:
        """Record the consented operation allowlist and credential envelope for a token.

        ``registry_access_id`` makes the binding a POINTER: the guard resolves
        the registry card live, so card edits (extend/narrow/revoke) apply to
        this bearer immediately. A binding without it stays a legacy snapshot."""
        payload: Dict[str, Any] = {
            "operations": list(operations or []),
            "resource_grants": {
                key: list(value)
                for key, value in (
                    normalize_resource_grants(resource_grants)
                    if resource_grants is not None
                    else normalize_resource_grants(
                        (credential or {}).get("attrs", {}).get("resource_grants", {})
                        if isinstance((credential or {}).get("attrs"), Mapping)
                        else {}
                    )
                ).items()
            },
            "resource_operations": {
                key: list(value)
                for key, value in (
                    normalize_resource_operations(resource_operations)
                    if resource_operations is not None
                    else normalize_resource_operations(
                        (credential or {}).get("attrs", {}).get("resource_operations", {})
                        if isinstance((credential or {}).get("attrs"), Mapping)
                        else {}
                    )
                ).items()
            },
            "credential": credential or {},
            "grantor_authority": delegation_provenance(grantor_authority),
            "delegation_edges": delegation_edges_provenance(delegation_edges),
            "named_services": named_services or {},
        }
        if str(registry_access_id or "").strip():
            payload["registry_access_id"] = str(registry_access_id).strip()
        if self._authority_store is not None:
            await self._authority_call(
                "access_grant.bind",
                "bind_access_grant",
                access_token,
                payload,
                ttl_seconds=max(1, int(ttl_seconds)),
            )
            return
        await self._redis_call(
            "access_grant.bind",
            "setex",
            self._agrant_key(access_token),
            max(1, int(ttl_seconds)),
            json.dumps(payload),
        )

    async def extend_access_grant(self, access_token: str, ttl_seconds: int) -> bool:
        """Give a live binding ``ttl_seconds`` more of life. False when the
        binding is gone: an expired credential is reissued, never revived."""
        token = str(access_token or "").strip()
        if not token:
            return False
        if self._authority_store is not None:
            return bool(
                await self._authority_call(
                    "access_grant.extend",
                    "extend_access_grant",
                    token,
                    max(1, int(ttl_seconds)),
                )
            )
        return bool(
            await self._redis_call(
                "access_grant.extend",
                "expire",
                self._agrant_key(token),
                max(1, int(ttl_seconds)),
            )
        )

    async def extend_refresh_token(self, refresh_token: str, ttl_seconds: int) -> bool:
        """Give a live refresh token ``ttl_seconds`` more of life, so a
        connected client keeps refreshing without reconnecting."""
        token = str(refresh_token or "").strip()
        if not token:
            return False
        if self._authority_store is not None:
            return bool(
                await self._authority_call(
                    "refresh.extend",
                    "extend_refresh_token",
                    token,
                    max(1, int(ttl_seconds)),
                )
            )
        return bool(
            await self._redis_call(
                "refresh.extend",
                "expire",
                self._key("refresh", token),
                max(1, int(ttl_seconds)),
            )
        )

    async def revoke_access_grant_by_digest(self, token_sha256: str) -> str:
        """W582: revoke one pinned access binding by the digest it is stored under.

        Replay-stable outcome: SQL reports ``revoked`` or ``absent``; the Redis
        fallback cannot tell a revoked key from an expired one, so it reports
        ``unbound`` whenever the key is gone after the call.
        """
        digest = str(token_sha256 or "").strip().lower()
        if len(digest) != 64 or any(c not in "0123456789abcdef" for c in digest):
            raise ValueError("token_sha256_invalid")
        if self._authority_store is not None:
            return str(await self._authority_call("access_grant.revoke_by_digest",
                                                  "revoke_access_grant_by_digest", digest))
        # The Redis key is already sha256(token) (_agrant_key).
        await self._redis_call("access_grant.revoke_by_digest", "delete", self._key("agrant", digest))
        return "unbound"

    async def set_card_credentials_expiry(self, registry_access_id: str, expires_at: int, *,
                                          card_revision: int = 0, moves_with_use: bool = False) -> str:
        """W582: one absolute deadline for a Card's live OAuth credentials (SQL authority only).

        W585: ``card_revision`` is the committed Card revision that set it; the
        family's cap never moves back to an older revision's deadline. ``moves_with_use``: the deadline is no cap, and
        every later renewal moves it on.
        """
        if self._authority_store is None:
            raise GrantStoreUnavailable("card_credentials.set_expiry.authority_not_configured")
        return str(
            await self._authority_call(
                "card_credentials.set_expiry",
                "set_card_credentials_expiry",
                str(registry_access_id or "").strip(),
                int(expires_at),
                card_revision=int(card_revision),
                moves_with_use=moves_with_use,
            )
        )

    async def card_credentials_live(self, registry_access_id: str) -> bool:
        """Read-only: does one Card still hold a live OAuth credential (SQL authority only)."""
        return bool(
            await self._authority_call(
                "card_credentials.live",
                "card_credentials_live",
                str(registry_access_id or "").strip(),
            )
        )

    async def card_credentials_fixed_end(self, registry_access_id: str) -> int | None:
        """Read-only: when one Card's credentials end for good; ``None``: a live one has no fixed end.

        Only the SQL authority keeps such an end, so without one there is none.
        """
        if self._authority_store is None:
            return None
        return await self._authority_call(
            "card_credentials.fixed_end", "card_credentials_fixed_end", str(registry_access_id or "").strip())

    async def revoke_access_grant(self, access_token: str) -> bool:
        token = str(access_token or "").strip()
        if not token:
            return False
        if self._authority_store is not None:
            return bool(
                await self._authority_call(
                    "access_grant.revoke",
                    "revoke_access_grant",
                    token,
                )
            )
        return bool(
            await self._redis_call(
                "access_grant.revoke",
                "delete",
                self._agrant_key(token),
            )
        )

    async def extend_card_credentials(
        self,
        registry_access_id: str,
        ttl_seconds: int,
    ) -> bool:
        if self._authority_store is None:
            raise GrantStoreUnavailable(
                "card_credentials.extend.authority_not_configured"
            )
        return bool(
            await self._authority_call(
                "card_credentials.extend",
                "extend_card_credentials",
                str(registry_access_id or "").strip(),
                max(1, int(ttl_seconds)),
            )
        )

    async def revoke_card_credentials(self, registry_access_id: str) -> bool:
        if self._authority_store is None:
            raise GrantStoreUnavailable(
                "card_credentials.revoke.authority_not_configured"
            )
        return bool(
            await self._authority_call(
                "card_credentials.revoke",
                "revoke_card_credentials",
                str(registry_access_id or "").strip(),
            )
        )

    async def get_access_grant_record(self, access_token: str) -> Optional[Dict[str, Any]]:
        """Grant metadata bound to ``access_token`` (None if no grant record)."""
        if self._authority_store is not None:
            return await self._authority_call(
                "access_grant.read",
                "get_access_grant_record",
                access_token,
            )
        raw = await self._redis_call(
            "access_grant.read",
            "get",
            self._agrant_key(access_token),
        )
        if raw is None:
            return None
        try:
            payload = json.loads(raw)
        except Exception:
            return None
        return payload if isinstance(payload, dict) else None

    async def get_access_grant(self, access_token: str) -> Optional[List[str]]:
        """The consented operations bound to ``access_token`` (None if no grant record)."""
        payload = await self.get_access_grant_record(access_token)
        if payload is None:
            return None
        try:
            return list(payload.get("operations") or [])
        except Exception:
            return None
