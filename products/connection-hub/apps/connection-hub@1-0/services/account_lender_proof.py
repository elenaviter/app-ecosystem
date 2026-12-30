# SPDX-License-Identifier: MIT
# Copyright (c) 2026 Elena Viter

"""Connection Hub's signed question to an application: is this person an owner or admin of this project now?

Asked at each call through an account the project may use, and before a person's yes is saved. The scheme is the
admission proof with the secret the two applications share. The answer repeats the question, so an answer to another
question is none. No nonce is kept: a copied question gets the same yes or no again, inside the clock window.

The same scheme tells the application, before a yes is saved, which accounts its project is about to use, so that it can
say so to the people whose agents are there. A copy repeats the ``request_id``, for which the application writes once.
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
ACCOUNTS_ALLOWED_OPERATION = "project_account_allowed"
ACCOUNT_LENDERS_OPERATION = "project_account_lenders_standing"
SERVICES_CHANGED_OPERATION = "project_services_changed"
ACCOUNT_USES_OPERATION = "project_account_uses_read"
WAITING_CALL_OPERATION = "project_waiting_call_changed"
EXECUTION_RECEIPT_OPERATION = "connector_server_execution_record"
_PROTOCOL = "account-lender.v1"
_ALLOWED_PROTOCOL = "account-allowed.v1"
_STANDING_PROTOCOL = "connection-hub.project-account-standing.v1"
_USES_PROTOCOL = "connection-hub.project-account-uses.v1"
_WAITING_PROTOCOL = "connection-hub.project-waiting-call-changed.v1"
_CHANGED_PROTOCOL = "connection-hub.project-services-changed.v1"
_EXECUTION_RECEIPT_PROTOCOL = "connection-hub.connector-server-execution.v1"
#: How many yeses one question is about at most.
MAX_ASKED = 500
#: How many services of one agent's list.
MAX_USES = 100
_ALLOWED_FIELDS = ("request_id", "tenant", "project", "project_ref", "subject", "accounts")
_FIELDS = ("request_id", "tenant", "project", "project_ref", "subject", "caller", "for_page")
#: Asked beside them about an outside server: its address, and whether only the lender's own agents are to use it.
_ABOUT_A_SERVER = ("service", "own_agents")
_SERVER_PROTOCOL = "account-lender.v2"
#: Asked beside them where it matters which agent calls, not whose: the Card it shows. The answer names the agent.
_WHICH_AGENT = "agent_card"
_REQUEST_ID = re.compile(r"[A-Za-z0-9_-]{16,64}")

from .an_hour import an_hour
from .call_permit import machine_key


class AccountLenderAnswerInvalid(ValueError):
    """The answer isn't one to this question."""


def _about_a_server(request: Mapping[str, Any]) -> bool:
    return "service" in request


def _valid(request: Any) -> bool:
    if isinstance(request, Mapping) and _WHICH_AGENT in request:
        card = request[_WHICH_AGENT]
        if not isinstance(card, str) or not 0 < len(card) <= 256:
            return False
        request = {name: value for name, value in request.items() if name != _WHICH_AGENT}
    if isinstance(request, Mapping) and _about_a_server(request):
        address, own = request["service"], request.get("own_agents")
        if not isinstance(address, str) or not 0 < len(address) <= 2048 or type(own) is not bool:
            return False
        request = {name: value for name, value in request.items() if name not in _ABOUT_A_SERVER}
    return (isinstance(request, Mapping) and set(request) == set(_FIELDS) and type(request["for_page"]) is bool
            and all(isinstance(request[name], str) and len(request[name]) <= 512 for name in _FIELDS[:-1])
            and all(request[name] for name in _FIELDS[:-2])   # only ``caller`` may be empty
            and _REQUEST_ID.fullmatch(request["request_id"]) is not None)


def _signed(application: str, request: Mapping[str, Any], operation: str = ACCOUNT_LENDER_OPERATION,
            protocol: str = _PROTOCOL) -> tuple[str, AdmissionRequest]:
    text = json.dumps(dict(request), sort_keys=True, separators=(",", ":"), ensure_ascii=True)
    return f"{protocol}:{request['request_id']}", AdmissionRequest(
        resource=application, operation=operation,
        invocation_id=request["request_id"],
        request_digest=hashlib.sha256(text.encode()).hexdigest(), approval_context={"protocol": protocol})


def _body(secret: str | bytes, request: dict[str, Any], token: str, signed: AdmissionRequest, now: int | None) -> dict[str, Any]:
    timestamp, nonce = str(int(time.time()) if now is None else int(now)), secrets.token_urlsafe(24)
    return {"request": request, "service_proof": {
        "service_id": PEER_PROOF_SERVICE_ID, "timestamp": timestamp, "nonce": nonce,
        "signature": sign_admission_request(secret=secret, service_id=PEER_PROOF_SERVICE_ID, timestamp=timestamp,
                                            nonce=nonce, delegated_token=token, request=signed)}}


def sign_account_lender_question(
    *, secret: str | bytes, application: str, tenant: str, project: str, project_ref: str, subject: str,
    caller: str = "", for_page: bool = False, service: str = "", own_agents: bool = False, agent_card: str = "",
    now: int | None = None,
) -> dict[str, Any]:
    """The body to send. ``subject`` lends the account, ``caller`` is the person whose agent uses it now, ``agent_card`` that
    agent's Card, where the answer has to name the agent.

    With ``service``, the address of an outside server, the question is whether they may lend that one: to the project,
    or with ``own_agents`` to their own agents there, for which any member may.
    """
    request = {"request_id": secrets.token_urlsafe(24), "tenant": tenant, "project": project,
               "project_ref": project_ref, "subject": subject, "caller": caller,
               "for_page": for_page, **({"service": service, "own_agents": own_agents} if service else {}),
               **({_WHICH_AGENT: agent_card} if agent_card else {})}
    if not _valid(request):
        raise ValueError("account_lender_question_invalid")
    return _body(secret, request, *_signed(application, request, protocol=_protocol_of(request)), now)


def _protocol_of(request: Mapping[str, Any]) -> str:
    return _SERVER_PROTOCOL if _about_a_server(request) else _PROTOCOL


def sign_accounts_allowed(
    *, secret: str | bytes, application: str, tenant: str, project: str, project_ref: str, subject: str,
    accounts: list[dict[str, Any]], now: int | None = None,
) -> dict[str, Any]:
    """``subject`` is about to let the project use these accounts: ``{provider_id, name, rights}`` each."""
    request = dict(zip(_ALLOWED_FIELDS, (secrets.token_urlsafe(24), tenant, project, project_ref, subject, accounts)))
    return _body(secret, request, *_signed(application, request, ACCOUNTS_ALLOWED_OPERATION, _ALLOWED_PROTOCOL), now)


def sign_standing_question(
    *, secret: str | bytes, application: str, tenant: str, project: str, asked: list[dict[str, Any]], now: int | None = None,
) -> dict[str, Any]:
    """Many yeses at once: ``{project_ref, subject, service, own_agents}`` each, ``service`` empty for an account."""
    if not 0 < len(asked) <= MAX_ASKED:
        raise ValueError("account_lender_question_invalid")
    request = {"request_id": secrets.token_urlsafe(24), "tenant": tenant, "project": project, "asked": asked}
    return _body(secret, request, *_signed(application, request, ACCOUNT_LENDERS_OPERATION, _STANDING_PROTOCOL), now)


def sign_uses_question(
    *, secret: str | bytes, application: str, tenant: str, project: str, project_ref: str, caller: str,
    asked: list[dict[str, Any]], now: int | None = None,
) -> dict[str, Any]:
    """The services one person's agent may find in one project: ``{subject, service, own_agents}`` each."""
    if not 0 < len(asked) <= MAX_USES or not caller:
        raise ValueError("account_lender_question_invalid")
    request = {"request_id": secrets.token_urlsafe(24), "tenant": tenant, "project": project, "project_ref": project_ref,
               "caller": caller, "asked": asked}
    return _body(secret, request, *_signed(application, request, ACCOUNT_USES_OPERATION, _USES_PROTOCOL), now)


def read_uses_answer(question: Mapping[str, Any], answer: Any) -> list[dict[str, Any]]:
    """For each, in the order asked, what ``read_account_lender_answer`` gives for it alone. One that can't be read is no answer
    to the others either."""
    uses, asked = answer.get("uses") if told(question, answer) else None, question["request"]["asked"]
    if not isinstance(uses, list) or len(uses) != len(asked) or not all(isinstance(one, Mapping) for one in uses):
        raise AccountLenderAnswerInvalid("account_lender_answer_invalid")
    return [read_account_lender_answer({"request": of}, {**one, "ok": True, "request": of}) for of, one in zip(asked, uses)]


def sign_services_changed(
    *, secret: str | bytes, application: str, tenant: str, project: str, project_ref: str, subject: str, own_agents: bool,
    now: int | None = None,
) -> dict[str, Any]:
    """What agents may use in this project is another now; with ``own_agents`` only for those of ``subject``."""
    request = {"request_id": secrets.token_urlsafe(24), "tenant": tenant, "project": project, "project_ref": project_ref,
               "subject": subject, "own_agents": own_agents}
    return _body(secret, request, *_signed(application, request, SERVICES_CHANGED_OPERATION, _CHANGED_PROTOCOL), now)


def sign_waiting_call_changed(
    *, secret: str | bytes, application: str, tenant: str, project: str, project_ref: str, subject: str, id: str,  # noqa: A002
    machine_id: str, session_id: str, state: str, now: int | None = None,
) -> dict[str, Any]:
    """A call waits for the account's owner ``subject``, or has its answer or its end. Nothing of the call itself is in it."""
    request = {"request_id": secrets.token_urlsafe(24), "tenant": tenant, "project": project, "project_ref": project_ref,
               "subject": subject, "id": id, "machine_id": machine_id, "session_id": session_id, "state": state}
    return _body(secret, request, *_signed(application, request, WAITING_CALL_OPERATION, _WAITING_PROTOCOL), now)


def sign_execution_receipt(
    *, secret: str | bytes, application: str, tenant: str, project: str, project_ref: str, owner: str, id: str,  # noqa: A002
    executed_at: int, bytes_sent: int, bytes_received: int, now: int | None = None,
) -> dict[str, Any]:
    """One call ran through this server because ``owner`` chose that, with so many bytes. Sent again it has the same ``id``."""
    request = {"request_id": id, "execution_id": id, "tenant": tenant, "project": project, "project_ref": project_ref, "owner": owner,
               "executed_at": executed_at, "bytes_sent": bytes_sent, "bytes_received": bytes_received}
    return _body(secret, request, *_signed(application, request, EXECUTION_RECEIPT_OPERATION, _EXECUTION_RECEIPT_PROTOCOL), now)


def receipt_heard(sent: Mapping[str, Any], answer: Any) -> bool:
    """Whether the application has this receipt; ``counted`` false: it had it already."""
    return (isinstance(answer, Mapping) and answer.get("ok") is True and answer.get("request_id") == sent["request"]["request_id"]
            and type(answer.get("counted")) is bool)


def read_standing_answer(question: Mapping[str, Any], answer: Any) -> list[str]:
    """The term of each lender now, in the order asked; empty when they may not lend that any more."""
    terms = answer.get("terms") if told(question, answer) else None
    if (not isinstance(terms, list) or len(terms) != len(question["request"]["asked"])
            or any(not isinstance(term, str) for term in terms)):
        raise AccountLenderAnswerInvalid("account_lender_answer_invalid")
    return terms


def told(sent: Mapping[str, Any], answer: Any) -> bool:
    """Whether the application answered to exactly this that it told its people."""
    return (isinstance(answer, Mapping) and answer.get("ok") is True and isinstance(answer.get("request"), Mapping)
            and dict(answer["request"]) == dict(sent["request"]))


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
    token, signed = _signed(application, request, protocol=_protocol_of(request))
    return verify_admission_request(
        secret=secret, delegated_token=token, request=signed, max_clock_skew_seconds=max_clock_skew_seconds, now=now,
        proof=ServiceProof(**{name: str(raw.get(name) or "")
                              for name in ("service_id", "timestamp", "nonce", "signature")}))


MOST_TICKS = 255   # of one service; the application keeps no more either
MOST_REMOVED_TICKS = 1000
AS_BEFORE = "as_before"   # in place of the list of allowed tools


def read_account_lender_answer(question: Mapping[str, Any], answer: Any) -> dict[str, Any]:
    """``{admin, term, project_title, paused_until, chosen, service_name, way, without_asking, an_hour}`` from an answer to exactly this question.

    ``admin``: they may lend this, by their role. ``chosen``: the project uses this server in this way now; asked about
    a server, an application that doesn't say it has given no answer.
    ``service_name``: what the project calls this server. It becomes the title of its tools, so only a short line of
    letters that can be seen is taken; anything else counts as not said.
    ``paused_until``: the application lets the lender or the caller rest until then; empty when it doesn't.
    ``way``: how the project uses this server, ``personal``, ``shared`` or ``off``; empty when nobody chose, it isn't on the
    project's list, or the application doesn't say.
    ``without_asking``: ``{tool: mark}``, the sending tools of this server for which the project has ticked that their account's
    owner may pick "always". The mark is another one after every ticking. Anything but a short list of names counts as none.
    ``without_asking_removed``: valid history of removed ticks for this service, or absent when the history is unknown.
    ``allowed_tools``: the tools an admin of the project allowed at this service. ``as_before`` instead: the service was in use before
    there were such tables and no admin has saved one yet, so none limits it. Absent when nobody has filled the table of a newer one,
    or when it can't be read: then no tool is allowed.
    ``agent``: the name of the agent whose Card was asked about, the same after a new session or a new Card; empty when the
    application doesn't know it or wasn't asked.
    ``agent_suspended``: that agent's person put it on hold. Absent: they didn't, or the application doesn't say.
    ``machine_key``: the lasting public key of the machine where that agent runs, said only of a machine that is its person's own
    (``call_permit``); empty: this server makes the call.
    ``server_only``: the account's owner chose that calls of their added services run through this server; then there is no
    ``machine_key``. Absent: they didn't. ``server_traffic_left`` beside it: whether their month has traffic left for it; absent when
    the application doesn't say. ``server_way_closed`` beside it: ``paused_until`` stands there only because the application doesn't
    offer that way now, and nobody's month is used up.
    ``an_hour``: how much may be written in an hour (``an_hour``); what the application doesn't say is as at the start.
    ``an_hour_default``: the project has no override and the service's default applies.
    """
    if (not isinstance(answer, Mapping) or answer.get("ok") is not True or type(answer.get("admin")) is not bool
            or not isinstance(answer.get("request"), Mapping) or dict(answer["request"]) != dict(question["request"])):
        raise AccountLenderAnswerInvalid("account_lender_answer_invalid")
    term, title, paused = answer.get("term"), answer.get("project_title"), answer.get("paused_until")
    if paused is not None and (not isinstance(paused, str) or len(paused) > 64):
        raise AccountLenderAnswerInvalid("account_lender_answer_invalid")
    if answer["admin"] and (not isinstance(term, str) or not 0 < len(term) <= 512):
        raise AccountLenderAnswerInvalid("account_lender_answer_invalid")
    chosen = answer.get("chosen") if _about_a_server(question["request"]) else True
    if type(chosen) is not bool:
        raise AccountLenderAnswerInvalid("account_lender_answer_invalid")
    name = answer.get("service_name")
    named = isinstance(name, str) and len(name) <= 160 and name.isprintable() and name == " ".join(name.split())
    way = answer.get("way") if answer["admin"] and _about_a_server(question["request"]) else ""
    ticks = answer.get("without_asking") if answer["admin"] and _about_a_server(question["request"]) else None
    if not isinstance(ticks, dict) or len(ticks) > MOST_TICKS or not all(
            isinstance(one, str) and 0 < len(one) <= 128 and isinstance(mark, str) and 0 < len(mark) <= 64 for one, mark in ticks.items()):
        ticks = {}
    removed = answer.get("without_asking_removed")
    known_removals = (answer["admin"] and chosen and _about_a_server(question["request"]) and isinstance(removed, list)
                      and len(removed) <= MOST_REMOVED_TICKS
                      and all(isinstance(tool, str) and 0 < len(tool) <= 128 and tool.isprintable() and tool == tool.strip() for tool in removed))
    allowed = answer.get("allowed_tools")
    known_table = (answer["admin"] and chosen and _about_a_server(question["request"]) and isinstance(allowed, list) and len(allowed) <= MOST_TICKS
                   and all(isinstance(tool, str) and 0 < len(tool) <= 128 and tool.isprintable() and tool == tool.strip() for tool in allowed))
    as_before = answer["admin"] and chosen and _about_a_server(question["request"]) and allowed == AS_BEFORE
    agent = answer.get("agent") if _WHICH_AGENT in question["request"] else ""
    known = isinstance(agent, str) and len(agent) <= 512 and agent.isprintable()
    server_only = answer["admin"] and chosen and _about_a_server(question["request"]) and answer.get("server_only") is True
    left = answer.get("server_traffic_left")
    machine = machine_key(answer.get("machine_key")) if answer["admin"] and not server_only and _WHICH_AGENT in question["request"] else ""
    label = answer.get("machine_label")
    named_machine = (chosen and machine and isinstance(label, str) and 0 < len(label) <= 160
                     and label.isprintable() and label == label.strip())
    return {"agent": agent if known else "",
            **({"agent_suspended": True} if _WHICH_AGENT in question["request"] and answer.get("agent_suspended") is True else {}),
            **({"server_only": True, **({"server_traffic_left": left} if type(left) is bool else {}),
                **({"server_way_closed": True} if paused and answer.get("server_way_closed") is True else {})} if server_only else {}),
            **({"rights_changes_ready": True} if answer["admin"] and chosen and _WHICH_AGENT in question["request"]
               and answer.get("rights_changes_ready") is True else {}),
            **({"without_asking_removed": sorted(set(removed))} if known_removals else {}),
            **({"allowed_tools": sorted(set(allowed))} if known_table else {"allowed_tools": AS_BEFORE} if as_before else {}),
            **({"an_hour_default": True} if answer["admin"] and chosen and _about_a_server(question["request"]) and answer.get("an_hour_default") is True else {}),
            "machine_key": machine, **({"machine_label": label} if named_machine else {}),
            "without_asking": ticks, "an_hour": an_hour(answer.get("an_hour")), "way": way if way in ("personal", "shared", "off") else "", "chosen": chosen, "service_name": name if named else "", "admin": answer["admin"], "term": term if answer["admin"] else "",
            "project_title": title if isinstance(title, str) else "", "paused_until": paused or ""}


__all__ = [
    "ACCOUNTS_ALLOWED_OPERATION", "ACCOUNT_LENDER_OPERATION", "AccountLenderAnswerInvalid", "read_account_lender_answer",
    "sign_account_lender_question", "sign_accounts_allowed", "told", "verify_account_lender_question",
]
