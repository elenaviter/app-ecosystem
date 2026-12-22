# SPDX-License-Identifier: MIT
# Copyright (c) 2026 Elena Viter

"""How an application's own bot reports what a provider account answered to a person's link code.

The application (Project Board) runs the bot, so only it receives the provider's update that proves the account. It
reports the account's answer to Connection Hub with its own one-use proof. The signature covers every field, so a
report cannot be changed or used for another code, account or bot. A report never connects anything: the code's own
person does, signed in (``connection_edge_challenge_confirm``).
"""

from __future__ import annotations

import hashlib
import hmac
import json
import secrets
import time
from typing import Any, Mapping


OPERATION = "connection_edge_challenge_answer"
DOMAIN = "connection-hub.edge-challenge-answer.v1"
FIELDS = ("action", "challenge_id", "provider", "provider_subject", "authority_id", "label")
MAX_CHARS = 200


def resource(provider: str) -> str:
    return f"urn:kdcube:identity:provider-claim:{str(provider or '').strip().lower()}"


def request(payload: Mapping[str, Any]) -> dict[str, str]:
    """The exact signed request. Too long a value is emptied, and an empty required field is refused."""
    values = {name: str(payload.get(name) or "").strip() for name in FIELDS}
    return {name: value if len(value) <= MAX_CHARS else "" for name, value in values.items()}


def digest(signed: Mapping[str, str]) -> str:
    body = json.dumps({name: signed[name] for name in FIELDS}, sort_keys=True, separators=(",", ":"))
    return hashlib.sha256(body.encode("utf-8")).hexdigest()


def signature(*, secret: str, service_id: str, timestamp: str, nonce: str, signed: Mapping[str, str]) -> str:
    message = "\n".join([DOMAIN, str(service_id), str(timestamp), str(nonce), OPERATION,
                         resource(signed["provider"]), digest(signed)])
    return hmac.new(str(secret).encode("utf-8"), message.encode("utf-8"), hashlib.sha256).hexdigest()


def proof(*, secret: str, service_id: str, signed: Mapping[str, str], now: int | None = None) -> dict[str, str]:
    """The reporting application's proof for one report."""
    nonce, timestamp = secrets.token_hex(16), str(int(time.time()) if now is None else int(now))
    return {"service_id": service_id, "timestamp": timestamp, "nonce": nonce,
            "signature": signature(secret=secret, service_id=service_id, timestamp=timestamp, nonce=nonce,
                                   signed=signed)}
