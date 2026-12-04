"""W502: a signed, optimistic read of one project's person Cards and the active catalog.

An initiator such as Problem Board computes its business check (the last
usable administrator) over the exact Control and My Card revisions and the
active catalog, then names them as read reservations in its intent
(``card:``, ``card-absent:``, ``catalog-active:``). This operation gives it
those inputs, server to server (CodeApp 20:17):

- authenticated exactly like ``card_transaction_participant``: the caller is
  the admission proof's service id from the same caller descriptor, with a
  durable single-use nonce, and the request is frozen before any await;
- the caller may read only scopes its descriptor entitles it to
  (``census_scope_prefix``; none, no census), refused signed
  ``card_census_scope_forbidden`` otherwise;
- the caller names the scope and the persons; the Hub DERIVES each person's
  My Card and project Control ids from them, so only that project's person
  Cards are readable, then follows the QUALIFIED identity path: the My Card's
  edge identity from its raw provenance (``ProjectPersonCardIdentity``), edge
  validation against the current Control, and the complete upstream Control
  chain through ``compose_control_hierarchy`` (W579: upstream P op_P (C op_C
  My)). Every ancestor comes from stored bindings, never a caller-named id;
- the answer is signed (``card-census-answer.v1``) with the same construction
  as the shared participant answers, over every echoed request field.

The read takes no lock and authorizes nothing: Hub prepare re-verifies every
named revision and the catalog version, and a change in between is refused by
name (``card_dependency_moved``, ``catalog_version_moved``,
``catalog_publication_pending``) for the caller to reread and retry.

COMPLETENESS IS THE CALLER'S (EMain 20:19). The Hub answers only for the
persons the caller names; it cannot know who belongs to the project. An
answer is never a census by itself: the initiator must take the person list
from its own fenced membership census inside the same witnessed transaction,
and a person missing from that list must make its check fail, never pass.

Each present Card carries only the fields a capability evaluation reads
(``CAPABILITY_FIELDS``), not the whole record. An answer larger than the
consumer's bound is refused (``card_census_too_large``) rather than signed:
the caller pages its persons, and may read the catalog alone (``persons``
empty, ``include_catalog`` true).
"""

from __future__ import annotations

import asyncio

import base64
import hashlib
import hmac
import json
import logging
import re
from typing import Any, Callable, Mapping

from service_foundation.coordination.durable_wire import WireRefused, canonical_json_bytes, sha256_hex
from service_foundation.coordination.participant_answer import AnswerContract
from service_foundation.coordination.participant_answer import request_digest as shared_request_digest
from service_foundation.coordination.participant_answer import sign_participant_answer

from ..admission import AdmissionRequest, ServiceProof, verify_admission_request
from ..controls.project_person import (
    PROJECT_PERSON_CONTROL_PROPERTY, ProjectPersonControlError, ProjectPersonControlIdentity,
)
from ..controls.hierarchy import compose_control_hierarchy
from ..controls.effective import ControlCardMismatch
from ..card_property_classes import PERSONAL, authorization_properties
from ..project_identity_lifecycle import (
    PROJECT_IDENTITY_EDGE_PROVENANCE, ProjectIdentityLifecycleError, ProjectPersonCardIdentity,
)
from ..catalog.store import CatalogStorageError
from .participant_operation import MAX_SKEW_SECONDS, ParticipantCaller
from .store import CardStorageError, subject_hash_for

OPERATION = "card_census_read"
REQUEST_SCHEMA = "card-census-read.v1"
ANSWER_SCHEMA = "card-census-answer.v1"
# W1137 (operator, 4 Dec 2026: "the descriptions of the opertations belong to the version of catalog which was saved
# along with the card when it was saved last time"): v2 also returns the stored catalog versions the answered Cards
# name, so the caller names each Card's operations from its own version. v1 is unchanged.
REQUEST_SCHEMA_V2 = "card-census-read.v2"
ANSWER_SCHEMA_V2 = "card-census-answer.v2"
MAX_CATALOG_VERSIONS = 4
DIRECTION = "hub-to-authority"
REQUEST_FIELDS = ("schema", "request_echo", "scope", "persons", "include_catalog")
REQUEST_FIELDS_V2 = REQUEST_FIELDS + ("catalog_versions",)
PROOF_FIELDS = frozenset({"service_id", "timestamp", "nonce", "signature"})
MAX_PERSONS = 500
# Problem Board's consumer refuses an answer over 512 KiB (EMain 20:19); keep
# headroom for the proof and transport wrapper.
MAX_ANSWER_BYTES = 512 * 1024 - 4096
# Persons read at once, in request order (W502 census linearization). A constant, never scaled by the
# request: each person is still read and re-validated in full, exactly as serially.
PERSON_READ_CONCURRENCY = 16
CAPABILITY_FIELDS = (
    "schema", "access_id", "client_id", "grantor_subject", "delegate_subject", "issuer_kind", "issuer_ref",
    "card_revision", "card_kind", "source", "state", "catalog_version",
    "expires_at", "composition_mode", "account_scope", "identity_scope", "operations", "resource_grants",
    "resource_operations", "resource_acceptance", "named_service_operations", "named_services", "control_card",
)
# Chain failures a reread may cure; every other ControlCardMismatch is persistent.
TRANSIENT_CHAIN_REASONS = frozenset({"control_card_lookup_unavailable", "control_card_dependency_changed"})

# Every CLASSIFIED authorization property travels (CodeApp 20:38, EMain #618):
# card_property_classes decides each key; personal settings and any key not
# yet classified are withheld (fail closed). The size refusal bounds the answer.
PERSONAL_PROPERTIES = tuple(sorted(PERSONAL))
_ECHO = re.compile(r"[0-9a-f]{32,128}\Z")
_BOUNDED = 256


def _v2(request: Mapping[str, Any]) -> bool:
    return request.get("schema") == REQUEST_SCHEMA_V2


def _contract(request: Mapping[str, Any]) -> AnswerContract:
    return AnswerContract.CENSUS_V2 if _v2(request) else AnswerContract.CENSUS


def census_request_digest(request: Mapping[str, Any]) -> str:
    """The shared helper's digest under the closed census contract (AE #619), v1 or v2 by the request's schema."""
    fields = REQUEST_FIELDS_V2 if _v2(request) else REQUEST_FIELDS
    return shared_request_digest({name: request[name] for name in fields}, contract=_contract(request))


def answer_frame_signature(unsigned: Mapping[str, Any], *, schema: str, secret: str | bytes, signer_id: str,
                           timestamp: str) -> str:
    """The shared participant-answer construction (AE #608): HMAC-SHA256 over the newline join.

    #608's helper fixes the participant's field sets, so this answer signs with
    the same construction here; a test pins it to the helper's bytes (EMain #616).
    """
    key = secret.encode("utf-8") if isinstance(secret, str) else bytes(secret)
    frame = "\n".join((schema, signer_id, timestamp, unsigned["request_echo"],
                       sha256_hex(canonical_json_bytes(dict(unsigned))))).encode("utf-8")
    return base64.urlsafe_b64encode(hmac.new(key, frame, hashlib.sha256).digest()).rstrip(b"=").decode("ascii")


def census_answer_signature(unsigned: Mapping[str, Any], *, secret: str | bytes, signer_id: str,
                            timestamp: str) -> str:
    """The shared helper's signature under the closed census contract (AE #619), v1 or v2 by the answer's schema."""
    v2 = unsigned.get("schema") == ANSWER_SCHEMA_V2
    return sign_participant_answer(unsigned, schema=ANSWER_SCHEMA_V2 if v2 else ANSWER_SCHEMA, secret=secret,
                                   signer_id=signer_id, timestamp=timestamp,
                                   contract=AnswerContract.CENSUS_V2 if v2 else AnswerContract.CENSUS)["signature"]


def _bounded(value: Any) -> bool:
    return type(value) is str and 0 < len(value) <= _BOUNDED and value.isprintable()


def _valid_request(data: Any) -> bool:
    if not isinstance(data, Mapping):
        return False
    v2 = _v2(data)
    if set(data) != set(REQUEST_FIELDS_V2 if v2 else REQUEST_FIELDS) | {"service_proof"}:
        return False
    if v2:
        versions = data["catalog_versions"]
        # Sorted, unique, bounded: one canonical request, as for persons.
        if not (type(versions) is list and 0 < len(versions) <= MAX_CATALOG_VERSIONS
                and all(_bounded(version) for version in versions) and versions == sorted(set(versions))):
            return False
    proof, persons = data["service_proof"], data["persons"]
    return (isinstance(proof, Mapping) and set(proof) == PROOF_FIELDS
            and all(type(proof[name]) is str for name in PROOF_FIELDS)
            and data["schema"] in (REQUEST_SCHEMA, REQUEST_SCHEMA_V2) and type(data["request_echo"]) is str
            and bool(_ECHO.fullmatch(data["request_echo"])) and _bounded(data["scope"])
            and type(data["include_catalog"]) is bool
            and type(persons) is list and len(persons) <= MAX_PERSONS
            and (bool(persons) or data["include_catalog"] is True)
            and all(_bounded(person) for person in persons)
            and persons == sorted(set(persons)))  # sorted and unique: one canonical request


def _unsigned_refusal(code: str, status: int) -> dict[str, Any]:
    _LOG.warning("card census read refused unsigned: code=%s status=%s", code, status)
    return {"ok": False, "status": status, "error": {"code": code}}


class CardCensusReadOperation:
    """``answer(data)`` for ``card_census_read``; bound by the composition root."""

    def __init__(self, *, callers: Mapping[str, ParticipantCaller], card_store: Any, catalog_store: Any,
                 nonces: Any, clock: Callable[[], float],
                 nonce_prefix: str = "connection-hub:card-census:nonce:",
                 project_families: Any = None) -> None:
        self._callers = dict(callers)
        # W918: this deployment's own External MCP family policy (None closes the gate).
        self._project_families = project_families
        self._cards = card_store
        self._catalog = catalog_store
        self._nonces = nonces
        self._clock = clock
        self._nonce_prefix = nonce_prefix

    async def answer(self, data: Any) -> dict[str, Any]:
        try:  # frozen before any await (CodeApp 19:35)
            data = json.loads(json.dumps(dict(data), allow_nan=False)) if isinstance(data, Mapping) else None
        except (TypeError, ValueError):
            data = None
        if not _valid_request(data):
            return _unsigned_refusal("card_census_request_invalid", 400)
        raw_proof = data["service_proof"]
        caller = self._callers.get(raw_proof["service_id"])
        if caller is None:
            return _unsigned_refusal("card_participant_caller_unknown", 403)
        digest = census_request_digest(data)
        proof = ServiceProof(**{name: raw_proof[name] for name in PROOF_FIELDS})
        verdict = verify_admission_request(
            secret=caller.request_secret, proof=proof, delegated_token=f"{data['schema']}:{data['request_echo']}",
            request=AdmissionRequest(resource=caller.hub_resource, operation=OPERATION,
                                     invocation_id=data["request_echo"], request_digest=digest,
                                     approval_context={"protocol": data["schema"]}),
            max_clock_skew_seconds=MAX_SKEW_SECONDS, now=int(self._clock()))
        if not verdict.allowed:
            return _unsigned_refusal("card_participant_unauthenticated", 401)
        try:
            fresh = await self._nonces.set(f"{self._nonce_prefix}{caller.service_id}:{proof.nonce}", "1",
                                           ex=2 * MAX_SKEW_SECONDS, nx=True)
        except Exception:  # noqa: BLE001
            return _unsigned_refusal("card_participant_unavailable", 503)
        if not fresh:
            return _unsigned_refusal("card_participant_unauthenticated", 401)
        try:
            prefix = caller.census_scope_prefix
            if not prefix or not data["scope"].startswith(prefix):
                # Only scopes the caller's descriptor entitles it to read (EMain #616).
                raise _Refused("card_census_scope_forbidden", 403)
            result = await self._census(caller, data, digest)
        except _Refused as exc:
            result = {"kind": "refused", "code": exc.code, "status": exc.status}
        except Exception as exc:  # noqa: BLE001 - authenticated, so signed; never internal text
            _LOG.warning("card census read failed: %s", type(exc).__name__)
            result = {"kind": "refused", "code": "card_participant_unavailable", "status": 503}
        return self._signed(caller, data, digest, result)

    async def _census(self, caller: ParticipantCaller, data: Mapping[str, Any], digest: str) -> dict[str, Any]:
        """Every person in request order, then the catalog; or the too-large refusal, decided early.

        Identities are checked for every person first (pure, no IO), so an invalid person refuses 400
        whatever the reads would do. Persons are then read PERSON_READ_CONCURRENCY at a time in
        request order (a failure fails the whole read, the first in request order winning, as
        serially). The answer's exact canonical size is kept as a running total: a list's encoding is
        its entries joined by commas inside brackets, and the catalog only adds bytes (any document is
        longer than ``null``), so once the persons alone exceed MAX_ANSWER_BYTES the answer can never
        fit, and the same 413 the final check would sign is answered without reading the rest.
        The reads take no lock and no fence: they read committed current pointers, a staged Card
        surfacing as ``in_transaction``, so their order is free and nothing is shared between them.
        """
        scope, persons = data["scope"], data["persons"]
        for person in persons:
            self._identity(scope, person)
        too_large = {"kind": "refused", "code": "card_census_too_large", "status": 413}
        empty = self._unsigned(caller, data, digest, {"kind": "census", "persons": [], "catalog": None})
        size = len(canonical_json_bytes(empty))  # with "[]" persons and a null catalog: the lower bound
        entries: list[dict[str, Any]] = []
        for start in range(0, len(persons), PERSON_READ_CONCURRENCY):
            window = persons[start:start + PERSON_READ_CONCURRENCY]
            results = await asyncio.gather(*(self._person(scope, person) for person in window),
                                           return_exceptions=True)
            for result in results:
                if isinstance(result, BaseException):
                    raise result  # the first failing person in request order
                size += len(canonical_json_bytes(result)) + (1 if entries else 0)
                entries.append(result)
            if size > MAX_ANSWER_BYTES:
                return too_large
        answer = {"kind": "census", "persons": entries,
                  "catalog": await self._active_catalog() if data["include_catalog"] else None}
        if _v2(data):
            catalogs = await self._named_catalogs(data["catalog_versions"], entries,
                                                  active=answer["catalog"])
            answer["catalogs"] = _within_budget(
                catalogs, lambda trial: len(canonical_json_bytes(
                    self._unsigned(caller, data, digest, {**answer, "catalogs": trial}))))
        return answer

    @staticmethod
    def _identity(scope: str, person: str) -> ProjectPersonCardIdentity:
        try:
            expected = ProjectPersonCardIdentity.build(project_ref=scope, person_subject=person)
            ProjectPersonControlIdentity.build(project_ref=scope, target_subject=person)
        except (ProjectIdentityLifecycleError, ProjectPersonControlError):
            raise _Refused("card_census_person_invalid", 400) from None
        return expected

    async def _person(self, scope: str, person: str) -> dict[str, Any]:
        expected = self._identity(scope, person)
        my_entry, my = await self._read(subject_hash_for(person), expected.my_card_id, my_card=True)
        control_entry, control = await self._read(subject_hash_for(expected.project_subject), expected.control_id)
        result = {"person": person, "my": my_entry, "control": control_entry,
                  "edge": {"state": "missing"}, "chain": {"state": "missing", "cards": []}}
        if my is None:
            return result
        try:
            identity = ProjectPersonCardIdentity.from_my_card(my)
        except (ProjectIdentityLifecycleError, ProjectPersonControlError, ValueError) as exc:
            result["edge"] = {"state": "invalid", "reason": getattr(exc, "reason", "project_identity_edge_invalid")}
            return result
        if identity.edge_ref != expected.edge_ref:
            result["edge"] = {"state": "invalid", "reason": "project_identity_edge_conflict"}
            return result
        reason = identity.edge(control_card=control, my_card=my).validation_reason()
        if not reason and control_entry["state"] == "absent":
            reason = "control_card_missing"  # never "valid" around an absent Control (EMain F1)
        if not reason and my.control_card is None:
            reason = "my_card_control_binding_missing"
        if reason:
            result["edge"] = {"state": "invalid", "reason": reason}
            return result
        result["edge"] = {"state": "valid"}
        if control is None:  # the Control is staged: reread after its decision, never a partial chain
            result["chain"] = {"state": "in_transaction", "cards": []}
            return result
        result["chain"] = await self._chain(my)
        return result

    async def _chain(self, my: Any) -> dict[str, Any]:
        """The complete upstream chain from stored bindings: the direct Control first, then each ancestor."""
        staged: list[str] = []

        async def load_control(access_id: str, *, grantor_subject: str):
            entry, authority = await self._read(subject_hash_for(grantor_subject), access_id)
            if entry["state"] == "in_transaction":
                staged.append(access_id)
            return authority

        try:
            hierarchy = await compose_control_hierarchy(my, load_control=load_control,
                                                        project_families=self._project_families)
        except ControlCardMismatch as exc:
            if staged:
                return {"state": "in_transaction", "cards": []}  # an ancestor is staged: reread after its decision
            if exc.reason in TRANSIENT_CHAIN_REASONS:
                return {"state": "unavailable", "reason": exc.reason, "cards": []}  # reread may succeed
            # A persistently broken chain (cycle, too deep, foreign, unresolvable, an
            # invalid edge): this person is not usable, and the rest of the project's
            # census stays readable (EMain O1).
            return {"state": "invalid", "reason": exc.reason, "cards": []}
        return {"state": "complete", "cards": [_present(authority) for authority in hierarchy.dependencies]}

    async def _read(self, subject_hash: str, access_id: str, *, my_card: bool = False):
        base = {"subject_hash": subject_hash, "access_id": access_id}
        try:
            loaded = await self._cards.read_current_authority(subject_hash=subject_hash, access_id=access_id)
        except CardStorageError as exc:
            if str(exc) in ("card_transaction_undecided", "card_effects_pending"):
                return {**base, "state": "in_transaction"}, None  # staged: reread after it is decided
            raise
        if loaded is None:
            return {**base, "state": "absent"}, None
        return _present(loaded[1], my_card=my_card), loaded[1]

    async def _named_catalogs(self, versions: list[str], entries: list[Mapping[str, Any]], *,
                              active: Mapping[str, Any] | None = None) -> dict[str, Any]:
        """W1137: each requested stored catalog version, only when a Card in this same answer was saved with it.

        The caller may read only what its own readable Cards name. Each version answers on its own (#1105 review,
        P2-1: a Card re-saved between the caller's read and this one must not refuse the whole census):

        - the stored document, when an answered My Card, Control Card or chain Card names it;
        - ``{"state": "unnamed"}`` when no answered Card names it (its document is never returned);
        - ``{"state": "same_as_active"}`` when it is the active catalog this answer already carries
          (``include_catalog``), so the same document is never sent twice;
        - ``null`` when the Hub no longer stores it.

        Names are display only: nothing is reserved or authorized by them.
        """
        named = _named_versions(entries)
        unnamed = [version for version in versions if version not in named]
        if unnamed:
            _LOG.info("card census catalog versions unnamed: count=%d", len(unnamed))
        if self._catalog is None and len(unnamed) < len(versions):
            raise _Refused("card_catalog_reservation_unavailable", 503)
        active_version = active.get("version") if isinstance(active, Mapping) else None
        catalogs: dict[str, Any] = {}
        for version in versions:
            if version not in named:
                catalogs[version] = {"state": CATALOG_UNNAMED}
                continue
            if active_version is not None and version == active_version:
                catalogs[version] = {"state": CATALOG_SAME_AS_ACTIVE}
                continue
            try:
                document = await self._catalog.read_version(version)
            except CatalogStorageError as exc:
                if str(exc) != "version_name_invalid":
                    raise
                # A Card may name a version outside the store's naming (an older or foreign name): not stored here.
                _LOG.info("card census catalog version not stored: reason=version_name_invalid")
                document = None
            catalogs[version] = (None if document is None else
                                 {"version": document.version, "content_hash": document.content_hash,
                                  "document": document.to_dict()})
        return catalogs

    async def _active_catalog(self) -> dict[str, Any] | None:
        if self._catalog is None:
            raise _Refused("card_catalog_reservation_unavailable", 503)
        active = await self._catalog.read_active()
        if active is None:
            return None
        return {"version": active.version, "content_hash": active.content_hash, "document": active.to_dict()}

    @staticmethod
    def _unsigned(caller: ParticipantCaller, data: Mapping[str, Any], digest: str,
                  value: Mapping[str, Any]) -> dict[str, Any]:
        unsigned = {"schema": ANSWER_SCHEMA_V2 if _v2(data) else ANSWER_SCHEMA, "direction": DIRECTION,
                    "audience": caller.audience, "request_echo": data["request_echo"], "request_digest": digest,
                    "scope": data["scope"], "persons": list(data["persons"]),
                    "include_catalog": data["include_catalog"], "result": dict(value)}
        if _v2(data):
            unsigned["catalog_versions"] = list(data["catalog_versions"])
        return unsigned

    def _signed(self, caller: ParticipantCaller, data: Mapping[str, Any], digest: str,
                result: Mapping[str, Any]) -> dict[str, Any]:
        def unsigned_for(value: Mapping[str, Any]) -> dict[str, Any]:
            return self._unsigned(caller, data, digest, value)

        unsigned = unsigned_for(result)
        try:
            encoded = canonical_json_bytes(unsigned)
        except WireRefused:
            # Name where (never what): live 2026-10-09 a catalog float failed every census, unnamed.
            _LOG.error("card census answer not signable: a value at %s cannot be carried", _non_wire_path(unsigned))
            raise
        if len(encoded) > MAX_ANSWER_BYTES:
            _LOG.warning("card census answer over the bound: %d bytes > %d (catalog %d bytes, %d person(s))",
                         len(encoded), MAX_ANSWER_BYTES, _catalog_bytes(result), len(data["persons"]))
            unsigned = unsigned_for({"kind": "refused", "code": "card_census_too_large", "status": 413})
        refused = unsigned["result"]
        if refused.get("kind") == "refused":
            # Every signed refusal names its fixed code here: the caller folds all of them into one
            # "unavailable" (live 2026-10-09 Fit to role: nothing on either side named the cause).
            _LOG.warning("card census read refused: code=%s status=%s persons=%d", refused.get("code"),
                         refused.get("status"), len(data["persons"]))
        else:
            _LOG.info("card census read answered: %d bytes, catalog %d bytes, %d person(s)", len(encoded),
                      _catalog_bytes(result), len(data["persons"]))
        proof = sign_participant_answer(unsigned, schema=unsigned["schema"], secret=caller.receipt_secret,
                                        signer_id=caller.receipt_signer_id, timestamp=str(int(self._clock())),
                                        contract=_contract(data))
        return {"ok": unsigned["result"].get("kind") != "refused",
                "census_answer": {**unsigned, "receipt_proof": proof}}


_LOG = logging.getLogger(__name__)

CATALOG_UNNAMED = "unnamed"
CATALOG_SAME_AS_ACTIVE = "same_as_active"
CATALOG_OMITTED_TOO_LARGE = "omitted_too_large"


def _within_budget(catalogs: dict[str, Any], measure: Callable[[dict[str, Any]], int]) -> dict[str, Any]:
    """#1105 review, P2-2: requested catalogs never push an answer that fits over MAX_ANSWER_BYTES.

    Documents are kept in request order while the whole unsigned answer stays within the bound; the rest answer
    ``{"state": "omitted_too_large"}``, and the caller asks for them on their own. ``measure`` is the exact canonical
    size of the unsigned answer carrying a trial ``catalogs`` (the final signed check is unchanged).
    """
    omitted = {"state": CATALOG_OMITTED_TOO_LARGE}
    trial = {version: (omitted if _is_document(value) else value) for version, value in catalogs.items()}
    for version, value in catalogs.items():
        if not _is_document(value):
            continue
        trial[version] = value
        if measure(trial) > MAX_ANSWER_BYTES:
            trial[version] = omitted
            _LOG.info("card census catalog omitted: reason=too_large")
    return trial


def _is_document(value: Any) -> bool:
    return isinstance(value, Mapping) and "document" in value


def _catalog_bytes(result: Mapping[str, Any]) -> int:
    if not isinstance(result, Mapping):
        return 0
    try:
        return sum(len(canonical_json_bytes(value)) for value in (result.get("catalog"), result.get("catalogs"))
                   if value is not None)
    except Exception:  # noqa: BLE001 - a size for the log only
        return -1


def _named_versions(entries: list[Mapping[str, Any]]) -> frozenset[str]:
    """Every catalog version a My Card, Control Card or chain Card in these census entries was saved with."""
    named: set[str] = set()
    for entry in entries:
        cards = [entry.get("my"), entry.get("control"), *((entry.get("chain") or {}).get("cards") or [])]
        for card in cards:
            if not isinstance(card, Mapping):
                continue
            # A present entry carries the Card's fields under "authority"; a chain Card may carry them directly.
            authority = card.get("authority") if isinstance(card.get("authority"), Mapping) else card
            version = authority.get("catalog_version")
            if type(version) is str and version:
                named.add(version)
    return frozenset(named)


def _non_wire_path(value: Any, path: str = "answer") -> str:
    """The JSON path of the first value the signed wire refuses, for the log; never the value."""
    if value is None or type(value) in (str, bool, int):
        return ""
    if type(value) in (list, tuple):
        return next((found for index, item in enumerate(value) if (found := _non_wire_path(item, f"{path}[{index}]"))), "")
    if type(value) is dict:
        for key, item in value.items():
            if type(key) is not str:
                return f"{path}.<non-string key>"
            if found := _non_wire_path(item, f"{path}.{key}"):
                return found
        return ""
    return path


def _present(authority: Any, *, my_card: bool = False) -> dict[str, Any]:
    """The fields a qualified identity and capability evaluation reads, so the caller can rebuild the Card
    with ``CardAuthority.from_mapping`` and run it (CodeApp 20:34/20:38); person-owned settings stay out."""
    raw = authority.to_dict()
    fields = {name: raw[name] for name in CAPABILITY_FIELDS if name in raw}
    properties = dict(authority.properties or {})
    fields["properties"] = authorization_properties(properties)
    edge = dict(authority.provenance or {}).get(PROJECT_IDENTITY_EDGE_PROVENANCE)
    fields["provenance"] = {PROJECT_IDENTITY_EDGE_PROVENANCE: edge} if edge is not None else {}
    return {"subject_hash": subject_hash_for(authority.grantor_subject), "access_id": authority.access_id,
            "state": "present", "revision": authority.card_revision, "authority": fields}


class _Refused(Exception):
    def __init__(self, code: str, status: int) -> None:
        super().__init__(code)
        self.code, self.status = code, status


__all__ = ["ANSWER_SCHEMA", "CATALOG_OMITTED_TOO_LARGE", "CATALOG_SAME_AS_ACTIVE", "CATALOG_UNNAMED", "answer_frame_signature", "CAPABILITY_FIELDS", "CardCensusReadOperation", "MAX_ANSWER_BYTES", "MAX_PERSONS",
           "OPERATION", "REQUEST_FIELDS",
           "REQUEST_SCHEMA", "census_answer_signature", "census_request_digest"]
