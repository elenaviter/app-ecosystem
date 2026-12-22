"""Connection Hub edge storage and principal resolution helpers.

Connection Hub stores one graph primitive: an edge between two authority
identities. A same-principal link and an authorization delegation are not
separate storage models; they are different edge views:

- identity family resolution asks which identities are connected;
- boundary authorization asks whether the actor can be represented in the
  authority required by the boundary and which grants are delegated.
"""

from __future__ import annotations

import hashlib
import json
import secrets
import time
from pathlib import Path
from typing import Any, Mapping, Optional


EDGE_SCHEMA = "connection_hub.edge.v1"
EDGE_CHALLENGE_SCHEMA = "connection_hub.edge_challenge.v1"
EDGE_RELATIONSHIP_DELEGATES_TO = "delegates_to"
PLATFORM_AUTHORITY_ID = "platform"
# A subject of these providers is one account everywhere, whichever bot proved it, so a person keeps one of them and it
# belongs to one person. An OIDC subject is only unique within its issuer and is not listed.
ONE_ACCOUNT_PROVIDERS = frozenset({"telegram"})
OPEN_CHALLENGE_STATUSES = frozenset({"pending", "pending_target_claim", "claimed"})


class ConnectionEdgeStoreError(ValueError):
    """The durable connection-edge authority cannot be read safely."""


def _now() -> int:
    return int(time.time())


def _clean(value: Any) -> str:
    return str(value or "").strip()


def _safe_mapping(value: Any) -> dict[str, Any]:
    return dict(value) if isinstance(value, Mapping) else {}


def _safe_list(value: Any) -> list[str]:
    if value is None:
        return []
    if isinstance(value, str):
        return [item.strip() for item in value.replace(",", " ").split() if item.strip()]
    if isinstance(value, (list, tuple, set)):
        return [str(item).strip() for item in value if str(item).strip()]
    return []


def _identity_ref(authority_id: str, subject: str) -> str:
    authority = _clean(authority_id)
    sub = _clean(subject)
    return f"{authority}:{sub}" if authority and sub else ""


def _actor_user_id(provider: str, subject: str, metadata: Mapping[str, Any] | None = None) -> str:
    explicit = _clean(_safe_mapping(metadata).get("actor_user_id"))
    if explicit:
        return explicit
    provider = _clean(provider).lower()
    subject = _clean(subject)
    if not provider or not subject:
        return ""
    return f"{provider}_{subject}"


def _edge_id(
    *,
    from_authority_id: str,
    from_subject: str,
    to_authority_id: str,
    to_subject: str,
    relationship: str,
) -> str:
    raw = "|".join(
        [
            _clean(relationship) or EDGE_RELATIONSHIP_DELEGATES_TO,
            _identity_ref(from_authority_id, from_subject),
            _identity_ref(to_authority_id, to_subject),
        ]
    )
    return "edge_" + hashlib.sha256(raw.encode("utf-8")).hexdigest()[:32]


def _endpoint(
    *,
    authority_id: str,
    provider: str,
    subject: str,
    user_id: str = "",
    label: str = "",
    metadata: Mapping[str, Any] | None = None,
) -> dict[str, Any]:
    authority = _clean(authority_id) or _clean(provider).lower()
    provider_value = _clean(provider).lower() or authority
    subject_value = _clean(subject)
    user = _clean(user_id) or (
        subject_value if authority == PLATFORM_AUTHORITY_ID else _actor_user_id(provider_value, subject_value, metadata)
    )
    return {
        "authority_id": authority,
        "provider": provider_value,
        "subject": subject_value,
        "identity_ref": _identity_ref(authority, subject_value),
        "user_id": user,
        "label": _clean(label) or subject_value,
    }


def edge_actor(edge: Mapping[str, Any]) -> dict[str, Any]:
    return _safe_mapping(edge.get("from"))


def edge_target(edge: Mapping[str, Any]) -> dict[str, Any]:
    return _safe_mapping(edge.get("to"))


def edge_revision(edge: Mapping[str, Any]) -> int:
    """Monotonic durable revision, with a stable legacy-row fallback."""

    for field in ("store_revision", "updated_at", "created_at"):
        try:
            revision = int(edge.get(field) or 0)
        except (TypeError, ValueError):
            revision = 0
        if revision > 0:
            return revision
    return 1


class ConnectionEdgeStore:
    """Small JSON-backed Connection Hub edge store.

    The playground bundle uses JSON state, but callers should depend on this
    SDK contract rather than the filesystem shape. Production can later replace
    this with Postgres without changing API semantics.
    """

    def __init__(self, root: Path | str) -> None:
        self.root = Path(root)
        self.path = self.root / "connections" / "connection-edges.json"
        self.challenge_path = self.root / "connections" / "connection-edge-challenges.json"

    def _read(self) -> dict[str, Any]:
        if not self.path.exists():
            return {"version": 1, "schema": EDGE_SCHEMA, "edges": {}}
        try:
            parsed = json.loads(self.path.read_text(encoding="utf-8"))
        except Exception as exc:
            raise ConnectionEdgeStoreError("connection edge store is not valid JSON") from exc
        if not isinstance(parsed, dict):
            raise ConnectionEdgeStoreError("connection edge store must be an object")
        edges = parsed.get("edges")
        if not isinstance(edges, dict):
            raise ConnectionEdgeStoreError("connection edge store edges must be an object")
        parsed.setdefault("version", 1)
        parsed.setdefault("schema", EDGE_SCHEMA)
        try:
            revision = int(parsed.get("revision") or 0)
        except (TypeError, ValueError) as exc:
            raise ConnectionEdgeStoreError(
                "connection edge store revision must be an integer"
            ) from exc
        if revision < 0:
            raise ConnectionEdgeStoreError(
                "connection edge store revision must be non-negative"
            )
        parsed["revision"] = max(
            [revision, *(edge_revision(_safe_mapping(row)) for row in edges.values())]
        )
        return parsed

    @staticmethod
    def _advance_revision(data: dict[str, Any]) -> int:
        revision = int(data.get("revision") or 0) + 1
        data["revision"] = revision
        return revision

    def _write(self, data: Mapping[str, Any]) -> None:
        self.path.parent.mkdir(parents=True, exist_ok=True)
        tmp = self.path.with_name(f".{self.path.name}.{secrets.token_hex(8)}.tmp")
        try:
            tmp.write_text(json.dumps(data, indent=2, sort_keys=True), encoding="utf-8")
            tmp.replace(self.path)
        finally:
            tmp.unlink(missing_ok=True)

    def list_edges(
        self,
        *,
        target_user_id: str = "",
        source_authority_id: str = "",
        source_provider: str = "",
        source_subject: str = "",
        relationship: str = EDGE_RELATIONSHIP_DELEGATES_TO,
    ) -> list[dict[str, Any]]:
        target_user = _clean(target_user_id)
        source_authority = _clean(source_authority_id)
        provider = _clean(source_provider).lower()
        subject = _clean(source_subject)
        relation = _clean(relationship)
        data = self._read()
        rows = data.get("edges") if isinstance(data, dict) else {}
        out: list[dict[str, Any]] = []
        if isinstance(rows, dict):
            for raw in rows.values():
                edge = _safe_mapping(raw)
                source = edge_actor(edge)
                target = edge_target(edge)
                if relation and _clean(edge.get("relationship")) != relation:
                    continue
                if target_user and _clean(target.get("user_id")) != target_user:
                    continue
                if source_authority and _clean(source.get("authority_id")) != source_authority:
                    continue
                if provider and _clean(source.get("provider")).lower() != provider:
                    continue
                if subject and _clean(source.get("subject")) != subject:
                    continue
                if _clean(edge.get("status")) not in {"active", "linked"}:
                    continue
                out.append(edge)
        out.sort(
            key=lambda row: (
                _clean(edge_actor(row).get("provider")),
                _clean(edge_actor(row).get("subject")),
                _clean(edge_target(row).get("authority_id")),
            )
        )
        return out

    def upsert_edge(
        self,
        *,
        from_provider: str,
        from_subject: str,
        to_user_id: str,
        from_authority_id: str = "",
        to_authority_id: str = PLATFORM_AUTHORITY_ID,
        to_provider: str = PLATFORM_AUTHORITY_ID,
        relationship: str = EDGE_RELATIONSHIP_DELEGATES_TO,
        label: str = "",
        created_by: str = "",
        grants: Optional[list[str] | tuple[str, ...]] = None,
        constraints: Optional[Mapping[str, Any]] = None,
        proof: Optional[Mapping[str, Any]] = None,
        metadata: Optional[Mapping[str, Any]] = None,
        status: str = "active",
    ) -> dict[str, Any]:
        provider = _clean(from_provider).lower()
        subject = _clean(from_subject)
        target_user = _clean(to_user_id)
        source_authority = _clean(from_authority_id) or provider
        target_authority = _clean(to_authority_id) or PLATFORM_AUTHORITY_ID
        relation = _clean(relationship) or EDGE_RELATIONSHIP_DELEGATES_TO
        if not provider:
            raise ValueError("from_provider is required")
        if not subject:
            raise ValueError("from_subject is required")
        if not target_user or target_user == "anonymous":
            raise ValueError("to_user_id is required")

        data = self._read()
        rows = data.setdefault("edges", {})
        eid = _edge_id(
            from_authority_id=source_authority,
            from_subject=subject,
            to_authority_id=target_authority,
            to_subject=target_user,
            relationship=relation,
        )
        now = _now()
        previous = _safe_mapping(rows.get(eid)) if isinstance(rows, dict) else {}
        previous_target = edge_target(previous)
        previous_target_user = _clean(previous_target.get("user_id"))
        if previous_target_user and previous_target_user != target_user:
            raise ValueError("edge already targets another identity")
        if isinstance(rows, dict):
            for raw in rows.values():
                existing = _safe_mapping(raw)
                existing_source = edge_actor(existing)
                existing_target = edge_target(existing)
                if _clean(existing.get("status")) not in {"active", "linked"}:
                    continue
                if _clean(existing.get("relationship")) != relation:
                    continue
                if _clean(existing_source.get("authority_id")) != source_authority:
                    continue
                if _clean(existing_source.get("subject")) != subject:
                    continue
                if _clean(existing_target.get("authority_id")) != target_authority:
                    continue
                existing_user = _clean(existing_target.get("user_id"))
                if existing_user and existing_user != target_user:
                    raise ValueError("source identity already targets another identity")

        metadata_map = _safe_mapping(metadata) if metadata is not None else _safe_mapping(previous.get("metadata"))
        source = _endpoint(
            authority_id=source_authority,
            provider=provider,
            subject=subject,
            label=label,
            metadata=metadata_map,
        )
        target = _endpoint(
            authority_id=target_authority,
            provider=to_provider,
            subject=target_user,
            user_id=target_user,
            label="KDCube platform user",
        )
        row = {
            "schema": EDGE_SCHEMA,
            "edge_id": eid,
            "relationship": relation,
            "from": source,
            "to": target,
            "grants": _safe_list(grants),
            "constraints": _safe_mapping(constraints),
            "proof": _safe_mapping(proof),
            "label": _clean(label) or previous.get("label") or subject,
            "status": _clean(status) or "active",
            "verified_at": previous.get("verified_at") or now,
            "created_at": previous.get("created_at") or now,
            "updated_at": now,
            "created_by": _clean(created_by) or previous.get("created_by") or target_user,
            "metadata": metadata_map,
        }
        row["store_revision"] = self._advance_revision(data)
        rows[eid] = row
        self._write(data)
        return row

    def remove_edge(
        self,
        *,
        from_provider: str,
        from_subject: str,
        from_authority_id: str = "",
        target_user_id: str = "",
    ) -> dict[str, Any]:
        provider = _clean(from_provider).lower()
        subject = _clean(from_subject)
        source_authority = _clean(from_authority_id)
        target_user = _clean(target_user_id)
        data = self._read()
        rows = data.get("edges") if isinstance(data, dict) else {}
        if not isinstance(rows, dict):
            return {"ok": True, "removed": False}
        removed: list[dict[str, Any]] = []
        for edge_id, edge in list(rows.items()):
            source = edge_actor(_safe_mapping(edge))
            target = edge_target(_safe_mapping(edge))
            if source_authority and _clean(source.get("authority_id")) != source_authority:
                continue
            if _clean(source.get("provider")).lower() != provider:
                continue
            if _clean(source.get("subject")) != subject:
                continue
            if target_user and _clean(target.get("user_id")) != target_user:
                return {"ok": False, "error": "connection_edge_belongs_to_another_principal"}
            removed.append(_safe_mapping(edge))
            del rows[edge_id]
        if removed:
            revision = self._advance_revision(data)
            self._write(data)
        else:
            revision = int(data.get("revision") or 0)
        return {
            "ok": True,
            "removed": bool(removed),
            "edges": removed,
            "store_revision": revision,
        }

    def resolve_edge(
        self,
        *,
        from_provider: str,
        from_subject: str,
        from_authority_id: str = "",
        target_authority_id: str = PLATFORM_AUTHORITY_ID,
    ) -> Optional[dict[str, Any]]:
        target_authority = _clean(target_authority_id) or PLATFORM_AUTHORITY_ID
        matches = [
            edge
            for edge in self.list_edges(
                source_authority_id=from_authority_id,
                source_provider=from_provider,
                source_subject=from_subject,
            )
            if _clean(edge_target(edge).get("authority_id")) == target_authority
        ]
        targets = {_clean(edge_target(edge).get("user_id")) for edge in matches}
        targets.discard("")
        if len(targets) > 1:
            raise ConnectionEdgeStoreError("source identity has multiple active platform targets")
        return matches[0] if matches else None

    def _read_challenges(self) -> dict[str, Any]:
        if not self.challenge_path.exists():
            return {"version": 1, "schema": EDGE_CHALLENGE_SCHEMA, "challenges": {}}
        try:
            parsed = json.loads(self.challenge_path.read_text(encoding="utf-8"))
        except Exception as exc:
            raise ConnectionEdgeStoreError(
                "connection edge challenge store is not valid JSON"
            ) from exc
        if not isinstance(parsed, dict):
            raise ConnectionEdgeStoreError(
                "connection edge challenge store must be an object"
            )
        challenges = parsed.get("challenges")
        if not isinstance(challenges, dict):
            raise ConnectionEdgeStoreError(
                "connection edge challenge store challenges must be an object"
            )
        parsed.setdefault("version", 1)
        parsed.setdefault("schema", EDGE_CHALLENGE_SCHEMA)
        return parsed

    def _write_challenges(self, data: Mapping[str, Any]) -> None:
        self.challenge_path.parent.mkdir(parents=True, exist_ok=True)
        tmp = self.challenge_path.with_name(
            f".{self.challenge_path.name}.{secrets.token_hex(8)}.tmp"
        )
        try:
            tmp.write_text(json.dumps(data, indent=2, sort_keys=True), encoding="utf-8")
            tmp.replace(self.challenge_path)
        finally:
            tmp.unlink(missing_ok=True)

    def create_edge_challenge(
        self,
        *,
        provider: str,
        target_user_id: str,
        created_by: str,
        ttl_seconds: int = 600,
        metadata: Optional[Mapping[str, Any]] = None,
        confirm_last: bool = False,
    ) -> dict[str, Any]:
        """A code of one signed-in person. With ``confirm_last`` the provider account only claims it, and the
        connection is made when that person confirms the claimed account (``confirm_claimed_challenge``)."""
        provider = _clean(provider).lower()
        user = _clean(target_user_id)
        if not provider:
            raise ValueError("provider is required")
        if not user or user == "anonymous":
            raise ValueError("target_user_id is required")
        now = _now()
        ttl = max(60, min(int(ttl_seconds or 600), 3600))
        challenge_id = secrets.token_urlsafe(24)
        row = {
            "schema": EDGE_CHALLENGE_SCHEMA,
            "challenge_id": challenge_id,
            "provider": provider,
            "target_authority_id": PLATFORM_AUTHORITY_ID,
            "target_user_id": user,
            "status": "pending",
            "created_at": now,
            "expires_at": now + ttl,
            "created_by": _clean(created_by) or user,
            "metadata": _safe_mapping(metadata),
            **({"confirm_last": True} if confirm_last else {}),
        }
        data = self._read_challenges()
        challenges = data.setdefault("challenges", {})
        challenges[challenge_id] = row
        self._write_challenges(data)
        return row

    def create_provider_claim_challenge(
        self,
        *,
        provider: str,
        provider_subject: str,
        label: str = "",
        created_by: str = "",
        ttl_seconds: int = 600,
        metadata: Optional[Mapping[str, Any]] = None,
        grants: Optional[list[str] | tuple[str, ...]] = None,
    ) -> dict[str, Any]:
        provider = _clean(provider).lower()
        subject = _clean(provider_subject)
        if not provider:
            raise ValueError("provider is required")
        if not subject:
            raise ValueError("provider_subject is required")
        now = _now()
        ttl = max(60, min(int(ttl_seconds or 600), 3600))
        challenge_id = secrets.token_urlsafe(24)
        row = {
            "schema": EDGE_CHALLENGE_SCHEMA,
            "challenge_id": challenge_id,
            "provider": provider,
            "provider_subject": subject,
            "target_authority_id": PLATFORM_AUTHORITY_ID,
            "target_user_id": "",
            "label": _clean(label) or subject,
            "status": "pending_target_claim",
            "grants": _safe_list(grants),
            "created_at": now,
            "expires_at": now + ttl,
            "created_by": _clean(created_by) or provider,
            "metadata": _safe_mapping(metadata),
        }
        data = self._read_challenges()
        challenges = data.setdefault("challenges", {})
        challenges[challenge_id] = row
        self._write_challenges(data)
        return row

    def get_edge_challenge(self, *, challenge_id: str) -> Optional[dict[str, Any]]:
        cid = _clean(challenge_id)
        if not cid:
            return None
        data = self._read_challenges()
        challenges = data.get("challenges") if isinstance(data, dict) else {}
        if not isinstance(challenges, dict):
            return None
        row = challenges.get(cid)
        if not isinstance(row, Mapping):
            return None
        out = _safe_mapping(row)
        if out.get("status") in OPEN_CHALLENGE_STATUSES and int(out.get("expires_at") or 0) < _now():
            out["status"] = "expired"
        return out

    def replaced_edges(self, *, target_user_id: str, provider: str, provider_subject: str) -> list[dict[str, Any]]:
        """The person's other accounts of this provider, which connecting this one replaces."""
        # No person is nobody's: an empty filter would list everybody's.
        if _clean(provider).lower() not in ONE_ACCOUNT_PROVIDERS or not _clean(target_user_id):
            return []
        return [edge for edge in self.list_edges(target_user_id=target_user_id, source_provider=provider)
                if _clean(edge_actor(edge).get("subject")) != _clean(provider_subject)]

    def _belongs_to_another(self, *, target_user_id: str, provider: str, provider_subject: str) -> bool:
        return _clean(provider).lower() in ONE_ACCOUNT_PROVIDERS and any(
            _clean(edge_target(edge).get("user_id")) not in {"", _clean(target_user_id)}
            for edge in self.list_edges(source_provider=provider, source_subject=provider_subject))

    def _connect(self, *, target_user_id: str, provider: str, provider_subject: str, **edge: Any) -> dict[str, Any]:
        """Write the edge, then drop the accounts it replaces: a failed write loses nothing."""
        if self._belongs_to_another(target_user_id=target_user_id, provider=provider,
                                    provider_subject=provider_subject):
            raise ValueError("source identity already targets another identity")
        replaced = self.replaced_edges(target_user_id=target_user_id, provider=provider,
                                       provider_subject=provider_subject)
        row = self.upsert_edge(from_provider=provider, from_subject=provider_subject, to_user_id=target_user_id, **edge)
        for old in replaced:
            source = edge_actor(old)
            self.remove_edge(from_provider=provider, from_subject=_clean(source.get("subject")),
                             from_authority_id=_clean(source.get("authority_id")), target_user_id=target_user_id)
        return row

    def answer_edge_challenge(
        self,
        *,
        challenge_id: str,
        action: str,
        provider: str,
        provider_subject: str,
        authority_id: str = "",
        label: str = "",
    ) -> dict[str, Any]:
        """The provider account's side of a ``confirm_last`` code; nothing here connects anything.

        ``offer`` only reads whose account the code belongs to. ``claim`` puts the account on the code, once.
        ``refuse`` ends the code. ``disconnect`` undoes the connection this very code made, at any time later.
        """
        cid, provider, subject = _clean(challenge_id), _clean(provider).lower(), _clean(provider_subject)
        if action not in {"offer", "claim", "refuse", "disconnect"}:
            raise ValueError("action must be offer, claim, refuse or disconnect")
        if not cid or not provider or not subject:
            raise ValueError("challenge_id, provider and provider_subject are required")
        data = self._read_challenges()
        challenge = _safe_mapping(data["challenges"].get(cid))
        if not challenge or challenge.get("confirm_last") is not True or _clean(challenge.get("provider")) != provider:
            return {"ok": False, "error": "connection_edge_challenge_not_found"}
        now = _now()
        target_user = _clean(challenge.get("target_user_id"))
        same_account = _clean(challenge.get("provider_subject")) == subject
        if action == "disconnect":
            if challenge.get("status") != "completed" or not same_account:
                return {"ok": False, "error": "connection_edge_challenge_not_completed"}
            removed = self.remove_edge(from_provider=provider, from_subject=subject, target_user_id=target_user)
            return {"ok": True, "status": "disconnected"} if removed.get("ok") else removed
        repeated = challenge.get("status") == "claimed" and same_account
        if int(challenge.get("expires_at") or 0) < now:
            return {"ok": False, "error": "connection_edge_challenge_expired"}
        if challenge.get("status") != "pending" and not (repeated and action == "claim"):
            return {"ok": False, "error": "connection_edge_challenge_not_pending"}
        if action != "refuse" and self._belongs_to_another(target_user_id=target_user, provider=provider,
                                                           provider_subject=subject):
            return {"ok": False, "error": "connection_edge_belongs_to_another_principal"}
        if action != "offer" and not repeated:
            challenge["status"] = "claimed" if action == "claim" else "refused"
            challenge["updated_at"] = now
            if action == "claim":
                challenge.update({"provider_subject": subject, "label": _clean(label) or subject, "claimed_at": now})
                challenge["metadata"] = {**_safe_mapping(challenge.get("metadata")),
                                         "authority_id": _clean(authority_id) or provider}
            data["challenges"][cid] = challenge
            self._write_challenges(data)
        return {"ok": True, "status": challenge["status"], "target_user_id": target_user,
                "expires_at": challenge.get("expires_at")}

    def _finished(self, challenge: dict[str, Any]) -> dict[str, Any]:
        """A finished code asked again: its connection only while it is still that person's, never whose it became."""
        edge = self.resolve_edge(
            from_authority_id=_clean(_safe_mapping(challenge.get("metadata")).get("authority_id")),
            from_provider=_clean(challenge.get("provider")), from_subject=_clean(challenge.get("provider_subject")))
        if not edge or _clean(edge_target(edge).get("user_id")) != _clean(challenge.get("target_user_id")):
            return {"ok": False, "error": "connection_edge_challenge_not_connected"}
        return {"ok": True, "challenge": challenge, "edge": edge}

    def confirm_claimed_challenge(self, *, challenge_id: str, target_user_id: str, accept: bool) -> dict[str, Any]:
        """The person who made the code sees which account claimed it, and connects it or refuses it."""
        cid, target_user = _clean(challenge_id), _clean(target_user_id)
        data = self._read_challenges()
        challenge = _safe_mapping(data["challenges"].get(cid))
        if not challenge or not target_user or _clean(challenge.get("target_user_id")) != target_user:
            return {"ok": False, "error": "connection_edge_challenge_not_found"}
        provider, subject = _clean(challenge.get("provider")), _clean(challenge.get("provider_subject"))
        authority_id = _clean(_safe_mapping(challenge.get("metadata")).get("authority_id")) or provider
        if accept and challenge.get("status") == "completed" and challenge.get("confirm_last") is True:
            return self._finished(challenge)
        if challenge.get("status") != "claimed":
            return {"ok": False, "error": "connection_edge_challenge_not_claimed", "challenge": challenge}
        now = _now()
        if int(challenge.get("expires_at") or 0) < now:
            return {"ok": False, "error": "connection_edge_challenge_expired"}
        edge = None
        if accept:
            try:
                edge = self._connect(
                    target_user_id=target_user, provider=provider, provider_subject=subject,
                    from_authority_id=authority_id, label=_clean(challenge.get("label")), created_by=target_user,
                    metadata=_safe_mapping(challenge.get("metadata")),
                    proof={"challenge_id": cid, "provider": provider, "claimed_at": challenge.get("claimed_at"),
                           "confirmed_at": now},
                )
            except ValueError as exc:
                return {"ok": False, "error": "connection_edge_conflict", "message": str(exc), "challenge": challenge}
            challenge.update({"edge_id": edge.get("edge_id"), "completed_at": now})
        challenge.update({"status": "completed" if accept else "refused", "updated_at": now})
        data["challenges"][cid] = challenge
        self._write_challenges(data)
        return {"ok": True, "challenge": challenge, **({"edge": edge} if edge else {})}

    def claim_provider_challenge(
        self,
        *,
        challenge_id: str,
        target_user_id: str,
        claimed_by: str = "",
        grants: Optional[list[str] | tuple[str, ...]] = None,
    ) -> dict[str, Any]:
        cid = _clean(challenge_id)
        target_user = _clean(target_user_id)
        if not cid:
            raise ValueError("challenge_id is required")
        if not target_user or target_user == "anonymous":
            raise ValueError("target_user_id is required")

        data = self._read_challenges()
        challenges = data.get("challenges") if isinstance(data, dict) else {}
        if not isinstance(challenges, dict) or cid not in challenges:
            return {"ok": False, "error": "connection_edge_challenge_not_found"}
        challenge = _safe_mapping(challenges.get(cid))
        now = _now()
        status = _clean(challenge.get("status"))
        if status == "completed":
            if _clean(challenge.get("target_user_id")) != target_user:
                return {"ok": False, "error": "connection_edge_challenge_cross_user_access_denied", "challenge": challenge}
            return self._finished(challenge)
        if status != "pending_target_claim":
            return {"ok": False, "error": "connection_edge_challenge_not_claimable", "challenge": challenge}
        if int(challenge.get("expires_at") or 0) < now:
            challenge["status"] = "expired"
            challenge["updated_at"] = now
            challenges[cid] = challenge
            self._write_challenges(data)
            return {"ok": False, "error": "connection_edge_challenge_expired", "challenge": challenge}

        provider = _clean(challenge.get("provider"))
        subject = _clean(challenge.get("provider_subject"))
        if not provider or not subject:
            return {"ok": False, "error": "connection_edge_challenge_missing_source_identity", "challenge": challenge}
        try:
            edge = self._connect(
                provider=provider,
                provider_subject=subject,
                from_authority_id=_clean(_safe_mapping(challenge.get("metadata")).get("authority_id")) or provider,
                target_user_id=target_user,
                label=_clean(challenge.get("label")) or subject,
                created_by=_clean(claimed_by) or target_user,
                grants=_safe_list(grants) or _safe_list(challenge.get("grants")),
                metadata=_safe_mapping(challenge.get("metadata")),
                proof={
                    "challenge_id": cid,
                    "provider": provider,
                    "claimed_at": now,
                },
            )
        except ValueError as exc:
            return {"ok": False, "error": "connection_edge_conflict", "message": str(exc), "challenge": challenge}
        challenge.update(
            {
                "status": "completed",
                "target_user_id": target_user,
                "claimed_at": now,
                "updated_at": now,
                "label": edge.get("label") or subject,
                "edge_id": edge.get("edge_id"),
                "grants": list(edge.get("grants") or []),
            }
        )
        challenges[cid] = challenge
        self._write_challenges(data)
        return {"ok": True, "challenge": challenge, "edge": edge}

    def complete_edge_challenge(
        self,
        *,
        challenge_id: str,
        provider: str,
        provider_subject: str,
        label: str = "",
        completed_by: str = "",
        metadata: Optional[Mapping[str, Any]] = None,
        grants: Optional[list[str] | tuple[str, ...]] = None,
    ) -> dict[str, Any]:
        cid = _clean(challenge_id)
        expected_provider = _clean(provider).lower()
        subject = _clean(provider_subject)
        if not cid:
            raise ValueError("challenge_id is required")
        if not expected_provider:
            raise ValueError("provider is required")
        if not subject:
            raise ValueError("provider_subject is required")

        data = self._read_challenges()
        challenges = data.get("challenges") if isinstance(data, dict) else {}
        if not isinstance(challenges, dict) or cid not in challenges:
            return {"ok": False, "error": "connection_edge_challenge_not_found"}
        challenge = _safe_mapping(challenges.get(cid))
        now = _now()
        if _clean(challenge.get("provider")).lower() != expected_provider:
            return {"ok": False, "error": "connection_edge_challenge_provider_mismatch", "challenge": challenge}
        if challenge.get("confirm_last") is True:
            # Its person confirms last, signed in: a proof from the provider alone never connects it.
            return {"ok": False, "error": "connection_edge_challenge_requires_confirmation"}
        if _clean(challenge.get("status")) != "pending":
            return {"ok": False, "error": "connection_edge_challenge_not_pending", "challenge": challenge}
        if int(challenge.get("expires_at") or 0) < now:
            challenge["status"] = "expired"
            challenge["updated_at"] = now
            challenges[cid] = challenge
            self._write_challenges(data)
            return {"ok": False, "error": "connection_edge_challenge_expired", "challenge": challenge}

        target_user = _clean(challenge.get("target_user_id"))
        if not target_user or target_user == "anonymous":
            return {"ok": False, "error": "connection_edge_challenge_missing_target_identity", "challenge": challenge}
        merged_metadata = _safe_mapping(challenge.get("metadata"))
        if metadata is not None:
            merged_metadata.update(_safe_mapping(metadata))
        try:
            edge = self._connect(
                provider=expected_provider,
                provider_subject=subject,
                from_authority_id=_clean(merged_metadata.get("authority_id")) or expected_provider,
                target_user_id=target_user,
                label=_clean(label) or subject,
                created_by=_clean(completed_by) or expected_provider,
                grants=_safe_list(grants) or _safe_list(challenge.get("grants")),
                metadata=merged_metadata,
                proof={
                    "challenge_id": cid,
                    "provider": expected_provider,
                    "completed_at": now,
                },
            )
        except ValueError as exc:
            return {"ok": False, "error": "connection_edge_conflict", "message": str(exc), "challenge": challenge}
        challenge.update(
            {
                "status": "completed",
                "completed_at": now,
                "updated_at": now,
                "provider_subject": subject,
                "label": edge.get("label") or subject,
                "edge_id": edge.get("edge_id"),
                "grants": list(edge.get("grants") or []),
            }
        )
        challenges[cid] = challenge
        self._write_challenges(data)
        return {"ok": True, "challenge": challenge, "edge": edge}


def resolve_principal_roles(
    *,
    platform_user_id: str,
    identity_config: Optional[Mapping[str, Any]] = None,
) -> dict[str, Any]:
    """Resolve a platform principal through the current configured fixture.

    The returned shape is deliberately compatible with a future platform
    resolver response: callers should treat it as resolver output, not as roles
    authored by this app.
    """

    user = _clean(platform_user_id)
    cfg = _safe_mapping(identity_config)
    role_resolver = _safe_mapping(cfg.get("role_resolver"))
    mode = _clean(role_resolver.get("mode")) or "platform"
    bindings = _safe_mapping(cfg.get("role_bindings"))
    binding = _safe_mapping(bindings.get(user))
    roles = [str(v) for v in binding.get("roles") or [] if str(v).strip()]
    permissions = [str(v) for v in binding.get("permissions") or [] if str(v).strip()]

    if mode == "configured":
        status = "resolved" if roles or permissions else "no_binding"
        source = "connection_hub.configured_role_bindings"
    elif mode in {"none", "disabled"}:
        status = "disabled"
        source = "connection_hub.role_resolver_disabled"
        roles = []
        permissions = []
    else:
        status = "platform_resolver_not_wired"
        source = "platform.principal_role_resolver"
        roles = []
        permissions = []

    return {
        "platform_user_id": user,
        "roles": roles,
        "permissions": permissions,
        "role_resolution": {
            "status": status,
            "source": source,
            "mode": mode,
            "note": (
                "Connection Hub resolved the identity. A platform principal/role "
                "resolver should own entitlement resolution."
            ),
        },
    }


__all__ = [
    "ConnectionEdgeStore",
    "ConnectionEdgeStoreError",
    "EDGE_CHALLENGE_SCHEMA",
    "EDGE_RELATIONSHIP_DELEGATES_TO",
    "EDGE_SCHEMA",
    "PLATFORM_AUTHORITY_ID",
    "edge_actor",
    "edge_target",
    "resolve_principal_roles",
]
