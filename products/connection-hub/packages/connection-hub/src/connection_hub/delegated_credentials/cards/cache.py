# SPDX-License-Identifier: MIT
# Copyright (c) 2026 Elena Viter

"""Redis live projection of committed card authority.

One key per card holds exactly one of three states:

    card       the latest committed non-secret authority projection
    updating   a short fail-closed marker owned by one in-flight mutation
    revoked    a short negative cache after a committed revocation

Credential-backed projections expire with their authorization lifetime.
Credentialless Control Card projections remain until a later revision or
revocation replaces them, so guards that do not own Connection Hub storage can
still enforce them. Markers carry their own short residency and never act as
authority.

Every install is a compare-and-transition: a delayed read-through may not
displace a newer revision, an updating marker, or a revoked tombstone, and a
mutation finalizer may replace only the marker carrying its own mutation id or
an ordinary projection whose revision it strictly supersedes.
"""

from __future__ import annotations

import hashlib
import logging
from collections.abc import Iterable, Mapping
from dataclasses import dataclass
from typing import Any

from connection_hub.redis_epoch import execute_epoch_transaction

from connection_hub.delegated_credentials.cache_io import (
    decode_cache_value,
    encode_cache_value,
    pack_cache_value,
    unpack_cache_value,
)
from connection_hub.delegated_credentials.change_signal import (
    announce_authority_changed, authority_changes_stream, change_entry_args, with_change_entries,
)
from connection_hub.delegated_credentials.cards.model import (
    CHECKED_CARD_WITHOUT_ACCESS,
    CardAuthority,
    CardFacts,
    CardRecordError,
    CheckedCard,
    NamedServiceSelection,
)
from connection_hub.delegated_credentials.cards.identity import CARD_KIND_CONTROL
from connection_hub.delegated_credentials.cards.store import (
    validated_access_id,
    validated_subject_hash,
)
from connection_hub.delegated_credentials.named_service_policy import configured_named_service_operations

_LOGGER = logging.getLogger("connection_hub.delegated_cards.cache")

CARD_CACHE_KIND_CARD = "card"
CARD_CACHE_KIND_UPDATING = "updating"
CARD_CACHE_KIND_REVOKED = "revoked"

# Claim the card transition. Refused when another mutation owns the key, when a
# revoked tombstone is present, or when the live revision is not the one the
# caller read.
_INSTALL_MARKER_LUA = """
local existing = redis.call('GET', KEYS[1])
if existing then
  local ok, decoded = pcall(cjson.decode, existing)
  if ok and type(decoded) == 'table' then
    local kind = decoded['kind']
    -- A revoked tombstone is displaced only by a writer whose expected
    -- revision IS the revoked one: a re-consent commits the next revision of
    -- the same id, while a stale writer still carries an older number.
    if kind ~= 'card' and kind ~= 'revoked' then
      return 0
    end
    if tonumber(decoded['card_revision']) ~= tonumber(ARGV[2]) then
      return 0
    end
  end
end
redis.call('SET', KEYS[1], ARGV[1], 'EX', ARGV[3])
return 1
"""

# Finalize a mutation. Replaces this mutation's own marker, an absent key, or —
# when ARGV[4] carries a revision — an ordinary projection strictly older than
# it: a read-through refills the key with the superseded revision when the
# marker expires before finalization. Refuses another mutation's marker, a
# revoked tombstone, and an equal or newer revision, so a stale finalizer
# carrying an older number does not install.
_FINALIZE_LUA = """
local existing = redis.call('GET', KEYS[1])
if existing then
  local ok, decoded = pcall(cjson.decode, existing)
  if not ok or type(decoded) ~= 'table' then
    return 0
  end
  local owned = decoded['kind'] == 'updating'
            and decoded['mutation_id'] == ARGV[2]
  if not owned then
    local incoming = tonumber(ARGV[4]) or 0
    local live = tonumber(decoded['card_revision']) or 0
    if incoming <= 0 or decoded['kind'] ~= 'card' or live >= incoming then
      return 0
    end
  end
end
if ARGV[1] == '' then
  redis.call('DEL', KEYS[1])
elseif ARGV[3] == '' then
  redis.call('SET', KEYS[1], ARGV[1])
else
  redis.call('SET', KEYS[1], ARGV[1], 'EX', ARGV[3])
end
return 1
"""

# Read-through repair. Installs only over an absent key or a strictly older
# ordinary projection.
_RESTORE_LUA = """
local existing = redis.call('GET', KEYS[1])
if existing then
  local ok, decoded = pcall(cjson.decode, existing)
  if ok and type(decoded) == 'table' then
    if decoded['kind'] ~= 'card' then
      return 0
    end
    if tonumber(decoded['card_revision']) >= tonumber(ARGV[2]) then
      return 0
    end
  end
end
if ARGV[3] == '' then
  redis.call('SET', KEYS[1], ARGV[1])
else
  redis.call('SET', KEYS[1], ARGV[1], 'EX', ARGV[3])
end
return 1
"""


# Bring a projection that fell behind durable state up to it. Redis can lose
# writes the durable store kept (a restart from an older snapshot), and a
# projection one revision behind then fails every fenced write and can serve
# authority a later durable revision revoked. Replaces an ordinary projection
# or a tombstone strictly older than the durable revision: with the durable
# projection when ARGV[1] carries one, otherwise by deleting it so readers
# fall through to the durable revision. An updating marker is never touched
# (its owner is mid-transition), nor an absent key, nor an equal or newer one.
_RECONCILE_LUA = """
local existing = redis.call('GET', KEYS[1])
if not existing then
  return 0
end
local ok, decoded = pcall(cjson.decode, existing)
if not ok or type(decoded) ~= 'table' then
  return 0
end
local kind = decoded['kind']
if kind ~= 'card' and kind ~= 'revoked' then
  return 0
end
if (tonumber(decoded['card_revision']) or 0) >= tonumber(ARGV[2]) then
  return 0
end
if ARGV[1] == '' then
  redis.call('DEL', KEYS[1])
elseif ARGV[3] == '' then
  redis.call('SET', KEYS[1], ARGV[1])
else
  redis.call('SET', KEYS[1], ARGV[1], 'EX', ARGV[3])
end
return 1
"""

# Two participant keys plus epoch and sweep-lock keys are one Redis operation.
# Redis Cluster deployments whose existing keys are in different slots refuse
# CROSSSLOT; there is no sequential fallback. Markers NEVER expire: recovery
# under both production fences owns their removal. Invalidating the epoch AND
# sweep token prevents a pre-existing sweep from blessing superseded cache.
_CLAIM_LIFECYCLE_LUA = """
for i = 1, 2 do
  local raw = redis.call('GET', KEYS[i])
  if raw then
    local ok, card = pcall(cjson.decode, raw)
    if not ok or type(card) ~= 'table' or card['kind'] ~= 'card'
       or tonumber(card['card_revision']) ~= tonumber(ARGV[i * 2]) then return 0 end
  end
end
redis.call('SET', KEYS[1], ARGV[1])
redis.call('SET', KEYS[2], ARGV[3])
redis.call('DEL', KEYS[3], KEYS[4])
return 1
"""

_FINISH_LIFECYCLE_LUA = """
for i = 1, 2 do
  local raw = redis.call('GET', KEYS[i])
  if raw then
    local ok, card = pcall(cjson.decode, raw)
    if not ok or type(card) ~= 'table' then return 0 end
    local owned = card['kind'] == 'updating' and card['mutation_id'] == ARGV[5]
    local done = card['kind'] == 'revoked' and tonumber(card['card_revision']) == tonumber(ARGV[i * 2])
    local stale = card['kind'] == 'card' and tonumber(card['card_revision']) == tonumber(ARGV[i * 2]) - 1
    if not owned and not done and not stale then return 0 end
  end
end
redis.call('SET', KEYS[1], ARGV[1])
redis.call('SET', KEYS[2], ARGV[3])
redis.call('DEL', KEYS[3], KEYS[4])
return 1
"""

_RELEASE_LIFECYCLE_LUA = """
for i = 1, 2 do
  local raw = redis.call('GET', KEYS[i])
  if raw then
    local ok, card = pcall(cjson.decode, raw)
    if ok and type(card) == 'table' and card['kind'] == 'updating'
       and card['mutation_id'] == ARGV[1] then redis.call('DEL', KEYS[i]) end
  end
end
redis.call('DEL', KEYS[3], KEYS[4])
return 1
"""

_LIFECYCLE_FENCED_LUA = """
for i = 1, 2 do
  local raw = redis.call('GET', KEYS[i])
  if not raw then return 0 end
  local ok, card = pcall(cjson.decode, raw)
  if not ok or type(card) ~= 'table' or card['kind'] ~= 'updating'
     or card['mutation_id'] ~= ARGV[1] then return 0 end
end
if redis.call('GET', KEYS[3]) then return 0 end
return 1
"""


# A Card and every Control above it, each once, as they are at one moment.
# KEYS[1] the sweep marker, KEYS[2] the Card; ARGV[1] the Card's id, ARGV[2] the
# prefix of every Card key, ARGV[3] the most Cards to return. The reply is the
# marker, then an id and a value for each Card, from the Card upwards. The walk
# follows the stored link only: it decides nothing. It ends where a value is no
# plain Card, names no further Control, or names one it has returned already;
# the caller finds the chain incomplete and refuses.
# Of a record in two parts, `rest` stays here: in its place stands that it is there.
_READ_CHAIN_LUA = """
local reply = {redis.call('GET', KEYS[1])}
local key, id, seen = KEYS[2], ARGV[1], {}
for _ = 1, tonumber(ARGV[3]) do
  local raw = redis.call('GET', key)
  local ok, value = pcall(cjson.decode, raw or '')
  local card = ok and type(value) == 'table' and value['kind'] == 'card' and value
  if card and type(card['rest']) == 'string' and card['rest'] ~= '' then
    card['rest'] = true
    card['who'], card['ops'] = nil, nil
    raw = cjson.encode(card)
  end
  reply[#reply + 1] = id
  reply[#reply + 1] = raw
  seen[id] = true
  if not raw then break end
  id = card and card['control_id']
  if card and type(card['authority']) == 'table' then  -- a record written before the packed form
    local link = card['authority']['control_card']
    id = type(link) == 'table' and link['control_id']
  end
  if type(id) ~= 'string' or id == '' or seen[id] then break end
  key = ARGV[2] .. id
end
return reply
"""


# The same walk for a check that names its operations (ARGV[4] and on). Of a record that is prepared for it, `who`
# stands for `check`, and `ops` holds for each resource only those of the named operations that the Card has.
# Any other record is sent with its `check`; its reader prepares it for the next time.
_READ_ASKED_LUA = _READ_CHAIN_LUA.replace("""    card['who'], card['ops'] = nil, nil
""", """    if type(card['who']) == 'string' and type(card['ops']) == 'table' then
      card['check'] = nil
      for resource, all in pairs(card['ops']) do
        if type(all) == 'string' then  -- anything else goes out as it is, and its reader refuses it
          local found = {}
          for i = 4, #ARGV do
            if string.find(all, '\\n' .. ARGV[i] .. '\\n', 1, true) then found[#found + 1] = ARGV[i] end
          end
          card['ops'][resource] = table.concat(found, '\\n')
        end
      end
    end
""")


# The form of today in place of the very record it was made from (ARGV[2], its SHA-1).
# If anything was written since, that stays.
_REPACK_LUA = """
local existing = redis.call('GET', KEYS[1])
if not existing or redis.sha1hex(existing) ~= ARGV[2] then return 0 end
redis.call('SET', KEYS[1], ARGV[1], 'KEEPTTL')
return 1
"""


def _encode_card(authority: CardAuthority, *, for_asked: bool = False) -> str:
    """The record of a live Card: one value in two packed parts, and beside them only what the scripts above read.

    ``check`` is the Card without what its owner accepted. Every check reads it, for the Card and its Controls, so
    its size is the traffic of a check. ``rest`` is what the owner accepted, four fifths of a Card; only a reader
    of the whole Card gets it. A reader takes every fact from the parts and refuses a record whose outer fields
    say something else, or that lacks a part.

    ``for_asked`` adds what a check needs that names its operations (``_asked_parts``). Every write of a Card adds it,
    in the same Redis step as the rest, so the first check after a change already gets the short form; a check that
    meets a record without it (one written before) asks for it once. Nothing else reads it.
    """
    facts = authority.to_dict()
    rest = {"resource_acceptance": facts.pop("resource_acceptance")}
    facts["accepted_access"] = authority.accepted_access
    return encode_cache_value({
        **(_asked_parts(facts) if for_asked else {}),
        "kind": CARD_CACHE_KIND_CARD,
        "card_revision": authority.card_revision,
        "control_id": _control_id(authority),
        "check": pack_cache_value(facts),
        "rest": pack_cache_value(rest),
    })


# What a Card says about itself and no decision reads. A check that names its operations does not get it.
_NOT_DECIDED_ON = ("label", "provenance", "client_metadata", "last_four", "last_issued_at", "created_at")


def _asked_parts(facts: Mapping[str, Any]) -> dict[str, Any]:
    """``who``: what every decision reads, packed. ``ops``: each resource's operations as text a script can search.

    ``who`` has no named services. So it is made only for a Card whose named services can't decide anything here:
    an open-ended selection, or one its own tree doesn't have, makes a check refuse the Card, and then the check
    has to read it. Such a Card, and one with an operation the text can't hold, gets no ``ops``: always read whole.
    """
    operations = facts["resource_operations"]
    if (any(not name or "\n" in name for names in operations.values() for name in names)
            or not _named_services_decide_nothing(facts)):
        return {"ops": None}
    left_out = (*_NOT_DECIDED_ON, "operations", "resource_operations", "named_services", "named_service_operations")
    return {
        "who": pack_cache_value({**{name: value for name, value in facts.items() if name not in left_out},
                                 "asked_resources": sorted(operations)}),
        "ops": {resource: "\n" + "\n".join(names) + "\n" for resource, names in operations.items()},
    }


def _named_services_decide_nothing(facts: Mapping[str, Any]) -> bool:
    selection = NamedServiceSelection.from_stored(
        facts.get("named_service_operations"), present="named_service_operations" in facts)
    if selection.is_none:
        return True
    if not selection.is_exact:
        return False
    configured = configured_named_service_operations(facts.get("named_services"))
    return all("*" not in names and set(names) <= configured.get(namespace, set())
               for namespaces in selection.operations.values() for namespace, names in namespaces.items())


def _asked_card(payload: Mapping[str, Any]) -> CheckedCard:
    """The Card for a check that named its operations: of its operations only those, and no named services."""
    who, found = unpack_cache_value(payload.get("who")), payload.get("ops")
    if (who is None or not isinstance(found, Mapping) or sorted(found) != who.pop("asked_resources", None)
            or not all(isinstance(names, str) for names in found.values())):
        raise CardRecordError("card_record_part_missing")
    return CheckedCard.from_mapping({
        **who, "operations": [], "named_services": {}, "named_service_operations": {},
        "resource_operations": {resource: names.split("\n") if names else [] for resource, names in found.items()}})


def _in_two_parts(payload: Mapping[str, Any]) -> bool:
    return "check" in payload or "rest" in payload


def _change_entries(access_id: str, *, ended: bool, card_kind: str | None) -> list[tuple[str, str, bool]]:
    """The stream entries for a change of the Card ``access_id``.

    A Control Card is named as the Control, never as a Card: what changes is what every Card bound to it may do, and
    no connection holds the Control Card itself. Its entry never ends a connection by itself; each bound Card is asked
    again and refused by the durable read when the Control withdrew it. Of a Card of unknown kind (a tombstone or a
    removal whose caller did not say), both, so a Control is never missed.
    """
    if card_kind == CARD_KIND_CONTROL:
        return [("", access_id, False)]
    if card_kind is None:
        return [(access_id, "", ended), ("", access_id, False)]
    return [(access_id, "", ended)]


def _control_id(authority: CardFacts) -> str:
    return authority.control_card.control_id if authority.control_card is not None else ""


def _require_same_outside(payload: Mapping[str, Any], card: CardFacts) -> None:
    if (payload.get("card_revision"), payload.get("control_id")) != (card.card_revision, _control_id(card)):
        raise CardRecordError("packed_card_mismatch")


def _whole_card(payload: Mapping[str, Any]) -> CardAuthority:
    facts, rest = unpack_cache_value(payload.get("check")), unpack_cache_value(payload.get("rest"))
    # Both parts, and each with its own content: an acceptance that is not there must never read as an empty one.
    if facts is None or "resource_acceptance" in facts or rest is None or set(rest) != {"resource_acceptance"}:
        raise CardRecordError("card_record_part_missing")
    return CardAuthority.from_mapping({**facts, **rest})


# The member the set of held people always has (``cards/holds.py``). Without it the set says nothing about anybody.
HOLDS_KNOWN = "known"


class GrantorHeld(RuntimeError):
    """The person whose Card this is may not use the deployment now. The Card itself is unchanged."""

    reason = "grantor_held"

    def __init__(self) -> None:
        super().__init__(self.reason)


class CardCacheUnusable(RuntimeError):
    """A cached card value exists but cannot be trusted.

    Distinct from absence: absence is a definitive answer about authority,
    while unusable data means the answer could not be determined. Callers with
    a durable source repair it; callers without one report unavailability
    rather than denying as if the card were gone.
    """

    def __init__(self, reason: str) -> None:
        super().__init__(reason)
        self.reason = reason


def _text(value: Any) -> str:
    return value.decode("utf-8") if isinstance(value, (bytes, bytearray)) else str(value or "")


@dataclass(frozen=True)
class CardCacheEntry:
    """What a key holds. A plain read of a Card gives ``authority``, a read for a check gives ``checked``."""

    kind: str
    authority: CardAuthority | None = None
    checked: CheckedCard | None = None
    card_revision: int = 0
    mutation_id: str = ""

    @property
    def is_card(self) -> bool:
        return self.kind == CARD_CACHE_KIND_CARD

    @property
    def is_updating(self) -> bool:
        return self.kind == CARD_CACHE_KIND_UPDATING

    @property
    def is_revoked(self) -> bool:
        return self.kind == CARD_CACHE_KIND_REVOKED


class DelegatedCardRuntimeCache:
    """Async Redis projection of committed delegated-card authority."""

    def __init__(self, redis: Any, *, tenant: str, project: str) -> None:
        self._redis = redis
        self._tenant = str(tenant or "").strip()
        self._project = str(project or "").strip()

    def card_key(self, access_id: str) -> str:
        return (
            f"{self._tenant}:{self._project}:kdcube:delegated-access:"
            f"card:{validated_access_id(access_id)}"
        )

    async def read(self, access_id: str) -> CardCacheEntry | None:
        """The cached state, or ``None`` when the key is absent.

        Raises ``CardCacheUnusable`` when a value is present but cannot be
        parsed, so a damaged projection is never mistaken for a revoked card.
        """
        return self._decode_entry(access_id, await self._redis.get(self.card_key(access_id)))

    def holds_key(self) -> str:
        """The people held now, by the hash of their id (``cards/holds.py``)."""
        return f"{self._tenant}:{self._project}:kdcube:delegated-access:holds"

    def holds_version_key(self) -> str:
        return f"{self._tenant}:{self._project}:kdcube:delegated-access:holds-version"

    async def grantor_is_held(self, subject_hash: str) -> bool | None:
        """Whether this person is held; ``None`` when Redis can't tell. For a caller that learned the person late."""
        known, held = await self._redis.smismember(self.holds_key(), [HOLDS_KNOWN, subject_hash])
        return bool(held) if known else None

    @staticmethod
    def _holds_answer(answer: Any) -> bool:
        """Of the two members asked for: False when the set says nothing. Raises when the person is held."""
        known, held = answer
        if known and held:
            raise GrantorHeld
        return bool(known)

    async def read_in_current_run(
        self, access_id: str, *, call_of: str = ""
    ) -> tuple[bool, CardCacheEntry | None]:
        """The cached state, read in one transaction with the proof that the
        current Redis run has been swept (``cards/reconcile.py``).

        Returns ``(False, None)`` when the run is not proven swept: the
        connection run ID is missing or differs from the recorded epoch.
        The epoch and projection are read in one transaction on that connection.

        ``call_of`` is the hash of the person whose Card is asked for a call. Then the same transaction asks whether
        they are held (``GrantorHeld``). Without it, as for a Control or an owner's own list, nobody asks.
        """
        pipe = self._redis.pipeline(transaction=True)
        pipe.get(self.projection_epoch_key())
        pipe.get(self.card_key(access_id))
        if call_of:
            pipe.smismember(self.holds_key(), [HOLDS_KNOWN, call_of])
        run_id, (epoch, raw, *holds) = await execute_epoch_transaction(pipe)
        recorded = epoch.decode("utf-8") if isinstance(epoch, (bytes, bytearray)) else str(epoch or "")
        if not run_id or recorded != run_id or not all(map(self._holds_answer, holds)):
            return False, None
        return True, self._decode_entry(access_id, raw)

    async def read_chain_in_current_run(
        self, access_id: str, *, max_cards: int, asked: Iterable[str] | None = None, call_of: str = ""
    ) -> tuple[bool, dict[str, CardCacheEntry | None]]:
        """``read_in_current_run`` for a check: a Card and the Controls above it, by id, each as a ``CheckedCard``.

        One script in Redis follows the stored links, so every Card is read once
        and all of them are the state of one moment. Raises ``CardCacheUnusable``
        when one of them cannot be parsed. Whether the chain is complete and
        valid is the composer's decision (``controls/hierarchy.py``).

        With ``asked`` a Card holds of its operations only those, and no named services. A record that is not
        prepared for that yet comes whole. Only ``live_grant.py`` asks this way: its answer refuses every question
        about an operation that was not asked, so a shorter list can never read as "not allowed".
        """
        names = sorted(set(asked or ()))
        card_key = self.card_key(access_id)
        pipe = self._redis.pipeline(transaction=True)
        pipe.eval(_READ_CHAIN_LUA if asked is None else _READ_ASKED_LUA, 2, self.projection_epoch_key(), card_key,
                  access_id, card_key[:-len(access_id)], max_cards, *names)
        if call_of:  # as in ``read_in_current_run``
            pipe.smismember(self.holds_key(), [HOLDS_KNOWN, call_of])
        run_id, ((epoch, *cards), *holds) = await execute_epoch_transaction(pipe)
        if not run_id or _text(epoch) != run_id or not all(map(self._holds_answer, holds)):
            return False, {}
        entries: dict[str, CardCacheEntry | None] = {}
        for card_id, raw in zip(map(_text, cards[::2]), cards[1::2], strict=True):
            entries[card_id] = await self._decode_for_check(card_id, raw, for_asked=asked is not None)
        return True, entries

    async def _decode_for_check(self, access_id: str, raw: Any, *, for_asked: bool) -> CardCacheEntry | None:
        payload = None if raw is None else decode_cache_value(raw)
        if payload is None or payload.get("kind") != CARD_CACHE_KIND_CARD:
            return self._decode_entry(access_id, raw)
        if not _in_two_parts(payload):  # an older record: whole, as the script found it
            whole = self._decode_entry(access_id, raw).authority
            await self._repack(whole, raw, for_asked=for_asked)
            checked = whole.checked()
        else:
            try:
                if payload.get("rest") is not True:
                    raise CardRecordError("card_record_part_missing")
                asked = "check" not in payload and "who" in payload
                checked = (_asked_card(payload) if asked
                           else CheckedCard.from_mapping(unpack_cache_value(payload.get("check"))))
                _require_same_outside(payload, checked)
            except CardRecordError as exc:
                if exc.reason == CHECKED_CARD_WITHOUT_ACCESS:  # once for each record from before: this check reads
                    await self._prepare_for_asked(access_id)   # the whole Card, the next one finds it here
                    raise CardCacheUnusable("cached_card_without_accepted_access") from exc
                raise self._unusable(access_id, exc) from exc
            if for_asked and "ops" not in payload:
                await self._prepare_for_asked(access_id)
        return CardCacheEntry(kind=CARD_CACHE_KIND_CARD, checked=checked, card_revision=checked.card_revision)

    @staticmethod
    def _unusable(access_id: str, exc: CardRecordError) -> CardCacheUnusable:
        _LOGGER.warning("[connection-hub.delegated-cards] unusable cached card %s: %s", access_id, exc.reason)
        return CardCacheUnusable("cached_card_invalid")

    async def _prepare_for_asked(self, access_id: str) -> None:
        """Once for each record: the next check that names its operations gets the short form."""
        try:
            raw = await self._redis.get(self.card_key(access_id))
            entry = self._decode_entry(access_id, raw)
        except Exception as exc:  # noqa: BLE001 - this check has its Card already
            _LOGGER.warning("[connection-hub.delegated-cards] record not prepared error_type=%s", type(exc).__name__)
            return
        if entry is not None and entry.authority is not None:
            await self._repack(entry.authority, raw, for_asked=True)

    async def _repack(self, authority: CardAuthority, raw: Any, *, for_asked: bool = False) -> None:
        """Once for each record of an older form. It changes no fact, so a failure is left alone."""
        read = raw.encode("utf-8") if isinstance(raw, str) else bytes(raw)
        try:
            await self._eval_bool(
                _REPACK_LUA, authority.access_id, _encode_card(authority, for_asked=for_asked),
                hashlib.sha1(read, usedforsecurity=False).hexdigest())
        except Exception as exc:  # noqa: BLE001
            _LOGGER.warning("[connection-hub.delegated-cards] record not packed error_type=%s", type(exc).__name__)

    def _decode_entry(self, access_id: str, raw: Any) -> CardCacheEntry | None:
        if raw is None:
            return None
        payload = decode_cache_value(raw)
        if payload is None:
            raise CardCacheUnusable("cached_card_not_decodable")
        kind = str(payload.get("kind") or "").strip()
        if kind == CARD_CACHE_KIND_UPDATING:
            return CardCacheEntry(
                kind=kind,
                card_revision=int(payload.get("card_revision") or 0),
                mutation_id=str(payload.get("mutation_id") or ""),
            )
        if kind == CARD_CACHE_KIND_REVOKED:
            return CardCacheEntry(
                kind=kind, card_revision=int(payload.get("card_revision") or 0)
            )
        if kind != CARD_CACHE_KIND_CARD:
            raise CardCacheUnusable("cached_card_kind_unknown")
        try:
            if not _in_two_parts(payload) and "packed" not in payload:  # from before the packed form
                authority = CardAuthority.from_mapping(payload.get("authority"))
            else:
                authority = (_whole_card(payload) if _in_two_parts(payload)
                             else CardAuthority.from_mapping(unpack_cache_value(payload["packed"])))
                _require_same_outside(payload, authority)
        except CardRecordError as exc:
            raise self._unusable(access_id, exc) from exc
        return CardCacheEntry(kind=kind, authority=authority, card_revision=authority.card_revision)

    async def claim_transition(
        self,
        access_id: str,
        *,
        mutation_id: str,
        expected_revision: int,
        ttl_seconds: int,
        card_kind: str | None = None,
        renewed: bool = False,
    ) -> bool:
        """Install the updating marker so requests fail closed during a mutation.

        Its stream entry is written in the same step: a connection drops its pass as the change begins, and its commands
        are checked on the Card until the change's last step gives it a new one. A change that stops before that step
        (its marker runs out and a read fills the cache, so the last step and the repair write nothing) is still in the
        stream. ``card_kind`` as for ``commit_tombstone``, ``renewed`` as for ``commit_projection``.
        """
        marker = {
            "kind": CARD_CACHE_KIND_UPDATING,
            "mutation_id": str(mutation_id),
            "card_revision": int(expected_revision),
        }
        result = await self._redis.eval(
            with_change_entries(_INSTALL_MARKER_LUA), 2, self.card_key(access_id), self.changes_stream_key(),
            encode_cache_value(marker),
            str(int(expected_revision)),
            str(max(1, int(ttl_seconds))),
            *change_entry_args(_change_entries(access_id, ended=False, card_kind=card_kind), renewed=renewed))
        return bool(int(result or 0))

    async def commit_projection(
        self,
        authority: CardAuthority,
        *,
        mutation_id: str,
        ttl_seconds: int | None,
        renewed: bool = False,
    ) -> bool:
        """Install the committed live projection over this mutation's marker, or
        over the revision it supersedes if a read-through refilled the key.

        ``renewed``: the Card got a new key and a later end and nothing else, so its entry says so and nobody is told.
        """
        if ttl_seconds is not None and ttl_seconds <= 0:
            return await self.finalize_removal(
                authority.access_id, mutation_id=mutation_id
            )
        return await self._changed(
            _FINALIZE_LUA,
            authority.access_id,
            _encode_card(authority, for_asked=True),
            str(mutation_id),
            "" if ttl_seconds is None else str(max(1, int(ttl_seconds))),
            str(int(authority.card_revision)),
            card_kind=authority.card_kind,
            renewed=renewed,
        )

    async def commit_tombstone(
        self,
        access_id: str,
        *,
        card_revision: int,
        mutation_id: str,
        ttl_seconds: int,
        card_kind: str | None = None,
    ) -> bool:
        """Install the short revoked tombstone over this mutation's marker, or
        over the revision it supersedes if a read-through refilled the key.

        ``card_kind``: the Card's kind when the caller knows it; unknown, the stream names it as a Card and a Control.
        """
        payload = {
            "kind": CARD_CACHE_KIND_REVOKED,
            "card_revision": int(card_revision),
        }
        return await self._changed(
            _FINALIZE_LUA,
            access_id,
            encode_cache_value(payload),
            str(mutation_id),
            str(max(1, int(ttl_seconds))),
            str(int(card_revision)),
            ended=True,
            card_kind=card_kind,
        )

    async def finalize_removal(self, access_id: str, *, mutation_id: str, card_kind: str | None = None) -> bool:
        """Drop this mutation's marker without leaving a live projection.

        Passes no revision: the caller's durable commit failed, so a projection
        refilled meanwhile carries the revision that still stands.
        """
        return await self._changed(
            _FINALIZE_LUA, access_id, "", str(mutation_id), "1", "0", card_kind=card_kind
        )

    async def restore_projection(
        self, authority: CardAuthority, *, ttl_seconds: int | None
    ) -> bool:
        """Repopulate after a miss. Never displaces a marker, tombstone, or
        newer revision, so a delayed restoration cannot revive old authority."""
        if ttl_seconds is not None and ttl_seconds <= 0:
            return False
        return await self._eval_bool(
            _RESTORE_LUA,
            authority.access_id,
            _encode_card(authority, for_asked=True),
            str(int(authority.card_revision)),
            "" if ttl_seconds is None else str(max(1, int(ttl_seconds))),
        )

    async def reconcile_projection(
        self,
        access_id: str,
        *,
        durable_revision: int,
        authority: CardAuthority | None,
        ttl_seconds: int | None,
    ) -> bool:
        """Repair a projection older than the durable revision.

        ``authority`` is the durable revision when it is usable, installed in
        place of the older projection. ``None`` deletes the older projection
        instead, so a revoked or expired durable revision denies through the
        durable read. True when the projection was behind and was repaired.
        """
        if authority is not None and ttl_seconds is not None and ttl_seconds <= 0:
            authority = None
        return await self._changed(
            _RECONCILE_LUA,
            access_id,
            "" if authority is None else _encode_card(authority, for_asked=True),
            str(int(durable_revision)),
            "" if ttl_seconds is None else str(max(1, int(ttl_seconds))),
            ended=authority is None,
            card_kind=None if authority is None else authority.card_kind,
        )

    @property
    def redis(self) -> Any:
        return self._redis

    def card_key_pattern(self) -> str:
        """SCAN pattern for every card projection of this tenant and project."""
        return f"{self._tenant}:{self._project}:kdcube:delegated-access:card:*"

    def projection_epoch_key(self) -> str:
        """The Redis run whose projection sweep completed (``cards/reconcile.py``)."""
        return f"{self._tenant}:{self._project}:kdcube:delegated-access:cards-epoch"

    def reconcile_lock_key(self) -> str:
        return f"{self._tenant}:{self._project}:kdcube:delegated-access:cards-reconcile-lock"

    def access_id_from_key(self, key: Any) -> str:
        text = key.decode("utf-8") if isinstance(key, (bytes, bytearray)) else str(key)
        return text.rsplit(":card:", 1)[-1]

    # -- per-grantor discovery index ------------------------------------------
    #
    # A sorted set scored by each credential-backed card's expires_at. A
    # credentialless Card uses +inf. There is no whole-key TTL, so one card's
    # lifetime cannot shorten another card's discoverability. The index is
    # never authority: every listed member is still resolved through the card
    # cache/store.

    def grantor_index_key(self, subject_hash: str) -> str:
        return (
            f"{self._tenant}:{self._project}:kdcube:delegated-access:"
            f"cards-by-grantor:{validated_subject_hash(subject_hash)}"
        )

    async def index_add(
        self, *, subject_hash: str, access_id: str, expires_at: int | None
    ) -> None:
        await self._redis.zadd(
            self.grantor_index_key(subject_hash),
            {
                validated_access_id(access_id): (
                    float("inf") if expires_at is None else float(int(expires_at))
                )
            },
        )

    async def index_remove(self, *, subject_hash: str, access_id: str) -> None:
        await self._redis.zrem(
            self.grantor_index_key(subject_hash), validated_access_id(access_id)
        )

    async def index_members(self, *, subject_hash: str, now: int) -> list[str]:
        """Unexpired member ids, pruning those whose own expiry has passed."""
        key = self.grantor_index_key(subject_hash)
        await self._redis.zremrangebyscore(key, "-inf", int(now))
        raw = await self._redis.zrangebyscore(key, f"({int(now)}", "+inf")
        members: list[str] = []
        for item in raw or []:
            value = item.decode("utf-8") if isinstance(item, (bytes, bytearray)) else str(item)
            members.append(value)
        return members

    async def _changed(
        self, script: str, access_id: str, *args: str, ended: bool = False, card_kind: str | None = None,
        renewed: bool = False,
    ) -> bool:
        """Run a transition that changes what this Card allows, with its stream entry in the same step, and publish it
        once it is readable.

        ``ended``: the transition leaves no usable Card (revoked, or deleted so that the durable read denies).
        ``card_kind``: see ``_change_entries``. ``renewed``: see ``commit_projection``; not published.
        """
        entries = _change_entries(access_id, ended=ended, card_kind=card_kind)
        result = await self._redis.eval(
            with_change_entries(script), 2, self.card_key(access_id), self.changes_stream_key(), *args,
            *change_entry_args(entries, renewed=renewed))
        installed = bool(int(result or 0))
        if installed and not renewed:
            for card, _control, _ended in entries:
                # A Control's change is announced as concerning any Card, as the Control cache announces it.
                await self._announce(card)
        return installed

    def changes_stream_key(self) -> str:
        return authority_changes_stream(self._tenant, self._project)

    async def _announce(self, access_id: str) -> None:
        await announce_authority_changed(
            self._redis, tenant=self._tenant, project=self._project, access_id=access_id
        )

    async def _eval_bool(self, script: str, access_id: str, *args: str) -> bool:
        result = await self._redis.eval(script, 1, self.card_key(access_id), *args)
        return bool(int(result or 0))

    async def _lifecycle_eval(
        self, script: str, access_ids: tuple[str, str], *args: str, ended: bool | None = None,
        card_kinds: tuple[str | None, str | None] = (None, None),
    ) -> bool:
        """``ended`` not None: the transition changes both Cards, and writes their stream entries in the same step."""
        if len(access_ids) != 2 or access_ids[0] == access_ids[1]:
            raise ValueError("lifecycle_participants_invalid")
        keys = [self.card_key(item) for item in access_ids] + [self.projection_epoch_key(), self.reconcile_lock_key()]
        if ended is None:
            return bool(int(await self._redis.eval(script, 4, *keys, *args) or 0))
        return bool(int(await self._redis.eval(
            with_change_entries(script), 5, *keys, self.changes_stream_key(), *args,
            *change_entry_args([entry for item, kind in zip(access_ids, card_kinds)
                                for entry in _change_entries(item, ended=ended, card_kind=kind)])) or 0))

    async def _lifecycle_redis_mode(self) -> int:
        """Read-only backend capability; never infer standalone from a URL."""
        try:
            raw = await self._redis.info("cluster")
            if not isinstance(raw, Mapping):
                raise ValueError()
            flag = raw.get("cluster_enabled")
            if type(flag) is int and flag in (0, 1):
                return flag
            if type(flag) is str and flag in ("0", "1"):
                return int(flag)
            # RedisCluster INFO may be returned per node. A distributed client
            # is supported only as a REFUSAL profile, never as standalone.
            if raw and all(isinstance(v, Mapping) and type(v.get("cluster_enabled")) is int
                           and v["cluster_enabled"] == 1 for v in raw.values()):
                return 1
            raise ValueError()
        except Exception as exc:
            raise CardCacheUnusable("lifecycle_redis_mode_unverified") from exc

    async def require_lifecycle_backend(self) -> None:
        if await self._lifecycle_redis_mode() != 0:
            raise CardCacheUnusable("lifecycle_redis_cluster_unsupported")

    async def claim_lifecycle(self, authorities: tuple[CardAuthority, CardAuthority], *, mutation_id: str) -> bool:
        args = []
        for authority in authorities:
            args.extend([encode_cache_value({"kind": CARD_CACHE_KIND_UPDATING,
                "mutation_id": mutation_id, "card_revision": authority.card_revision}), str(authority.card_revision)])
        # Its entries are written with the markers, as for ``claim_transition``.
        return await self._lifecycle_eval(_CLAIM_LIFECYCLE_LUA,
            tuple(card.access_id for card in authorities), *args, ended=False,
            card_kinds=tuple(card.card_kind for card in authorities))

    async def lifecycle_fenced(self, access_ids: tuple[str, str], *, mutation_id: str) -> bool:
        return await self._lifecycle_eval(_LIFECYCLE_FENCED_LUA, access_ids, mutation_id)

    async def finish_lifecycle(self, authorities: tuple[CardAuthority, CardAuthority], *, mutation_id: str) -> bool:
        args = []
        for authority in authorities:
            args.extend([encode_cache_value({"kind": CARD_CACHE_KIND_REVOKED,
                "card_revision": authority.card_revision + 1}), str(authority.card_revision + 1)])
        finished = await self._lifecycle_eval(_FINISH_LIFECYCLE_LUA,
            tuple(card.access_id for card in authorities), *args, mutation_id, ended=True,
            card_kinds=tuple(card.card_kind for card in authorities))
        if finished:
            for authority in authorities:
                for card, _control, _ended in _change_entries(
                        authority.access_id, ended=True, card_kind=authority.card_kind):
                    await self._announce(card)
        return finished

    async def release_lifecycle(self, access_ids: tuple[str, str], *, mutation_id: str) -> None:
        try:
            await self._lifecycle_eval(_RELEASE_LIFECYCLE_LUA, access_ids, mutation_id)
        except Exception as exc:
            # Recover OLD refused cluster attempts only with positive evidence
            # that this transaction owns NO marker. Never suppress a generic
            # EVAL failure or leave an owned marker while declaring completion.
            text = str(exc).upper()
            if not any(part in text for part in ("CROSSSLOT", "ALL KEYS MUST MAP TO THE SAME KEY SLOT",
                                                "KEYS IN REQUEST DON'T HASH TO THE SAME SLOT")):
                raise
            if await self._lifecycle_redis_mode() != 1:
                raise
            for access_id in access_ids:
                entry = await self.read(access_id)  # malformed/unavailable also refuses
                if entry is not None and entry.is_updating and entry.mutation_id == mutation_id:
                    raise CardCacheUnusable("lifecycle_cluster_owned_marker_unresolved") from exc
            # No keys are deleted. Other mutations' markers remain untouched.


__all__ = [
    "CARD_CACHE_KIND_CARD",
    "CARD_CACHE_KIND_REVOKED",
    "CARD_CACHE_KIND_UPDATING",
    "CardCacheEntry",
    "CardCacheUnusable",
    "DelegatedCardRuntimeCache",
]
