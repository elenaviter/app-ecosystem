# SPDX-License-Identifier: MIT
# Copyright (c) 2026 Elena Viter

"""A call to an added service that the person's own machine makes: this app decides it and gives a permit, and the answer never
comes here.

The permit holds the account's access as it is now, for this one call. It is locked to the lasting key of that machine, which
only the program in its background has: what the agent itself could ask for with its Card is nothing it can open. Which key that
is says the application, and only of a machine that is the calling agent's person's own.

Whose machine: the account's owner's, and a teammate's for an account shared with the project, while the setting
``shared_connectors_on_machines`` is on. What a machine had can't be called back: after the sharing ends it gets no further permit,
but a key it was given works at the service until its owner changes it there.

Given for an account that signed in, with a known access expiry. Clients with disconnect clearing support
can receive access with a longer remaining lifetime. Renewal and the app secret stay at the server.

An access that ends later goes to a client that names both ``disconnect_discard_v1`` and ``endless_access_v1``: a version 4 permit with
its true end, for one call and never kept.

The one exception is an access whose service names no end. It may still have an end that was not told; it is given to the machine
only when the client names both ``disconnect_discard_v1`` and ``endless_access_v1``. Such a permit (version 4) carries no end and no
reusable part: one permit, one call.

With a third word, ``every_connector_v1``, the machine also calls a service whose key the person typed in, one that needs no
sign-in (the permit says so plainly), and one whose address holds a key. Such an address is marked as a secret. None of them is
ever kept for a reusable permit.

After "each time" the permit carries the approved arguments: the machine calls with those. What goes without a question comes here
without its arguments (``words_here``), and the permit says by the program's own mark which call it is for.
"""

from __future__ import annotations

import base64
import hashlib
import json
import os
import re
import secrets
import time
from collections.abc import Mapping
from dataclasses import dataclass
from datetime import datetime, timezone
from typing import Any, Sequence

from connection_hub.remote_mcp import AUTH_BEARER, AUTH_HEADER, AUTH_NONE, AUTH_OAUTH, RemoteMCPOAuthCredential

from .project_account_use import ProjectAccountRefused

WORD = "connection-hub.call-permit.v1"
BEGIN_SECONDS = 60     # the machine begins the call within them
CALL_SECONDS = 60      # and has its answer within these
LEFT_SECONDS = 30      # an access that ends sooner isn't given out
LEGACY_LONGEST_SECONDS = 3900
LONGEST_SECONDS = 25 * 60 * 60
DISCONNECT_DISCARD_V1 = "disconnect_discard_v1"
ENDLESS_ACCESS_V1 = "endless_access_v1"
EVERY_CONNECTOR_V1 = "every_connector_v1"
KEY, NO_SIGN_IN = "key", "none"   # what an access without an end is, when it is no sign-in
KEEPS_ACCESS_V1 = "keeps_access_v1"
# why an account's access isn't given to a machine
ENDS_TOO_SOON = "access_ends_too_soon"
NEEDS_NEWER_CLIENT = "machine_needs_update"   # the calling program didn't say the word for this kind
OWNER_ONLY = "only_the_owners_machine"        # a teammate's gets none: the setting for shared connectors is off
CHANGED = "access_changed"                    # renewed by somebody else meanwhile
NO_WAY = "no_way_for_this_service"            # not a service a person added, or not over https streaming
NOT_KNOWN = "machine_not_known"               # the application names no machine of the caller's person that could call it now
# what the agent is told where only a machine may make the call
REFUSED = {
    ENDS_TOO_SOON: "project_server_access_ends_too_soon",
    NEEDS_NEWER_CLIENT: "project_server_machine_needs_update", OWNER_ONLY: "project_server_owners_machine_only",
    CHANGED: "project_server_unavailable", NO_WAY: "project_server_no_machine_way",
    NOT_KNOWN: "project_server_machine_not_known"}
MOST_ANSWER_BYTES = 2 * 1024 * 1024
WORDS_NEEDED = "project_server_words_needed"
ALREADY = "project_call_already_permitted"
INVALID = "project_call_permit_invalid"
DONE, SAID_NO, NOT_SENT, UNKNOWN = "done", "said_no", "not_sent", "unknown"
SAYS = (DONE, SAID_NO, NOT_SENT, UNKNOWN)
_CALL = re.compile(r"[A-Za-z0-9_-]{16,128}")


@dataclass(frozen=True)
class MakesCall:
    """What the agent's program says: it can make this call itself. ``call``: its own mark for it."""

    call: str = ""
    words_here: bool = False   # it kept the arguments back; they are needed only where somebody has to look at them
    disconnect_discard: bool = False
    keeps_access: bool = False
    endless: bool = False   # both words: ``disconnect_discard_v1`` and ``endless_access_v1``
    every: bool = False   # those two and ``every_connector_v1``

    def __bool__(self) -> bool:
        return bool(self.call)


def makes_call(said: Mapping[str, Any]) -> MakesCall:
    """From the request for a permit: ``call``, and ``arguments`` unless they were kept back."""
    call = said.get("call")
    capabilities = said.get("client_capabilities")
    disconnect_discard = (isinstance(capabilities, list) and all(isinstance(word, str) for word in capabilities)
                          and DISCONNECT_DISCARD_V1 in capabilities)
    good = isinstance(call, str) and _CALL.fullmatch(call) and isinstance(said.get("arguments", {}), Mapping)
    endless = disconnect_discard and isinstance(capabilities, list) and ENDLESS_ACCESS_V1 in capabilities
    return MakesCall(call, "arguments" not in said, disconnect_discard,
                     disconnect_discard and KEEPS_ACCESS_V1 in capabilities, endless,
                     endless and EVERY_CONNECTOR_V1 in capabilities) if good else MakesCall()


def machine_key(value: Any) -> str:
    """A public P-256 key as the application says it, or "" for anything that is no point on that curve."""
    if not isinstance(value, str) or not 0 < len(value) <= 128:
        return ""
    try:
        _point(value)
    except ValueError:
        return ""
    return value


def _point(key: str) -> Any:
    from cryptography.hazmat.primitives.asymmetric import ec
    return ec.EllipticCurvePublicKey.from_encoded_point(ec.SECP256R1(), base64.b64decode(key, validate=True))


def ends_soon(credential: Any, *, disconnect_discard: bool = False, endless: bool = False, now: float | None = None) -> int:
    """Return a known OAuth expiry within the remaining time permitted for this client. ``endless``: it said both words, so none is too far."""
    if credential.mode != AUTH_OAUTH:
        return 0
    ends = int(RemoteMCPOAuthCredential.from_json(credential.value).expires_at or 0)
    left = ends - (time.time() if now is None else now)
    maximum = LONGEST_SECONDS if disconnect_discard else LEGACY_LONGEST_SECONDS
    return ends if left >= LEFT_SECONDS and (endless or left <= maximum) else 0


def names_no_end(credential: Any) -> bool:
    """An OAuth access that names no end: the service may still have one that it wasn't told. A far one or one too soon is not "no end"."""
    return credential.mode == AUTH_OAUTH and int(RemoteMCPOAuthCredential.from_json(credential.value).expires_at or 0) == 0


def without_a_sign_in(credential: Any) -> str:
    """``KEY`` for a key the person typed in, ``NO_SIGN_IN`` for a service that needs none, "" for a sign-in."""
    return KEY if credential.mode in (AUTH_BEARER, AUTH_HEADER) else NO_SIGN_IN if credential.mode == AUTH_NONE else ""


def why_not_soon(credential: Any, *, now: float | None = None) -> str:
    """Why ``ends_soon`` gave nothing for a sign-in with an end."""
    left = int(RemoteMCPOAuthCredential.from_json(credential.value).expires_at or 0) - (time.time() if now is None else now)
    return ENDS_TOO_SOON if left < LEFT_SECONDS else NEEDS_NEWER_CLIENT   # a far end is one for a client that says both words


def lifetime_hours(credential: Any, *, most: float = LONGEST_SECONDS) -> int:
    """Full provider lifetime, independent of how long ago the access was issued; 0 when it isn't known or is over ``most``."""
    if credential.mode != AUTH_OAUTH:
        return 0
    token = RemoteMCPOAuthCredential.from_json(credential.value)
    lifetime = token.expires_at - token.issued_at
    return (lifetime + 3599) // 3600 if token.issued_at > 0 and 0 < lifetime <= most else 0


@dataclass(frozen=True)
class Access:
    """The account's access for one call. It is never written down, and printing it says nothing.

    ``endless``: the service names no end; it may still have an end it wasn't told. ``ends_at`` is then 0 and means nothing.
    ``kind``: what it is when it is no sign-in. ``secret_address``: the address holds a key, or could."""

    headers: Mapping[str, str]
    ends_at: int
    hours: int = 0
    endless: bool = False
    kind: str = ""
    secret_address: bool = False

    def __repr__(self) -> str:
        return "Access()"


@dataclass(frozen=True)
class Permit:
    """One given permit: ``row`` is what the record keeps of it, ``answer`` what the machine gets."""

    row: Mapping[str, str]
    answer: Mapping[str, Any]

    def __repr__(self) -> str:
        return "Permit()"


def ends_far_away(access: Access, *, now: float | None = None) -> bool:
    """It has a known end, later than an access may have that a machine keeps: it goes out for one call at a time."""
    return not access.endless and access.ends_at - (time.time() if now is None else now) > LONGEST_SECONDS


def permit(*, key: str, access: Access, call: str, connector: Any, tool: str, arguments: Mapping[str, Any] | None,
           waiting_id: str, invocation: str, keep_out: Sequence[str] = (), now: float | None = None,
           stays: Mapping[str, Any] | None = None) -> Permit:
    """``keep_out``: the parts of the address that are keys. An answer that holds one of them, or the access, is withheld there as here."""
    now = time.time() if now is None else now
    name, report = f"p_{secrets.token_urlsafe(24)}", secrets.token_urlsafe(32)
    far = ends_far_away(access, now=now)
    if stays is not None and (waiting_id or arguments is not None or access.endless or far or access.secret_address or not any(
        entry["name"] == tool for entry in stays["tools"]
    )):
        raise ValueError("project_reusable_access_invalid")
    if access.endless:   # no end to wait for: the machine begins the call within its own time, and nothing else ends the access
        until, version = until_at(now + BEGIN_SECONDS), 4
    else:
        until = until_at(min(now + BEGIN_SECONDS, access.ends_at))
        version = 3 if stays is not None else 4 if far else 2 if access.ends_at - now > LEGACY_LONGEST_SECONDS else 1
    inside = {"version": version, "id": name, "call": call, "endpoint": connector.endpoint, "transport": connector.transport,
              "account": connector.label, "tool": tool, "headers": dict(access.headers), "until": until,
              "within_seconds": CALL_SECONDS, "most_answer_bytes": MOST_ANSWER_BYTES,
              "report": report, "keep_out": list(keep_out), **({"arguments": dict(arguments)} if arguments is not None else {})}
    if access.endless:
        inside["access_has_no_end"] = True
        if access.kind:
            inside["access_kind"] = access.kind
    else:
        inside["access_ends_at"] = until_at(access.ends_at)
    if access.secret_address:
        inside["address_is_secret"] = True
    if stays is not None:
        inside["stays"] = dict(stays)
    return Permit({"use_id": name, "report": report_hash(report), "waiting_id": waiting_id, "invocation": invocation},
                  {"ok": True, "permit": {"id": name, "until": until, **locked(key, name, inside)}})


def locked(key: str, name: str, inside: Mapping[str, Any]) -> dict[str, str]:
    """Only the holder of the private half of ``key`` opens it. A fresh key each time, so one permit says nothing of another."""
    from cryptography.hazmat.primitives import hashes, serialization
    from cryptography.hazmat.primitives.asymmetric import ec
    from cryptography.hazmat.primitives.ciphers.aead import AESGCM
    from cryptography.hazmat.primitives.kdf.hkdf import HKDF

    ours = ec.generate_private_key(ec.SECP256R1())
    fresh = base64.b64encode(ours.public_key().public_bytes(
        serialization.Encoding.X962, serialization.PublicFormat.UncompressedPoint)).decode()
    about = "\n".join((WORD, name, fresh, key)).encode()
    secret = HKDF(algorithm=hashes.SHA256(), length=32, salt=None, info=about).derive(ours.exchange(ec.ECDH(), _point(key)))
    nonce = os.urandom(12)
    text = json.dumps(inside, ensure_ascii=False, separators=(",", ":"), allow_nan=False).encode()
    return {"fresh": fresh, "sealed": base64.b64encode(nonce + AESGCM(secret).encrypt(nonce, text, about)).decode()}


def report_hash(report: str) -> str:
    return hashlib.sha256(f"{WORD}:{report}".encode()).hexdigest()


@dataclass(frozen=True)
class Report:
    id: str
    report: str
    became: str
    status: int = 0


def report_of(value: Any) -> Report:
    """What the machine says became of a call it had a permit for."""
    if (not isinstance(value, Mapping) or not {"id", "report", "became"} <= set(value) <= {"id", "report", "became", "status"}
            or not all(isinstance(value[name], str) and 0 < len(value[name]) <= 128 for name in ("id", "report", "became"))
            or value["became"] not in SAYS or type(value.get("status", 0)) is not int or value.get("status", 0) not in (0, 401, 403)):
        raise ProjectAccountRefused(INVALID)
    return Report(value["id"], value["report"], value["became"], value.get("status", 0))


def until_at(at: float) -> str:
    return datetime.fromtimestamp(int(at), timezone.utc).isoformat()


__all__ = ["ALREADY", "Access", "ENDLESS_ACCESS_V1", "EVERY_CONNECTOR_V1", "INVALID", "KEY", "MakesCall", "NO_SIGN_IN", "Permit", "WORDS_NEEDED", "ends_soon", "locked",
           "machine_key", "makes_call", "names_no_end", "permit", "report_hash", "report_of", "until_at", "without_a_sign_in"]
