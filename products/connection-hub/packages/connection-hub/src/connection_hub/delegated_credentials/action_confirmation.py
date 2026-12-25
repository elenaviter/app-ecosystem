# SPDX-License-Identifier: MIT
# Copyright (c) 2026 Elena Viter

"""One person confirms one action on their own device; Hub issues nothing (W1874).

A registered admission service (Project Board) asks Hub to have exactly one
platform user approve a few sentences, such as "Reveal the project secret X of
project Y". The service sends that person Hub's link; on their device, signed
in to Hub as themselves, they tap Approve or Deny. The service then polls and
learns the decision and who made it.

Unlike the OAuth device grant, a confirmation names its one approver, shows
only the service's sentences, and carries no client, scope, grant, Card or
token: approving it authorizes nothing in Hub. What the service does with an
approval is the service's own rule, checked again on its side.

The record is keyed by a digest of its opaque id and lives a few minutes. A
decision is read once: the first poll that returns it consumes the record.
"""

from __future__ import annotations

import hashlib
import hmac
import json
import re
import secrets
import time
from dataclasses import dataclass
from typing import Any, Mapping, Sequence


SCHEMA = "connection_hub.action_confirmation.v1"
DOMAIN = "connection-hub.action-confirmation.v1"
OPERATION_CREATE = "action_confirmation_create"
OPERATION_POLL = "action_confirmation_poll"
RESOURCE = "urn:kdcube:action-confirmation"
MIN_SECRET_BYTES = 32

TTL_SECONDS = 5 * 60
MAX_LINES = 4
MAX_LINE_CHARS = 200
MAX_SERVICE_ID_CHARS = 64
MAX_SUBJECT_CHARS = 256

PENDING, APPROVED, DENIED, CONSUMED = "pending", "approved", "denied", "consumed"
DECISIONS = (APPROVED, DENIED)

# What a poll answers. "expired" also covers an id Hub never issued, so a poll
# never tells a service whether some other service's confirmation exists: another service's poll answers "expired"
# too, and leaves the confirmation as it was for the service that asked.
POLL_PENDING, POLL_EXPIRED, POLL_REPLAYED = "pending", "expired", "replayed"

_ID = re.compile(r"[A-Za-z0-9_-]{32,64}")
_DIGEST = re.compile(r"[0-9a-f]{64}")


class ActionConfirmationError(ValueError):
    """A refused request, with the stable code a caller shows."""

    def __init__(self, code: str, message: str = "") -> None:
        super().__init__(message or code)
        self.code = code


class ActionConfirmationUnavailable(RuntimeError):
    """The store could not be read or written."""


def _text(value: Any, *, code: str, maximum: int) -> str:
    candidate = str(value or "").strip()
    if (not candidate or len(candidate) > maximum
            or any(ord(ch) < 0x20 or ord(ch) == 0x7F for ch in candidate)):
        raise ActionConfirmationError(code)
    return candidate


def validate_lines(lines: Any) -> list[str]:
    """One to four sentences of at most 200 characters, without control characters."""

    if isinstance(lines, (str, bytes)) or not isinstance(lines, Sequence):
        raise ActionConfirmationError("action_confirmation_lines_invalid")
    values = [_text(line, code="action_confirmation_lines_invalid", maximum=MAX_LINE_CHARS) for line in lines]
    if not 1 <= len(values) <= MAX_LINES:
        raise ActionConfirmationError("action_confirmation_lines_invalid")
    return values


def request_digest(*, subject: str, lines: Sequence[str], purpose: str = "") -> str:
    """The digest a create proof signs: the approver, the sentences and the service's own purpose."""

    body = json.dumps({"subject": str(subject or "").strip(), "lines": [str(line) for line in lines],
                       "purpose": str(purpose or "").strip()}, sort_keys=True, separators=(",", ":"))
    return hashlib.sha256(body.encode("utf-8")).hexdigest()


def poll_digest(confirmation_id: str) -> str:
    return hashlib.sha256(str(confirmation_id or "").strip().encode("utf-8")).hexdigest()


def signature(*, secret: str, service_id: str, timestamp: str, nonce: str, operation: str, digest: str) -> str:
    """HMAC-SHA256 over the domain, service, time, nonce, operation, resource and request digest."""

    if operation not in (OPERATION_CREATE, OPERATION_POLL):
        raise ActionConfirmationError("action_confirmation_operation_invalid")
    message = "\n".join([DOMAIN, str(service_id), str(timestamp), str(nonce), operation, RESOURCE, str(digest)])
    return hmac.new(str(secret).encode("utf-8"), message.encode("utf-8"), hashlib.sha256).hexdigest()


def proof(*, secret: str, service_id: str, operation: str, digest: str, now: int | None = None) -> dict[str, str]:
    """A service's one-use proof for one create or poll."""

    nonce = secrets.token_hex(16)
    timestamp = str(int(time.time()) if now is None else int(now))
    return {"service_id": service_id, "timestamp": timestamp, "nonce": nonce,
            "signature": signature(secret=secret, service_id=service_id, timestamp=timestamp, nonce=nonce,
                                   operation=operation, digest=digest)}


@dataclass(frozen=True)
class Confirmation:
    """What the named person sees: never the service's secret or another person's request."""

    confirmation_id: str
    service_id: str
    lines: tuple[str, ...]
    state: str
    expires_at: int


@dataclass(frozen=True)
class PollResult:
    status: str
    decided_by: str = ""

    @property
    def decided(self) -> bool:
        return self.status in DECISIONS


_DECIDE = """
-- connection_hub_action_confirmation_decide_v1
local raw = redis.call('GET', KEYS[1])
if not raw then
    return 0
end
local record = cjson.decode(raw)
local now = tonumber(ARGV[1])
if tonumber(record['expires_at'] or 0) <= now then
    redis.call('DEL', KEYS[1])
    return 0
end
if tostring(record['subject'] or '') ~= ARGV[3] then
    return 0
end
if record['state'] ~= 'pending' then
    return -2
end
local ttl = redis.call('TTL', KEYS[1])
if ttl <= 0 then
    redis.call('DEL', KEYS[1])
    return 0
end
record['state'] = ARGV[2]
record['decided_by'] = ARGV[3]
record['decided_at'] = now
redis.call('SETEX', KEYS[1], ttl, cjson.encode(record))
return 1
"""

_POLL = """
-- connection_hub_action_confirmation_poll_v1
local raw = redis.call('GET', KEYS[1])
if not raw then
    return cjson.encode({status='expired'})
end
local record = cjson.decode(raw)
local now = tonumber(ARGV[1])
if tonumber(record['expires_at'] or 0) <= now then
    redis.call('DEL', KEYS[1])
    return cjson.encode({status='expired'})
end
if tostring(record['service_id'] or '') ~= ARGV[2] then
    return cjson.encode({status='expired'})
end
if record['state'] == 'pending' then
    return cjson.encode({status='pending'})
end
if record['state'] == 'approved' or record['state'] == 'denied' then
    local decided = record['state']
    record['state'] = 'consumed'
    local ttl = redis.call('TTL', KEYS[1])
    if ttl > 0 then
        redis.call('SETEX', KEYS[1], ttl, cjson.encode(record))
    end
    return cjson.encode({status=decided, decided_by=tostring(record['decided_by'] or '')})
end
return cjson.encode({status='replayed'})
"""


class ActionConfirmationStore:
    """Atomic state machine for one confirmation: pending, then approved or denied, then consumed."""

    def __init__(self, redis: Any, tenant: str, project: str, *, ttl: int = TTL_SECONDS) -> None:
        self._redis = redis
        self._tenant = str(tenant or "").strip()
        self._project = str(project or "").strip()
        self._ttl = max(1, int(ttl))

    def _key(self, confirmation_id: str) -> str:
        return f"{self._tenant}:{self._project}:kdcube:hub:action_confirmation:{poll_digest(confirmation_id)}"

    async def _call(self, operation: str, method: str, *args: Any, **kwargs: Any) -> Any:
        try:
            return await getattr(self._redis, method)(*args, **kwargs)
        except Exception as exc:  # the provider's message may hold request content
            raise ActionConfirmationUnavailable(operation) from exc

    @staticmethod
    def _id(value: Any) -> str:
        candidate = str(value or "").strip()
        if not _ID.fullmatch(candidate):
            raise ActionConfirmationError("action_confirmation_not_found")
        return candidate

    async def create(self, *, service_id: str, subject: str, lines: Sequence[str],
                     now: int | None = None) -> tuple[str, int]:
        """A new pending confirmation for ``subject`` only; its id and expiry."""

        service = _text(service_id, code="action_confirmation_service_invalid", maximum=MAX_SERVICE_ID_CHARS)
        person = _text(subject, code="action_confirmation_subject_invalid", maximum=MAX_SUBJECT_CHARS)
        sentences = validate_lines(lines)
        created_at = int(time.time() if now is None else now)
        expires_at = created_at + self._ttl
        record = {"schema": SCHEMA, "service_id": service, "subject": person, "lines": sentences,
                  "state": PENDING, "created_at": created_at, "expires_at": expires_at,
                  "decided_by": "", "decided_at": 0}
        for _attempt in range(4):
            confirmation_id = secrets.token_urlsafe(32)
            if await self._call("create", "set", self._key(confirmation_id), json.dumps(record),
                                nx=True, ex=self._ttl):
                return confirmation_id, expires_at
        raise ActionConfirmationUnavailable("create")

    async def read(self, confirmation_id: Any, *, subject: str, now: int | None = None) -> Confirmation:
        """The confirmation, for its named person only; anyone else sees not found."""

        key_id = self._id(confirmation_id)
        person = str(subject or "").strip()
        raw = await self._call("read", "get", self._key(key_id))
        if raw is None:
            raise ActionConfirmationError("action_confirmation_not_found")
        record = json.loads(raw)
        current = int(time.time() if now is None else now)
        if (not person or str(record.get("subject") or "") != person
                or int(record.get("expires_at") or 0) <= current):
            raise ActionConfirmationError("action_confirmation_not_found")
        return Confirmation(confirmation_id=key_id, service_id=str(record.get("service_id") or ""),
                            lines=tuple(str(line) for line in record.get("lines") or ()),
                            state=str(record.get("state") or ""), expires_at=int(record.get("expires_at") or 0))

    async def decide(self, confirmation_id: Any, *, subject: str, decision: str, now: int | None = None) -> None:
        """The named person approves or denies, once. Anyone else, or after expiry, is not found."""

        if decision not in DECISIONS:
            raise ActionConfirmationError("action_confirmation_decision_invalid")
        key_id = self._id(confirmation_id)
        person = _text(subject, code="action_confirmation_not_found", maximum=MAX_SUBJECT_CHARS)
        current = int(time.time() if now is None else now)
        outcome = int(await self._call("decide", "eval", _DECIDE, 1, self._key(key_id), str(current), decision,
                                       person))
        if outcome == -2:
            raise ActionConfirmationError("action_confirmation_already_decided")
        if outcome != 1:
            raise ActionConfirmationError("action_confirmation_not_found")

    async def poll(self, confirmation_id: Any, *, service_id: str, now: int | None = None) -> PollResult:
        """The decision, for the service that asked, once; then the record is consumed."""

        try:
            key_id = self._id(confirmation_id)
        except ActionConfirmationError:
            return PollResult(POLL_EXPIRED)
        current = int(time.time() if now is None else now)
        raw = await self._call("poll", "eval", _POLL, 1, self._key(key_id), str(current), str(service_id or ""))
        answer = json.loads(raw)
        status = str(answer.get("status") or POLL_EXPIRED)
        return PollResult(status, str(answer.get("decided_by") or "") if status in DECISIONS else "")
