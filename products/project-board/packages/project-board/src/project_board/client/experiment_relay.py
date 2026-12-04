"""The experiment relay: an experiment's requests to ops agents as board mail, and their replies written back (W1067, PR b).

The Project Core package (pb-knowledge-base) writes each request to an experiment host's ops agent (PROVISION, EXTEND, RELEASE) into
the run's store; ``experiment provisions`` lists the ones still open. The package has no board identity (W1067
design, ask 6), so the agent running the experiment carries them (design note point 3, amendment 1):

- **Send** (``pb worker experiment-relay``): each open request goes once as a ``request`` mail to its ``to`` (the ops
  agent's stable name), subject ``PROVISION <experiment>/<fold>`` (EXTEND/RELEASE add the instance), correlation id
  the request's ``correlation``, the request's JSON attached whole, idempotency key ``exp-<verb>-<correlation>``.
  A request already admitted is not sent again and does not count against the pass's limit, so a pending or refused
  request never holds back the ones after it.
- **Answer** (``pb worker experiment-reply``, the ops agent): the reply is checked against the leased request and for
  secrets before anything is queued, then sent as a ``reply`` to that request with the request's source ref in its
  payload (``experiment_request_ref``) and the checked OpsReply attached.
- **Write back** (``pb worker experiment-relay --message-ref``): before its attachment is read, the mail must be a
  ``reply``, from the request's ``to``, on the request's correlation, naming the source ref this agent's own send of
  that request recorded. Then the reply is checked again (defence in depth) and handed to the package once
  (``experiment provision <correlation> ...``); a correlation no longer open is skipped.
- **No secrets, and no untrusted values in diagnostics.** A field named like a secret or a value holding a URL with a
  password is refused with ``work_relay_experiment_secret_in_receipt``. Refusals carry fixed codes, this agent's own
  values (the request's correlation and ``to``) and sanitized field paths, never a value from the reply or the
  program's output.
"""

from __future__ import annotations

import hashlib
import json
import logging
import re
from typing import Any, Callable, Mapping, Sequence

from ..contract.errors import DomainError

REQUEST_SCHEMA = "project-mgmt.provision-request/v1"  # runner/opsagent.go opsRequestSchema
REPLY_SCHEMA = "project-mgmt.provision-reply/v1"  # runner/opsagent.go opsReplySchema
VERBS = {"provision": "PROVISION", "extend": "EXTEND", "release": "RELEASE"}
REPLY_KINDS = {
    "provision": ("ready", "failed"),
    "extend": ("extended", "failed"),
    "release": ("released", "kept"),
}
SECRET_CODE = "work_relay_experiment_secret_in_receipt"
REQUEST_REF_FIELD = "experiment_request_ref"
MAX_REQUESTS_PER_PASS = 50
MAX_REASON = 2000

LOGGER = logging.getLogger(__name__)
# A fixed, safe sentence per refusal code: the person sees the same code and reason that is logged.
# Never built from the request, the receipt or a program's output.
REASONS = {
    "work_relay_experiment_request_invalid": "The run's request is incomplete or malformed; it was not sent.",
    SECRET_CODE: "The run's request carries or names a secret; it was not sent.",
    "work_worker_not_found": "Its recipient is not a stable worker name on this project; it was not sent.",
    "work_relay_experiment_request_refused_by_board": (
        "The board refused its mail; it is held back and sent again after a wait."),
}
GENERIC_REASON = "The board refused this request's mail; it was not sent."


def reason_for(code: str) -> str:
    """The fixed sentence the person sees next to ``code``."""

    return REASONS.get(str(code or ""), GENERIC_REASON)


def _log_decision(outcome: str, code: str, *, step: str, context: Mapping[str, Any] | None, correlation: str) -> None:
    """One line per per-request decision: its code, step and safe ids, never request content or receipt fields."""

    context = context or {}
    LOGGER.info(
        'experiment request %s code=%s step=%s project=%s worker=%s correlation=%s reason="%s"',
        outcome, code, step, str(context.get("project") or ""), str(context.get("worker") or ""), correlation,
        reason_for(code),
    )
MAX_PATHS = 20

_SECRET_KEYS = {
    "bearer", "token", "credential", "secret", "password", "passwd",
    # named, since a bare "_key" suffix would catch idempotency_key and the like
    "apikey", "api_key", "access_key", "secret_key", "private_key",
}
_SECRET_SUFFIXES = ("_token", "_credential", "_secret", "_password")
# anywhere in a value, so a credential URL inside a command or a note is caught too
_URL_PASSWORD = re.compile(r"\b[a-z][a-z0-9+.-]*://[^/?#@\s:]*:[^/?#@\s]*@", re.IGNORECASE)
_SAFE_ID = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._-]{0,119}$")


def safe_correlation(value: Any) -> str:
    """A correlation fit for a log line or an answer: itself when it is a safe id, else "(invalid)"."""

    text = str(value or "")
    return text if _SAFE_ID.match(text) else "(invalid)"
_SAFE_WORKER = re.compile(r"^[a-z0-9][a-z0-9._@-]{0,127}$")

Program = Callable[[Sequence[str]], Any]  # runs ``experiment ... <args>``, returns its parsed JSON output
Send = Callable[[Mapping[str, Any], str, str, str, str], Mapping[str, Any]]
# send(request, subject, body, idempotency_key, attachment_json) -> the queued mail's receipt


def _segment(value: Any) -> str:
    """A field name as diagnostics may show it: no control characters, no markup, bounded."""

    return re.sub(r"[^A-Za-z0-9_-]", "?", str(value))[:40] or "?"


def secret_fields(value: Any, path: tuple[str, ...] = ()) -> list[str]:
    """The sanitized paths of fields that carry or name a secret (at most 20), never their values."""

    found: list[str] = []
    if isinstance(value, Mapping):
        for key, child in value.items():
            current = (*path, _segment(key))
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
    return found[:MAX_PATHS]


def _refuse_secrets(value: Any, *, correlation: str, what: str) -> None:
    fields = secret_fields(value)
    if fields:
        raise DomainError(SECRET_CODE, f"The {what} names a secret; nothing was sent or written.", status=422,
                          details={"correlation": correlation, "fields": fields})


def idempotency_key(request: Mapping[str, Any]) -> str:
    return f"exp-{request['kind']}-{request['correlation']}"


def _label(request: Mapping[str, Any]) -> str:
    return f"{_segment(request.get('experiment') or '?')}/{_segment(request.get('fold') or '?')}"


def subject(request: Mapping[str, Any]) -> str:
    text = f"{VERBS[request['kind']]} {_label(request)}"
    instance = str(request.get("instance") or "").strip()
    return f"{text} {_segment(instance)}" if instance and request["kind"] != "provision" else text


def body(request: Mapping[str, Any]) -> str:
    kind = request["kind"]
    lines = [f"{VERBS[kind]} for {_label(request)} on host {_segment(request.get('host') or '?')}."]
    if kind == "provision":
        lines.append(f"Product: {_segment(request.get('product') or '?')}; its refs are in the attached request.")
    else:
        lines.append(f"Instance: {_segment(request.get('instance') or '?')}.")
    answers = " or ".join(REPLY_KINDS[kind])
    lines.append(
        f"Answer with: pb worker experiment-reply --project-ref <project> --message-ref <this message> --lease-id "
        f"<its lease> --reply-file reply.json (kind {answers}). A receipt names references only: the host, the "
        f"instance id, URLs, the path of a secret file you keep, secret names."
    )
    return "\n".join(lines)


def request_problem(request: Mapping[str, Any]) -> str:
    """The first malformed field of a request ('' when it is well formed); its value is never echoed."""

    if str(request.get("schema") or "") != REQUEST_SCHEMA:
        return "schema"
    if str(request.get("kind") or "") not in VERBS:
        return "kind"
    if not _SAFE_ID.match(str(request.get("correlation") or "")):
        return "correlation"
    if not _SAFE_WORKER.match(str(request.get("to") or "").strip().lower()):
        return "to"
    return ""


def open_requests(program: Program) -> list[dict[str, Any]]:
    listed = program(["provisions"])
    rows = listed.get("provisions") if isinstance(listed, Mapping) else None
    if not isinstance(rows, list):
        raise DomainError("work_relay_experiment_program_output",
                          "experiment provisions did not print {\"provisions\": [...]}.", status=502)
    return [dict(row) for row in rows if isinstance(row, Mapping)]


def send_pass(program: Program, send: Send, *, admitted: Callable[[str], bool],
              held: Callable[[str], str] = lambda key: "",
              limit: int = MAX_REQUESTS_PER_PASS,
              context: Mapping[str, Any] | None = None) -> dict[str, Any]:
    """Mail each open request not admitted yet, at most ``limit`` new ones; name every refusal by code.

    A refusal that belongs to one request (its recipient cannot be reached, its mail is not admitted) is reported
    for that request and the pass goes on; a failure of the channel or host is raised by the caller before the
    pass. ``held(key)`` names why a request is held back for now (a delivery the board refused, waiting out its
    backoff), so a request refused over and over never takes the pass's budget.
    """

    rows = open_requests(program)
    sent: list[dict[str, Any]] = []
    already: list[str] = []
    refused: list[dict[str, Any]] = []
    waiting: list[dict[str, Any]] = []
    deferred = 0
    def refuse(code: str, correlation: str, **extra: Any) -> None:
        refused.append({"code": code, "reason": reason_for(code), "correlation": correlation, **extra})
        _log_decision("refused", code, step="experiment.send", context=context, correlation=correlation)

    for request in rows:
        bad = request_problem(request)
        if bad:
            correlation = str(request.get("correlation") or "")
            refuse("work_relay_experiment_request_invalid",
                   correlation if _SAFE_ID.match(correlation) else "(invalid)", field=bad)
            continue
        correlation = str(request["correlation"])
        fields = secret_fields(request)
        if fields:
            refuse(SECRET_CODE, correlation, fields=fields)
            continue
        key = idempotency_key(request)
        if admitted(key):
            already.append(correlation)
            continue
        reason = held(key)
        if reason:
            waiting.append({"code": reason, "reason": reason_for(reason), "correlation": correlation})
            _log_decision("held", reason, step="experiment.send", context=context, correlation=correlation)
            continue
        if len(sent) >= limit:
            deferred += 1
            continue
        try:
            receipt = send(request, subject(request), body(request), key,
                           json.dumps(request, indent=2, sort_keys=True))
        except DomainError as error:  # this request's own refusal: report it and go on with the next
            refuse(error.code, correlation)
            continue
        sent.append({"correlation": correlation, "kind": request["kind"], "to": str(request["to"]).lower(),
                     "idempotency_key": key, "message_ref": str(receipt.get("message_ref") or ""),
                     "outbox_id": str(receipt.get("outbox_id") or "")})
    return {"open": len(rows), "sent": sent, "already_sent": already, "refused": refused, "held": waiting,
            "deferred": deferred}


def receipt_problem(receipt: Any) -> str:
    """The first field of a READY receipt the package would refuse ('' when it would accept it).

    The package's own check (``checkReceipt``, runner/opsagent.go): an instance id; the commits it was built from,
    each with its commit; a location with a path or a URL; a path relative to the experiment agent's workspaces
    folder, never absolute and never through ``..``.
    """

    if not isinstance(receipt, Mapping):
        return "receipt"
    if not isinstance(receipt.get("instance"), str) or not receipt["instance"].strip():
        return "instance"
    commits = receipt.get("commits")
    if not isinstance(commits, Mapping) or not commits:
        return "commits"
    if any(not isinstance(commit, str) or not commit.strip() for commit in commits.values()):
        return "commits"
    location = receipt.get("location") if isinstance(receipt.get("location"), Mapping) else {}
    path = location.get("path") if isinstance(location.get("path"), str) else ""
    url = location.get("url") if isinstance(location.get("url"), str) else ""
    if not path.strip() and not url.strip():
        return "location"
    if path and (path.startswith(("/", "\\")) or re.match(r"^[A-Za-z]:", path) or ".." in path):
        return "location.path"
    return ""


def reply_key(request: Mapping[str, Any], request_ref: str, reply: Mapping[str, Any]) -> str:
    """The ops agent's idempotency key for one reply: the request it answers (its correlation and the admitted
    request's source ref) and the reply's own content. A retry of the same reply replays; a corrected reply is a new
    send. The run takes only the first reply it accepts, so a reply already written is never replaced."""

    ref = hashlib.sha256(str(request_ref).encode("utf-8")).hexdigest()[:16]
    content = hashlib.sha256(json.dumps(reply, sort_keys=True, separators=(",", ":")).encode("utf-8")).hexdigest()
    return f"exp-reply-{request['correlation']}-{ref}-{content[:16]}"


def checked_reply(request: Mapping[str, Any], reply: Any) -> dict[str, Any]:
    """The reply as it may travel: its kind fits the request, it carries what that kind needs, and no secret.

    Only ``kind`` and the request's ``correlation``, with ``receipt`` or ``reason``, are kept.
    """

    correlation = str(request["correlation"])
    if not isinstance(reply, Mapping):
        raise DomainError("work_relay_experiment_reply_invalid", "The reply is not a JSON object.", status=422,
                          details={"correlation": correlation})
    own = reply.get("correlation")
    if own not in (None, "", correlation):
        raise DomainError("work_relay_experiment_reply_correlation_mismatch",
                          "The reply names another correlation; nothing was sent or written.", status=409,
                          details={"correlation": correlation})
    kind = str(reply.get("kind") or "").strip()
    allowed = REPLY_KINDS[str(request["kind"])]
    if kind not in allowed:
        raise DomainError("work_relay_experiment_reply_kind_invalid",
                          f"A {request['kind']} request is answered {' or '.join(allowed)}.", status=422,
                          details={"correlation": correlation, "allowed": list(allowed)})
    _refuse_secrets(reply, correlation=correlation, what="reply")
    clean: dict[str, Any] = {"kind": kind, "correlation": correlation}
    if kind == "ready":
        receipt = reply.get("receipt")
        problem = receipt_problem(receipt)
        if problem:
            raise DomainError(
                "work_relay_experiment_reply_invalid",
                "A ready receipt names its instance, each commit it was built from, and a location with a url or a "
                "relative path, as the package requires.",
                status=422, details={"correlation": correlation, "field": f"receipt.{problem}"},
            )
        clean["receipt"] = dict(receipt)
    elif kind in {"failed", "kept"}:
        reason = reply.get("reason")
        if not isinstance(reason, str) or not reason.strip() or len(reason) > MAX_REASON:
            raise DomainError("work_relay_experiment_reply_invalid",
                              f"A {kind} reply says why, in at most {MAX_REASON} characters.", status=422,
                              details={"correlation": correlation})
        clean["reason"] = reason.strip()
    return clean


def bind_reply(program: Program, mail: Mapping[str, Any], *,
               sent_ref: Callable[[Mapping[str, Any]], str]) -> dict[str, Any] | None:
    """The open request a leased reply answers, checked from the mail's envelope alone, or None when not open.

    ``mail`` holds the envelope: ``kind``, ``sender``, ``correlation_id`` and ``request_ref`` (the reply payload's
    ``experiment_request_ref``). ``sent_ref(request)`` is the source ref this agent's own send recorded.
    """

    if str(mail.get("kind") or "") != "reply":
        raise DomainError("work_relay_experiment_reply_not_a_reply",
                          "Only a reply mail answers an experiment request; nothing was written.", status=409)
    correlation = str(mail.get("correlation_id") or "")
    if not _SAFE_ID.match(correlation):
        raise DomainError("work_relay_experiment_reply_invalid",
                          "The mail carries no experiment correlation; nothing was written.", status=422)
    request = next((r for r in open_requests(program)
                    if not request_problem(r) and str(r["correlation"]) == correlation), None)
    if request is None:
        return None
    expected = str(request["to"]).strip().lower()
    if str(mail.get("sender") or "").strip().lower() != expected:
        raise DomainError("work_relay_experiment_reply_sender_mismatch",
                          "Only the ops agent the request was sent to may answer it; nothing was written.",
                          status=403, details={"correlation": correlation, "expected": expected})
    recorded = str(sent_ref(request) or "")
    if not recorded or str(mail.get("request_ref") or "") != recorded:
        raise DomainError("work_relay_experiment_reply_request_mismatch",
                          "The reply does not answer the request this agent sent; nothing was written.",
                          status=409, details={"correlation": correlation})
    return request


def apply_reply(program: Program, request: Mapping[str, Any], reply: Any, *,
                write_receipt: Callable[[Mapping[str, Any]], str]) -> dict[str, Any]:
    """Check the reply again and hand it to the package once."""

    clean = checked_reply(request, reply)
    args: list[str] = ["provision", str(request["correlation"]), clean["kind"]]
    if clean["kind"] == "ready":
        args.append(write_receipt(clean["receipt"]))
    elif clean["kind"] in {"failed", "kept"}:
        args.append(clean["reason"])
    program(args)
    return {"state": "written", "correlation": str(request["correlation"]), "kind": clean["kind"],
            "request_kind": str(request["kind"])}


def reply_subject(request: Mapping[str, Any], kind: str) -> str:
    return f"{kind.upper()} {_label(request)}"


__all__ = [
    "MAX_REQUESTS_PER_PASS", "REPLY_KINDS", "REQUEST_REF_FIELD", "REQUEST_SCHEMA", "SECRET_CODE", "VERBS",
    "apply_reply", "bind_reply", "body", "checked_reply", "idempotency_key", "open_requests", "receipt_problem",
    "reply_key", "reply_subject", "request_problem", "secret_fields", "send_pass", "subject",
]
