# SPDX-License-Identifier: MIT
"""A pass counts only as signed, on its own connection, and while it holds; nothing in it can choose how it is read."""

from __future__ import annotations

import base64
import json

import pytest
from cryptography.hazmat.primitives.asymmetric import ec

from connection_hub.delegated_credentials.access_pass import (
    PASS_MAX_LENGTH, PASS_SKEW_SECONDS, PassRefused, sign_pass, verify_pass,
)

NOW = 1_800_000_000
KEY = ec.generate_private_key(ec.SECP256R1())
OTHER = ec.generate_private_key(ec.SECP256R1())
KEYS = {"k1": KEY.public_key()}
CLAIMS = {"conn": "socket-1", "iat": NOW, "exp": NOW + 3600, "card": "aut_1", "rev": 7, "pass": 2}


def _b64(raw: bytes) -> str:
    return base64.urlsafe_b64encode(raw).rstrip(b"=").decode()


def _refused(token, **options):
    with pytest.raises(PassRefused) as caught:
        verify_pass(token, **{"keys": KEYS, "connection_id": "socket-1", "now": NOW, **options})
    return caught.value.code


def test_a_signed_pass_gives_back_its_claims_on_its_connection():
    token = sign_pass(KEY, CLAIMS, key_id="k1")
    assert verify_pass(token, keys=KEYS, connection_id="socket-1", now=NOW + 10) == CLAIMS
    assert len(token) < 400


def test_it_counts_only_on_the_connection_it_was_signed_for():
    assert _refused(sign_pass(KEY, CLAIMS, key_id="k1"), connection_id="socket-2") == "pass_other_connection"
    assert _refused(sign_pass(KEY, CLAIMS, key_id="k1"), connection_id="") == "pass_other_connection"


def test_it_holds_until_its_end_and_a_few_seconds_of_skew_only():
    token = sign_pass(KEY, CLAIMS, key_id="k1")
    assert verify_pass(token, keys=KEYS, connection_id="socket-1", now=NOW + 3600 + PASS_SKEW_SECONDS)
    assert _refused(token, now=NOW + 3600 + PASS_SKEW_SECONDS + 1) == "pass_expired"
    assert verify_pass(token, keys=KEYS, connection_id="socket-1", now=NOW - PASS_SKEW_SECONDS)
    assert _refused(token, now=NOW - PASS_SKEW_SECONDS - 1) == "pass_not_yet_valid"


def test_a_changed_claim_or_signature_is_refused():
    head, body, signature = sign_pass(KEY, CLAIMS, key_id="k1").split(".")
    wider = _b64(json.dumps({**CLAIMS, "conn": "socket-1", "rev": 8}).encode())
    assert _refused(f"{head}.{wider}.{signature}") == "pass_signature_invalid"
    assert _refused(f"{head}.{body}.{signature[:-2]}AA") == "pass_signature_invalid"
    assert _refused(sign_pass(OTHER, CLAIMS, key_id="k1")) == "pass_signature_invalid"


def test_the_pass_cannot_choose_its_algorithm_or_key():
    _, body, signature = sign_pass(KEY, CLAIMS, key_id="k1").split(".")
    for header in ({"alg": "none", "kid": "k1"}, {"alg": "HS256", "kid": "k1"}, {"alg": "ES256"},
                   {"alg": "ES256", "kid": "k1", "jwk": {"kty": "EC"}}, ["ES256"]):
        assert _refused(f"{_b64(json.dumps(header).encode())}.{body}.{signature}") in {
            "pass_header_refused", "pass_key_unknown"}
    assert _refused(sign_pass(KEY, CLAIMS, key_id="k2")) == "pass_key_unknown"
    p384 = {"k1": ec.generate_private_key(ec.SECP384R1()).public_key()}
    assert _refused(sign_pass(KEY, CLAIMS, key_id="k1"), keys=p384) == "pass_key_unknown"


@pytest.mark.parametrize("token", [
    "", "a.b", "a.b.c.d", "!!.!!.!!", "x" * (PASS_MAX_LENGTH + 1), 7, None,
    f"{_b64(b'not json')}.{_b64(b'{}')}.{_b64(bytes(64))}",
])
def test_anything_else_is_malformed(token):
    assert _refused(token) in {"pass_malformed", "pass_header_refused"}


@pytest.mark.parametrize("claims", [
    {"iat": NOW, "exp": NOW + 1}, {"conn": "", "iat": NOW, "exp": NOW + 1}, {"conn": "s", "iat": "1", "exp": NOW},
    {"conn": "s", "iat": True, "exp": NOW}, {"conn": "s", "iat": NOW, "exp": NOW},
])
def test_a_pass_is_never_signed_without_its_connection_and_its_time(claims):
    with pytest.raises(ValueError, match="pass_claims_incomplete"):
        sign_pass(KEY, claims, key_id="k1")


def test_only_a_p256_key_signs():
    with pytest.raises(ValueError, match="pass_key_not_p256"):
        sign_pass(ec.generate_private_key(ec.SECP384R1()), CLAIMS, key_id="k1")
    with pytest.raises(ValueError, match="pass_key_id_missing"):
        sign_pass(KEY, CLAIMS, key_id="")


def test_a_refusal_never_repeats_the_pass():
    token = sign_pass(KEY, CLAIMS, key_id="k1")
    code = _refused(token, connection_id="socket-2")
    assert "socket" not in code and "aut_1" not in code
