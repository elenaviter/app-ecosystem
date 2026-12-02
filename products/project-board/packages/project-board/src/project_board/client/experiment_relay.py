"""The experiment relay: an experiment's requests to ops agents as board mail, and their replies written back (W1067, PR b).

The PB Knowledge package writes each request to an experiment host's ops agent (PROVISION, EXTEND, RELEASE) into
the run's store; ``experiment provisions`` lists the ones still open. The package has no board identity (W1067
design, ask 6), so the agent running the experiment carries them (design note point 3, amendment 1):

- **Send:** each open request goes as a ``request`` mail to its ``to`` (the ops agent's stable name), with subject
  ``PROVISION <experiment>/<fold>`` (or ``EXTEND``/``RELEASE`` with the instance), correlation id the request's
  ``correlation`` and the request's JSON attached whole. The idempotency key is ``exp-<verb>-<correlation>``, so a
  second pass, or one after a restart, replays the first send instead of mailing again.
- **Write back:** the ops agent answers with a ``reply`` carrying an ``OpsReply`` JSON attachment (``ready`` with its
  receipt, ``failed``, ``extended``, ``released`` or ``kept``). The relay hands it to the package with
  ``experiment provision <correlation> ...``, once: a correlation that is no longer open (the package holds its
  reply) is skipped.
- **No secrets:** a request or a reply in which a field is named like a secret (``password``, ``token``,
  ``credential``, ``secret``, ``bearer`` or ``*_password``/``*_token``/``*_credential``/``*_secret``) or a URL
  carries a password (``scheme://user:pass@host``) is refused with ``work_relay_experiment_secret_in_receipt``,
  naming each field path and never its value. Nothing is sent or written. A receipt names references only: the
  host, the instance id, URLs, the path of a secret file the ops agent keeps, and secret names.

The package's program is run through an injected callable, so tests need no built binary. In PR (c) the relay
service runs the send pass by itself; ``pb worker experiment-relay`` runs it by hand.
"""

from __future__ import annotations

import json
import re
from typing import Any, Callable, Mapping, Sequence

from ..contract.errors import DomainError

REQUEST_SCHEMA = "project-mgmt.provision-request/v1"  # runner/opsagent.go opsRequestSchema
VERBS = {"provision": "PROVISION", "extend": "EXTEND", "release": "RELEASE"}
REPLY_KINDS = {
    "provision": ("ready", "failed"),
    "extend": ("extended", "failed"),
    "release": ("released", "kept"),
}
SECRET_CODE = "work_relay_experiment_secret_in_receipt"
MAX_REQUESTS_PER_PASS = 50

_SECRET_KEYS = {
    "bearer", "token", "credential", "secret", "password", "passwd",
    # named, since a bare "_key" suffix would catch idempotency_key and the like
    "apikey", "api_key", "access_key", "secret_key", "private_key",
}
_SECRET_SUFFIXES = ("_token", "_credential", "_secret", "_password")
# anywhere in a value, so a credential URL inside a command or a note is caught too
_URL_PASSWORD = re.compile(r"\b[a-z][a-z0-9+.-]*://[^/?#@\s:]*:[^/?#@\s]*@", re.IGNORECASE)

Program = Callable[[Sequence[str]], Any]  # runs ``experiment ... <args>``, returns its parsed JSON output
Send = Callable[[Mapping[str, Any], str, str, str, str], Mapping[str, Any]]
# send(request, subject, body, idempotency_key, attachment_json) -> the queued mail's receipt


def secret_fields(value: Any, path: tuple[str, ...] = ()) -> list[str]:
    """The field paths that carry or name a secret, never their values."""

    found: list[str] = []
    if isinstance(value, Mapping):
        for key, child in value.items():
            current = (*path, str(key))
            normalized = str(key).strip().lower()
            if normalized in _SECRET_KEYS or normalized.endswith(_SECRET_SUFFIXES):
                found.append(".".join(current))
                continue
            found.extend(secret_fields(child, current))
    elif isinstance(value, (list, tuple)):
        for index, child in enumerate(value):
            found.extend(secret_fields(child, (*path, str(index))))
    elif isinstance(value, str) and _URL_PASSWORD.search(value):
        found.append(".".join(path) or "(value)")
    return found


def idempotency_key(request: Mapping[str, Any]) -> str:
    return f"exp-{request['kind']}-{request['correlation']}"


def subject(request: Mapping[str, Any]) -> str:
    text = f"{VERBS[request['kind']]} {request.get('experiment') or '?'}/{request.get('fold') or '?'}"
    instance = str(request.get("instance") or "").strip()
    return f"{text} {instance}" if instance and request["kind"] != "provision" else text


def body(request: Mapping[str, Any]) -> str:
    kind = request["kind"]
    lines = [
        f"{VERBS[kind]} for experiment {request.get('experiment') or '?'}, fold {request.get('fold') or '?'}"
        f" on host {request.get('host') or '?'}.",
    ]
    if kind == "provision":
        refs = ", ".join(f"{name} {ref}" for name, ref in sorted((request.get("refs") or {}).items()))
        lines.append(f"Product: {request.get('product') or '?'}" + (f" at {refs}." if refs else "."))
    else:
        lines.append(f"Instance: {request.get('instance') or '?'}.")
    if request.get("lease_until"):
        lines.append(f"Lease until: {request['lease_until']}.")
    if request.get("answer_by"):
        lines.append(f"Answer by: {request['answer_by']}.")
    answers = " or ".join(REPLY_KINDS[kind])
    lines.append(
        f"The request is attached whole. Answer with a reply to this message attaching an OpsReply JSON "
        f"(kind {answers}; a ready receipt names the instance, its commits and where it is reached, and never a "
        f"secret: only references such as a secret file's path or a secret's name)."
    )
    return "\n".join(lines)


def _request_shape(request: Mapping[str, Any]) -> str:
    if str(request.get("schema") or "") != REQUEST_SCHEMA:
        return "schema"
    if str(request.get("kind") or "") not in VERBS:
        return "kind"
    for name in ("correlation", "to"):
        if not str(request.get(name) or "").strip():
            return name
    return ""


def open_requests(program: Program) -> list[dict[str, Any]]:
    listed = program(["provisions"])
    rows = listed.get("provisions") if isinstance(listed, Mapping) else None
    if not isinstance(rows, list):
        raise DomainError(
            "work_relay_experiment_program_output",
            "experiment provisions did not print {\"provisions\": [...]}.",
            status=502,
        )
    return [dict(row) for row in rows if isinstance(row, Mapping)]


def send_pass(program: Program, send: Send, *, limit: int = MAX_REQUESTS_PER_PASS) -> dict[str, Any]:
    """Mail every open request once; refuse a malformed one or one carrying a secret, naming why."""

    rows = open_requests(program)
    sent: list[dict[str, Any]] = []
    refused: list[dict[str, Any]] = []
    for request in rows[:limit]:
        correlation = str(request.get("correlation") or "")
        bad = _request_shape(request)
        if bad:
            refused.append({"code": "work_relay_experiment_request_invalid", "correlation": correlation,
                            "field": bad, "message": f"The request's {bad} is missing or unknown."})
            continue
        fields = secret_fields(request)
        if fields:
            refused.append({"code": SECRET_CODE, "correlation": correlation, "fields": fields,
                            "message": "The request names a secret; nothing was sent."})
            continue
        key = idempotency_key(request)
        receipt = send(request, subject(request), body(request), key,
                       json.dumps(request, indent=2, sort_keys=True))
        sent.append({"correlation": correlation, "kind": request["kind"], "to": request["to"],
                     "idempotency_key": key, "message_ref": str(receipt.get("message_ref") or "")})
    return {"open": len(rows), "sent": sent, "refused": refused, "deferred": max(0, len(rows) - limit)}


def write_back(program: Program, reply: Mapping[str, Any], *, sender: str, correlation: str = "",
               write_receipt: Callable[[Mapping[str, Any]], str] | None = None) -> dict[str, Any]:
    """Hand one ops agent's reply to the package, once.

    ``sender`` is the mail's sender: it must be the ops agent the request was sent to (its ``to``), or the reply is
    refused, so no other worker can answer for it. ``correlation`` is the mail's correlation id; the reply's own must
    agree when it names one. A reply whose request is no longer open is skipped (``state: skipped``): the package
    already holds its answer.
    """

    own = str(reply.get("correlation") or "").strip()
    correlation = str(correlation or "").strip()
    if own and correlation and own != correlation:
        raise DomainError(
            "work_relay_experiment_reply_correlation_mismatch",
            "The reply's correlation differs from the mail's.",
            status=409,
            details={"mail": correlation, "reply": own},
        )
    correlation = correlation or own
    if not correlation:
        raise DomainError("work_relay_experiment_reply_invalid", "The reply names no correlation.", status=422)
    request = next((r for r in open_requests(program) if str(r.get("correlation") or "") == correlation), None)
    if request is None:
        return {"state": "skipped", "correlation": correlation,
                "reason": "no open request with this correlation: the package holds its reply already, or never sent it"}
    expected = str(request.get("to") or "").strip().lower()
    if not expected or str(sender or "").strip().lower() != expected:
        raise DomainError(
            "work_relay_experiment_reply_sender_mismatch",
            "Only the ops agent the request was sent to may answer it; nothing was written.",
            status=403,
            details={"correlation": correlation, "sender": str(sender or ""), "expected": expected},
        )
    fields = secret_fields(reply)
    if fields:
        raise DomainError(SECRET_CODE, "The reply names a secret; nothing was written.", status=422,
                          details={"correlation": correlation, "fields": fields})
    kind = str(reply.get("kind") or "").strip()
    allowed = REPLY_KINDS.get(str(request.get("kind") or ""), ())
    if kind not in allowed:
        raise DomainError(
            "work_relay_experiment_reply_kind_invalid",
            f"A {request.get('kind')} request is answered {' or '.join(allowed)}.",
            status=422,
            details={"correlation": correlation, "kind": kind},
        )
    args: list[str] = ["provision", correlation, kind]
    if kind == "ready":
        receipt = reply.get("receipt")
        if not isinstance(receipt, Mapping) or not receipt:
            raise DomainError("work_relay_experiment_reply_invalid", "A ready reply carries its receipt.",
                              status=422, details={"correlation": correlation})
        if write_receipt is None:
            raise DomainError("work_relay_experiment_reply_invalid", "No place to write the receipt.", status=500)
        args.append(write_receipt(receipt))
    elif kind in {"failed", "kept"}:
        reason = str(reply.get("reason") or "").strip()
        if not reason:
            raise DomainError("work_relay_experiment_reply_invalid", f"A {kind} reply says why.", status=422,
                              details={"correlation": correlation})
        args.append(reason)
    program(args)
    return {"state": "written", "correlation": correlation, "kind": kind, "request_kind": request["kind"]}


__all__ = [
    "MAX_REQUESTS_PER_PASS", "REPLY_KINDS", "REQUEST_SCHEMA", "SECRET_CODE", "VERBS", "body", "idempotency_key",
    "open_requests", "secret_fields", "send_pass", "subject", "write_back",
]
