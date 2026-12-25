# SPDX-License-Identifier: MIT
# Copyright (c) 2026 Elena Viter

"""Connection Hub's signed question to an application: is this person an owner or admin of this project now?

Asked at each call through an account the project may use, and before a person's yes is saved. The scheme is the
admission proof with the secret the two applications share. The answer repeats the question, so an answer to another
question is none. No nonce is kept: a copied question gets the same yes or no again, inside the clock window.
"""

from __future__ import annotations

import hashlib
import json
import re
import secrets
import time
from collections.abc import Mapping
from typing import Any

from connection_hub.delegated_credentials.admission import (
    DEFAULT_MAX_CLOCK_SKEW_SECONDS, AdmissionRequest, ServiceProof, ServiceProofDecision, sign_admission_request,
    verify_admission_request,
)
from connection_hub.project_peer_proof import PEER_PROOF_SERVICE_ID

ACCOUNT_LENDER_OPERATION = "project_account_lender_read"
_PROTOCOL = "account-lender.v1"
_FIELDS = ("request_id", "tenant", "project", "project_ref", "subject", "caller", "for_page")
_REQUEST_ID = re.compile(r"[A-Za-z0-9_-]{16,64}")


class AccountLenderAnswerInvalid(ValueError):
    """The answer isn't one to this question."""


def _valid(request: Any) -> bool:
    return (isinstance(request, Mapping) and set(request) == set(_FIELDS) and type(request["for_page"]) is bool
            and all(isinstance(request[name], str) and len(request[name]) <= 512 for name in _FIELDS[:-1])
            and all(request[name] for name in _FIELDS[:-2])   # only ``caller`` may be empty
            and _REQUEST_ID.fullmatch(request["request_id"]) is not None)


def _signed(application: str, request: Mapping[str, Any]) -> tuple[str, AdmissionRequest]:
    text = json.dumps(dict(request), sort_keys=True, separators=(",", ":"), ensure_ascii=True)
    return f"{_PROTOCOL}:{request['request_id']}", AdmissionRequest(
        resource=application, operation=ACCOUNT_LENDER_OPERATION,
        invocation_id=request["request_id"],
        request_digest=hashlib.sha256(text.encode()).hexdigest(), approval_context={"protocol": _PROTOCOL})


def sign_account_lender_question(
    *, secret: str | bytes, application: str, tenant: str, project: str, project_ref: str, subject: str,
    caller: str = "", for_page: bool = False, now: int | None = None,
) -> dict[str, Any]:
    """The body to send. ``subject`` lends the account, ``caller`` is the person whose agent uses it now."""
    request = {"request_id": secrets.token_urlsafe(24), "tenant": tenant, "project": project,
               "project_ref": project_ref, "subject": subject, "caller": caller,
               "for_page": for_page}
    if not _valid(request):
        raise ValueError("account_lender_question_invalid")
    token, signed = _signed(application, request)
    timestamp, nonce = str(int(time.time()) if now is None else int(now)), secrets.token_urlsafe(24)
    return {"request": request, "service_proof": {
        "service_id": PEER_PROOF_SERVICE_ID, "timestamp": timestamp, "nonce": nonce,
        "signature": sign_admission_request(secret=secret, service_id=PEER_PROOF_SERVICE_ID, timestamp=timestamp,
                                            nonce=nonce, delegated_token=token, request=signed)}}


def verify_account_lender_question(
    *, secret: str | bytes, application: str, body: Any, now: int | None = None,
    max_clock_skew_seconds: int = DEFAULT_MAX_CLOCK_SKEW_SECONDS,
) -> ServiceProofDecision:
    """The application's check, before it answers."""
    request = body.get("request") if isinstance(body, Mapping) else None
    raw = body.get("service_proof") if isinstance(body, Mapping) else None
    if not _valid(request):
        return ServiceProofDecision(False, "account_lender_question_invalid")
    if not isinstance(raw, Mapping) or raw.get("service_id") != PEER_PROOF_SERVICE_ID:
        return ServiceProofDecision(False, "service_proof_missing")
    token, signed = _signed(application, request)
    return verify_admission_request(
        secret=secret, delegated_token=token, request=signed, max_clock_skew_seconds=max_clock_skew_seconds, now=now,
        proof=ServiceProof(**{name: str(raw.get(name) or "")
                              for name in ("service_id", "timestamp", "nonce", "signature")}))


def read_account_lender_answer(question: Mapping[str, Any], answer: Any) -> dict[str, Any]:
    """``{admin, term, project_title, paused_until}`` from an answer to exactly this question.

    ``paused_until``: the application lets the lender or the caller rest until then; empty when it doesn't.
    """
    if (not isinstance(answer, Mapping) or answer.get("ok") is not True or type(answer.get("admin")) is not bool
            or not isinstance(answer.get("request"), Mapping) or dict(answer["request"]) != dict(question["request"])):
        raise AccountLenderAnswerInvalid("account_lender_answer_invalid")
    term, title, paused = answer.get("term"), answer.get("project_title"), answer.get("paused_until")
    if paused is not None and (not isinstance(paused, str) or len(paused) > 64):
        raise AccountLenderAnswerInvalid("account_lender_answer_invalid")
    if answer["admin"] and (not isinstance(term, str) or not 0 < len(term) <= 512):
        raise AccountLenderAnswerInvalid("account_lender_answer_invalid")
    return {"admin": answer["admin"], "term": term if answer["admin"] else "",
            "project_title": title if isinstance(title, str) else "", "paused_until": paused or ""}


__all__ = [
    "ACCOUNT_LENDER_OPERATION", "AccountLenderAnswerInvalid", "read_account_lender_answer",
    "sign_account_lender_question", "verify_account_lender_question",
]
