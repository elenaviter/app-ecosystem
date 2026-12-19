# SPDX-License-Identifier: MIT
# Copyright (c) 2026 Elena Viter

"""Which of many Cards have news since the caller last asked.

For a host that stands between one report and many resting callers: it learns which of them must ask for
themselves. **Nothing here allows anything.** Every call of a caller is still checked on its own Card
(``live_grant.py``), and neither an answer nor a mark may stand in for that check.

A mark says which revisions of a Card and of the Controls above it were seen. It is kept by whoever asks,
never here.
"""

from __future__ import annotations

import logging
import re
from collections.abc import Mapping
from dataclasses import dataclass, field
from itertools import chain, islice
from typing import Any

from connection_hub.delegated_credentials.cards.cache import DelegatedCardRuntimeCache
from connection_hub.delegated_credentials.cards.store import CardStorageError, validated_access_id
from connection_hub.delegated_credentials.controls.hierarchy import MAX_CONTROL_DEPTH
from connection_hub.redis_epoch import execute_epoch_transaction

_LOGGER = logging.getLogger("connection_hub.delegated_cards.states")

CARD_CHANGED = "changed"  # the Card, or a Control above it, is not at the revisions of the mark
CARD_ENDED = "ended"      # the Card, or a Control above it, was withdrawn
CARD_UNKNOWN = "unknown"  # Redis cannot say: only a check of the caller's own can

# Redis serves nobody else while a script runs, so one script takes no more Cards than this.
MAX_CARDS_PER_SCRIPT = 100

# A mark is this many hexadecimal digits, always. Whoever takes marks from elsewhere can refuse anything longer.
MARK_LENGTH = 40
_MARK = re.compile(rf"[0-9a-f]{{{MARK_LENGTH}}}")

# KEYS[1] the epoch; ARGV the key prefix, the longest chain, then an id and its mark for each Card.
# Returns the epoch, then id, state and new mark for each Card with news. A Control that stands over many Cards
# is read once. A missing record is an expired Card, one withdrawn some time ago, or a valid one whose record
# was lost: the script cannot tell, so it never says "ended" for it, and never leaves it out.
_STATES_LUA = """
local reply, seen = {redis.call('GET', KEYS[1])}, {}
local function look(id)
  local card = seen[id]
  if card == nil then
    local ok, value = pcall(cjson.decode, redis.pcall('GET', ARGV[1] .. id) or '')
    card = {}
    if ok and type(value) == 'table' then
      card.ended = value['kind'] == 'revoked'
      card.whole = value['kind'] == 'card' and type(value['check']) == 'string' and type(value['rest']) == 'string'
        and type(value['control_id']) == 'string' and type(value['card_revision']) == 'number'
      card.revision, card.control = value['card_revision'], value['control_id']
    end
    seen[id] = card
  end
  return card
end
for i = 3, #ARGV, 2 do
  local id, state, chain = ARGV[i], 'unknown', {}
  for _ = 1, tonumber(ARGV[2]) do
    local card = look(id)
    if card.ended then state = 'ended' end
    if not card.whole then break end
    chain[#chain + 1] = id .. ':' .. string.format('%d', card.revision)
    id = card.control
    if id == '' then state = 'changed' break end
  end
  local mark = state == 'changed' and redis.sha1hex(table.concat(chain, ' ')) or ''
  if mark == '' or mark ~= ARGV[i + 1] then
    reply[#reply + 1] = ARGV[i]
    reply[#reply + 1] = state
    reply[#reply + 1] = mark
  end
end
return reply
"""


@dataclass(frozen=True)
class CardNews:
    """``mark`` is what to ask with the next time; empty unless ``state`` is ``changed``."""

    state: str
    mark: str = ""


@dataclass(frozen=True)
class CardStates:
    """``news`` by access id; a Card without news is not in it.

    ``ready`` is false when Redis cannot be trusted or asked at this moment. Then nothing is known about any
    Card: not that it is unchanged, and not that it ended. Ask again later.
    """

    ready: bool
    news: Mapping[str, CardNews] = field(default_factory=dict)


async def card_states(redis: Any, *, tenant: str, project: str, marks: Mapping[str, str]) -> CardStates:
    """The news of the Cards in ``marks``, an access id each with the mark of the last answer, or ``""``.

    A mark of another Card, or one that is none, counts as no mark.
    Every Card and Control is read at this moment. The caller decides whose Cards may be asked about: pass only
    Cards that belong to whoever gets the answer. An id that is not exactly an access id raises.

    Many Cards can be unknown at once, after a Redis that lost its records. Let those callers ask one after
    the other, not together.
    """
    cache = DelegatedCardRuntimeCache(redis, tenant=tenant, project=project)
    if any(validated_access_id(access_id) != access_id for access_id in marks):
        # Its news would stand under another id, and its own would look like no news.
        raise CardStorageError("access_id_invalid")
    asked = iter([(access_id, mark if isinstance(mark, str) and _MARK.fullmatch(mark) else "")
                  for access_id, mark in marks.items()])
    news: dict[str, CardNews] = {}
    while batch := list(islice(asked, MAX_CARDS_PER_SCRIPT)):
        first = batch[0][0]
        try:
            pipe = redis.pipeline(transaction=True)
            pipe.eval(_STATES_LUA, 1, cache.projection_epoch_key(), cache.card_key(first)[:-len(first)],
                      MAX_CONTROL_DEPTH + 1, *chain.from_iterable(batch))
            run_id, ((epoch, *found),) = await execute_epoch_transaction(pipe)
        except Exception as exc:  # noqa: BLE001
            _LOGGER.warning("[connection-hub.card-states] not answered error_type=%s", type(exc).__name__)
            return CardStates(ready=False)
        if not run_id or _text(epoch) != run_id:
            return CardStates(ready=False)
        words = [_text(word) for word in found]
        news.update((access_id, CardNews(state, mark))
                    for access_id, state, mark in zip(words[::3], words[1::3], words[2::3], strict=True))
    return CardStates(ready=True, news=news)


def _text(value: Any) -> str:
    return value.decode("utf-8") if isinstance(value, (bytes, bytearray)) else str(value or "")


__all__ = ["CARD_CHANGED", "CARD_ENDED", "CARD_UNKNOWN", "MARK_LENGTH", "MAX_CARDS_PER_SCRIPT", "CardNews", "CardStates",
           "card_states"]
