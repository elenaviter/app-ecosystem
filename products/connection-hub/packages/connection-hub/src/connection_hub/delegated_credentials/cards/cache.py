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

import copy
import dataclasses
import hashlib
import logging
import threading
from collections import OrderedDict
from collections.abc import Mapping
from dataclasses import dataclass
from typing import Any

from connection_hub.redis_epoch import execute_epoch_transaction

from connection_hub.delegated_credentials.cache_io import (
    decode_cache_value,
    encode_cache_value,
)
from connection_hub.delegated_credentials.cards.model import (
    CardAuthority,
    CardRecordError,
    remember_content_hash,
)
from connection_hub.delegated_credentials.cards.store import (
    validated_access_id,
    validated_subject_hash,
)

_LOGGER = logging.getLogger("connection_hub.delegated_cards.cache")

# Decoded projections, keyed by the access id and the digest of the exact bytes
# read from Redis. Every request that presents a Card reads its projection and,
# before this memo, parsed it into a new CardAuthority each time (a share of
# chat-proc's samples under agent load). A transition, a revocation or a
# re-projection writes different bytes, so it is never answered from here: the
# memo saves only the parse, and every authorization check still runs on the
# entry for each request. A remembered entry is shared by every request that
# reads the same value, so it is deeply frozen (_deep_freeze): no caller can
# change what a later request sees. The size is bounded.
_DECODE_MEMO_MAX = 2048
_DECODE_MEMO: "OrderedDict[tuple[str, str, str, str], CardCacheEntry]" = OrderedDict()
_DECODE_MEMO_LOCK = threading.Lock()


def _raw_digest(raw: Any) -> str | None:
    if isinstance(raw, (bytes, bytearray, memoryview)):
        data = bytes(raw)
    elif isinstance(raw, str):
        data = raw.encode("utf-8")
    else:
        return None
    return hashlib.sha256(data).hexdigest()


def _refuse_mutation(self: Any, *args: Any, **kwargs: Any) -> None:
    raise TypeError("a remembered Card projection is read-only")


class _FrozenDict(dict):
    """A dict that refuses mutation; copies of it are ordinary dicts."""

    __setitem__ = __delitem__ = clear = pop = popitem = setdefault = update = _refuse_mutation
    __ior__ = _refuse_mutation

    def __copy__(self) -> dict:
        return dict(self)

    def __deepcopy__(self, memo: dict) -> dict:
        return {copy.deepcopy(k, memo): copy.deepcopy(v, memo) for k, v in self.items()}

    def __reduce__(self) -> tuple:
        return (dict, (dict(self),))


class _FrozenList(list):
    """A list that refuses mutation; copies of it are ordinary lists."""

    __setitem__ = __delitem__ = append = extend = insert = pop = remove = _refuse_mutation
    clear = sort = reverse = __iadd__ = __imul__ = _refuse_mutation

    def __copy__(self) -> list:
        return list(self)

    def __deepcopy__(self, memo: dict) -> list:
        return [copy.deepcopy(v, memo) for v in self]

    def __reduce__(self) -> tuple:
        return (list, (list(self),))


def _deep_freeze(value: Any) -> Any:
    """A read-only equivalent of ``value``; containers and dataclasses are copied, never changed."""
    if isinstance(value, (_FrozenDict, _FrozenList)):
        return value
    if dataclasses.is_dataclass(value) and not isinstance(value, type):
        frozen = copy.copy(value)
        for item in dataclasses.fields(value):
            current = getattr(value, item.name)
            replaced = _deep_freeze(current)
            if replaced is not current:
                object.__setattr__(frozen, item.name, replaced)
        return frozen
    if isinstance(value, dict):
        return _FrozenDict((key, _deep_freeze(item)) for key, item in value.items())
    if isinstance(value, list):
        return _FrozenList(_deep_freeze(item) for item in value)
    if isinstance(value, (set, frozenset)):
        return frozenset(_deep_freeze(item) for item in value)
    if isinstance(value, tuple) and not hasattr(value, "_fields"):
        items = tuple(_deep_freeze(item) for item in value)
        return value if all(a is b for a, b in zip(items, value)) else items
    return value


def _memo_get(key: tuple[str, str, str, str]) -> "CardCacheEntry | None":
    with _DECODE_MEMO_LOCK:
        entry = _DECODE_MEMO.get(key)
        if entry is not None:
            _DECODE_MEMO.move_to_end(key)
        return entry


def _memo_put(key: tuple[str, str, str, str], entry: "CardCacheEntry") -> None:
    with _DECODE_MEMO_LOCK:
        _DECODE_MEMO[key] = entry
        _DECODE_MEMO.move_to_end(key)
        while len(_DECODE_MEMO) > _DECODE_MEMO_MAX:
            _DECODE_MEMO.popitem(last=False)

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
_READ_CHAIN_LUA = """
local reply = {redis.call('GET', KEYS[1])}
local key, id, seen = KEYS[2], ARGV[1], {}
for _ = 1, tonumber(ARGV[3]) do
  local raw = redis.call('GET', key)
  reply[#reply + 1] = id
  reply[#reply + 1] = raw
  seen[id] = true
  if not raw then break end
  local ok, value = pcall(cjson.decode, raw)
  local card = ok and type(value) == 'table' and value['kind'] == 'card' and value['authority']
  local link = type(card) == 'table' and card['control_card']
  id = type(link) == 'table' and link['control_id']
  if type(id) ~= 'string' or id == '' or seen[id] then break end
  key = ARGV[2] .. id
end
return reply
"""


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
    kind: str
    authority: CardAuthority | None = None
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

    async def read_in_current_run(
        self, access_id: str
    ) -> tuple[bool, CardCacheEntry | None]:
        """The cached state, read in one transaction with the proof that the
        current Redis run has been swept (``cards/reconcile.py``).

        Returns ``(False, None)`` when the run is not proven swept: the
        connection run ID is missing or differs from the recorded epoch.
        The epoch and projection are read in one transaction on that connection.
        """
        pipe = self._redis.pipeline(transaction=True)
        pipe.get(self.projection_epoch_key())
        pipe.get(self.card_key(access_id))
        run_id, (epoch, raw) = await execute_epoch_transaction(pipe)
        recorded = epoch.decode("utf-8") if isinstance(epoch, (bytes, bytearray)) else str(epoch or "")
        if not run_id or recorded != run_id:
            return False, None
        return True, self._decode_entry(access_id, raw)

    async def read_chain_in_current_run(
        self, access_id: str, *, max_cards: int
    ) -> tuple[bool, dict[str, CardCacheEntry | None]]:
        """``read_in_current_run`` for a Card and the Controls above it, by id.

        One script in Redis follows the stored links, so every Card is read once
        and all of them are the state of one moment. Raises ``CardCacheUnusable``
        when one of them cannot be parsed. Whether the chain is complete and
        valid is the composer's decision (``controls/hierarchy.py``).
        """
        card_key = self.card_key(access_id)
        pipe = self._redis.pipeline(transaction=True)
        pipe.eval(_READ_CHAIN_LUA, 2, self.projection_epoch_key(), card_key,
                  access_id, card_key[:-len(access_id)], max_cards)
        run_id, ((epoch, *cards),) = await execute_epoch_transaction(pipe)
        if not run_id or _text(epoch) != run_id:
            return False, {}
        return True, {
            _text(card_id): self._decode_entry(_text(card_id), raw)
            for card_id, raw in zip(cards[::2], cards[1::2], strict=True)
        }

    def _decode_entry(self, access_id: str, raw: Any) -> CardCacheEntry | None:
        if raw is None:
            return None
        digest = _raw_digest(raw)
        key = (self._tenant, self._project, str(access_id), digest) if digest else None
        if key is not None:
            remembered = _memo_get(key)
            if remembered is not None:
                return remembered
        entry = self._parse_entry(access_id, raw)
        if key is not None and entry is not None:
            entry = _deep_freeze(entry)
            if entry.authority is not None:
                # A remembered card can't change, so neither can its hash; the
                # Control Card chain hashes every parent twice per request.
                remember_content_hash(entry.authority)
            _memo_put(key, entry)
        return entry

    def _parse_entry(self, access_id: str, raw: Any) -> CardCacheEntry | None:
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
            authority = CardAuthority.from_mapping(payload.get("authority"))
        except CardRecordError as exc:
            _LOGGER.warning(
                "[connection-hub.delegated-cards] unusable cached card %s: %s",
                access_id, exc.reason,
            )
            raise CardCacheUnusable("cached_card_invalid") from exc
        return CardCacheEntry(
            kind=kind, authority=authority, card_revision=authority.card_revision
        )

    async def claim_transition(
        self,
        access_id: str,
        *,
        mutation_id: str,
        expected_revision: int,
        ttl_seconds: int,
    ) -> bool:
        """Install the updating marker so requests fail closed during a mutation."""
        marker = {
            "kind": CARD_CACHE_KIND_UPDATING,
            "mutation_id": str(mutation_id),
            "card_revision": int(expected_revision),
        }
        return await self._eval_bool(
            _INSTALL_MARKER_LUA,
            access_id,
            encode_cache_value(marker),
            str(int(expected_revision)),
            str(max(1, int(ttl_seconds))),
        )

    async def commit_projection(
        self,
        authority: CardAuthority,
        *,
        mutation_id: str,
        ttl_seconds: int | None,
    ) -> bool:
        """Install the committed live projection over this mutation's marker, or
        over the revision it supersedes if a read-through refilled the key."""
        if ttl_seconds is not None and ttl_seconds <= 0:
            return await self.finalize_removal(
                authority.access_id, mutation_id=mutation_id
            )
        payload = {
            "kind": CARD_CACHE_KIND_CARD,
            "card_revision": authority.card_revision,
            "authority": authority.to_dict(),
        }
        return await self._eval_bool(
            _FINALIZE_LUA,
            authority.access_id,
            encode_cache_value(payload),
            str(mutation_id),
            "" if ttl_seconds is None else str(max(1, int(ttl_seconds))),
            str(int(authority.card_revision)),
        )

    async def commit_tombstone(
        self,
        access_id: str,
        *,
        card_revision: int,
        mutation_id: str,
        ttl_seconds: int,
    ) -> bool:
        """Install the short revoked tombstone over this mutation's marker, or
        over the revision it supersedes if a read-through refilled the key."""
        payload = {
            "kind": CARD_CACHE_KIND_REVOKED,
            "card_revision": int(card_revision),
        }
        return await self._eval_bool(
            _FINALIZE_LUA,
            access_id,
            encode_cache_value(payload),
            str(mutation_id),
            str(max(1, int(ttl_seconds))),
            str(int(card_revision)),
        )

    async def finalize_removal(self, access_id: str, *, mutation_id: str) -> bool:
        """Drop this mutation's marker without leaving a live projection.

        Passes no revision: the caller's durable commit failed, so a projection
        refilled meanwhile carries the revision that still stands.
        """
        return await self._eval_bool(
            _FINALIZE_LUA, access_id, "", str(mutation_id), "1", "0"
        )

    async def restore_projection(
        self, authority: CardAuthority, *, ttl_seconds: int | None
    ) -> bool:
        """Repopulate after a miss. Never displaces a marker, tombstone, or
        newer revision, so a delayed restoration cannot revive old authority."""
        if ttl_seconds is not None and ttl_seconds <= 0:
            return False
        payload = {
            "kind": CARD_CACHE_KIND_CARD,
            "card_revision": authority.card_revision,
            "authority": authority.to_dict(),
        }
        return await self._eval_bool(
            _RESTORE_LUA,
            authority.access_id,
            encode_cache_value(payload),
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
        payload = (
            ""
            if authority is None
            else encode_cache_value(
                {
                    "kind": CARD_CACHE_KIND_CARD,
                    "card_revision": authority.card_revision,
                    "authority": authority.to_dict(),
                }
            )
        )
        return await self._eval_bool(
            _RECONCILE_LUA,
            access_id,
            payload,
            str(int(durable_revision)),
            "" if ttl_seconds is None else str(max(1, int(ttl_seconds))),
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

    async def _eval_bool(self, script: str, access_id: str, *args: str) -> bool:
        result = await self._redis.eval(script, 1, self.card_key(access_id), *args)
        return bool(int(result or 0))

    async def _lifecycle_eval(self, script: str, access_ids: tuple[str, str], *args: str) -> bool:
        if len(access_ids) != 2 or access_ids[0] == access_ids[1]:
            raise ValueError("lifecycle_participants_invalid")
        keys = [self.card_key(item) for item in access_ids] + [self.projection_epoch_key(), self.reconcile_lock_key()]
        return bool(int(await self._redis.eval(script, 4, *keys, *args) or 0))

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
        return await self._lifecycle_eval(_CLAIM_LIFECYCLE_LUA,
            tuple(card.access_id for card in authorities), *args)

    async def lifecycle_fenced(self, access_ids: tuple[str, str], *, mutation_id: str) -> bool:
        return await self._lifecycle_eval(_LIFECYCLE_FENCED_LUA, access_ids, mutation_id)

    async def finish_lifecycle(self, authorities: tuple[CardAuthority, CardAuthority], *, mutation_id: str) -> bool:
        args = []
        for authority in authorities:
            args.extend([encode_cache_value({"kind": CARD_CACHE_KIND_REVOKED,
                "card_revision": authority.card_revision + 1}), str(authority.card_revision + 1)])
        return await self._lifecycle_eval(_FINISH_LIFECYCLE_LUA,
            tuple(card.access_id for card in authorities), *args, mutation_id)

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
