# SPDX-License-Identifier: MIT
# Copyright (c) 2026 Elena Viter

"""A signed pass: what was decided for one connection, checked later by calculation alone.

The server process that holds a connection decides once what its Card allows, and signs that as a pass bound to the
connection. Any other process checks the pass with the public key and reads nothing. The pass ends after a short
time; it is never a reason to keep anything, and a connection whose access changed gets a new one or is closed.

The form is a compact ES256 JWS (``header.claims.signature``, base64url, the signature as ``r || s``). Only ES256 is
accepted, from a key named by its ``kid``; every other header is refused, so an algorithm cannot be chosen by the
pass. The claims ``conn`` (the connection), ``iat`` and ``exp`` (seconds) are required; the rest is the caller's.
"""

from __future__ import annotations

import base64
import binascii
import json
import time
from typing import Any, Mapping

from cryptography.exceptions import InvalidSignature
from cryptography.hazmat.primitives import hashes
from cryptography.hazmat.primitives.asymmetric import ec
from cryptography.hazmat.primitives.asymmetric.utils import decode_dss_signature, encode_dss_signature

PASS_SKEW_SECONDS = 5
PASS_MAX_LENGTH = 4096
_ALGORITHM = "ES256"
_CURVE = "secp256r1"
_REQUIRED = ("conn", "iat", "exp")


class PassRefused(Exception):
    """The pass does not count. ``code`` says why, and never repeats what the pass holds."""

    def __init__(self, code: str) -> None:
        super().__init__(code)
        self.code = code


def sign_pass(key: ec.EllipticCurvePrivateKey, claims: Mapping[str, Any], *, key_id: str) -> str:
    """Sign ``claims`` for ``claims["conn"]``, valid from ``iat`` until ``exp``."""
    if not isinstance(key, ec.EllipticCurvePrivateKey) or key.curve.name != _CURVE:
        raise ValueError("pass_key_not_p256")
    if not key_id or not isinstance(key_id, str):
        raise ValueError("pass_key_id_missing")
    body = dict(claims)
    _require_claims(body, ValueError)
    signing_input = _b64(_json({"alg": _ALGORITHM, "kid": key_id})) + "." + _b64(_json(body))
    r, s = decode_dss_signature(key.sign(signing_input.encode("ascii"), ec.ECDSA(hashes.SHA256())))
    token = signing_input + "." + _b64(r.to_bytes(32, "big") + s.to_bytes(32, "big"))
    if len(token) > PASS_MAX_LENGTH:
        raise ValueError("pass_too_long")
    return token


def verify_pass(
    token: str,
    *,
    keys: Mapping[str, ec.EllipticCurvePublicKey],
    connection_id: str,
    now: float | None = None,
) -> dict[str, Any]:
    """The pass's claims when it was signed by one of ``keys`` for this connection and holds now; else PassRefused."""
    if not isinstance(token, str) or not token or len(token) > PASS_MAX_LENGTH:
        raise PassRefused("pass_malformed")
    parts = token.split(".")
    if len(parts) != 3:
        raise PassRefused("pass_malformed")
    header, claims, signature = (_unb64_json(parts[0]), _unb64_json(parts[1]), _unb64(parts[2]))
    if not isinstance(header, dict) or set(header) != {"alg", "kid"} or header.get("alg") != _ALGORITHM:
        raise PassRefused("pass_header_refused")
    key = keys.get(header.get("kid")) if isinstance(header.get("kid"), str) else None
    if not isinstance(key, ec.EllipticCurvePublicKey) or key.curve.name != _CURVE:
        raise PassRefused("pass_key_unknown")
    if len(signature) != 64:
        raise PassRefused("pass_signature_invalid")
    der = encode_dss_signature(int.from_bytes(signature[:32], "big"), int.from_bytes(signature[32:], "big"))
    try:
        key.verify(der, (parts[0] + "." + parts[1]).encode("ascii"), ec.ECDSA(hashes.SHA256()))
    except InvalidSignature:
        raise PassRefused("pass_signature_invalid") from None
    if not isinstance(claims, dict):
        raise PassRefused("pass_malformed")
    _require_claims(claims, PassRefused)
    moment = time.time() if now is None else float(now)
    if claims["iat"] > moment + PASS_SKEW_SECONDS:
        raise PassRefused("pass_not_yet_valid")
    if claims["exp"] + PASS_SKEW_SECONDS < moment:
        raise PassRefused("pass_expired")
    if not connection_id or claims["conn"] != connection_id:
        raise PassRefused("pass_other_connection")
    return claims


def _require_claims(claims: dict[str, Any], error: type[Exception]) -> None:
    if any(name not in claims for name in _REQUIRED):
        raise error("pass_claims_incomplete")
    if not isinstance(claims["conn"], str) or not claims["conn"]:
        raise error("pass_claims_incomplete")
    for name in ("iat", "exp"):
        if type(claims[name]) is not int:
            raise error("pass_claims_incomplete")
    if claims["exp"] <= claims["iat"]:
        raise error("pass_claims_incomplete")


def _json(value: Any) -> bytes:
    return json.dumps(value, separators=(",", ":"), sort_keys=True, ensure_ascii=True).encode("ascii")


def _b64(raw: bytes) -> str:
    return base64.urlsafe_b64encode(raw).rstrip(b"=").decode("ascii")


def _unb64(text: str) -> bytes:
    if not text or any(c not in "ABCDEFGHIJKLMNOPQRSTUVWXYZabcdefghijklmnopqrstuvwxyz0123456789-_" for c in text):
        raise PassRefused("pass_malformed")
    try:
        return base64.urlsafe_b64decode(text + "=" * (-len(text) % 4))
    except (binascii.Error, ValueError):
        raise PassRefused("pass_malformed") from None


def _unb64_json(text: str) -> Any:
    try:
        return json.loads(_unb64(text))
    except (UnicodeDecodeError, json.JSONDecodeError):
        raise PassRefused("pass_malformed") from None


__all__ = ["PASS_MAX_LENGTH", "PASS_SKEW_SECONDS", "PassRefused", "sign_pass", "verify_pass"]
