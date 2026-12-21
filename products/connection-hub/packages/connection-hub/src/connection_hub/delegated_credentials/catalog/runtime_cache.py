# SPDX-License-Identifier: MIT
# Copyright (c) 2026 Elena Viter

"""Redis serving projection for the delegated catalog.

Two independent lifetimes live here. ``catalog:active`` is the ceiling every
governed call intersects against; ``catalog:version:<version>`` holds immutable
historical documents used only to explain drift. Neither carries authority
beyond what the document itself says, and neither is extended by a read.
Catalog version identity includes the verified document digest, so one version
name can never be reused for different content. That invariant makes historical
version keys safe to read across Redis runs without a run fence.

Installation of ``catalog:active`` is a compare-and-set on the sortable version
so a delayed restoration cannot replace a newer published catalog.
"""

from __future__ import annotations

import logging
from typing import Any, Iterable

from connection_hub.redis_epoch import execute_epoch_transaction, redis_run_id

from connection_hub.delegated_credentials.cache_io import (
    decode_cache_value,
    encode_cache_value,
)
from connection_hub.delegated_credentials.catalog.check_view import (
    ACTIVE_TAIL_BYTES,
    INDEX_FIELD,
    PUBLICATION_FIELD,
    CheckCatalog,
    assert_active_version,
    assert_same_publication,
    check_view_fields,
    parse_index,
    parse_row,
    row_field,
)
from connection_hub.delegated_credentials.catalog.models import (
    CatalogDocument,
    CatalogDocumentError,
)
from connection_hub.delegated_credentials.catalog.store import (
    validated_version_name,
)

_LOGGER = logging.getLogger("connection_hub.delegated_catalog.cache")

# Install the active document unless the cache belongs to this Redis run and
# already contains at least as new a version. A restored snapshot carries the
# old run id, so the durable active version replaces it even when its sortable
# version is lower than the restored value.
# ARGV[3] == "1" lets a publication reinstall an equal version with a fresh
# residency TTL; a restoration passes "0" so it never slides a live entry.
# KEYS[2] is the form one check reads (check_view.py), ARGV[6..] its fields. Both
# are written in this one step, so no check sees one generation's index beside
# another's document. A live entry whose check form is missing gets it here,
# for the rest of the entry's own time.
_INSTALL_ACTIVE_LUA = """
local function install_check(seconds)
  redis.call('DEL', KEYS[2])
  for position = 6, #ARGV, 2 do
    redis.call('HSET', KEYS[2], ARGV[position], ARGV[position + 1])
  end
  redis.call('EXPIRE', KEYS[2], seconds)
end
local existing = redis.call('GET', KEYS[1])
if existing then
  local ok, decoded = pcall(cjson.decode, existing)
  if ok and type(decoded) == 'table' and decoded['redis_run_id'] == ARGV[5]
      and decoded['version'] then
    if decoded['version'] > ARGV[2] then
      return 0
    end
    if decoded['version'] == ARGV[2] and ARGV[3] ~= '1' then
      local seconds = redis.call('TTL', KEYS[1])
      if seconds > 0 and redis.call('HGET', KEYS[2], ARGV[6]) ~= ARGV[7] then
        install_check(seconds)
      end
      return 0
    end
  end
end
redis.call('SET', KEYS[1], ARGV[1], 'EX', ARGV[4])
install_check(ARGV[4])
return 1
"""


class DelegatedCatalogRuntimeCache:
    """Async Redis projection of the registered catalog documents."""

    def __init__(self, redis: Any, *, tenant: str, project: str) -> None:
        self._redis = redis
        self._tenant = str(tenant or "").strip()
        self._project = str(project or "").strip()

    def _key(self, suffix: str) -> str:
        return f"{self._tenant}:{self._project}:kdcube:delegated-catalog:{suffix}"

    def active_key(self) -> str:
        return self._key("active")

    def check_key(self) -> str:
        return self._key("check")

    def version_key(self, version: str) -> str:
        return self._key(f"version:{validated_version_name(version)}")

    async def read_active(self) -> CatalogDocument | None:
        pipeline = self._redis.pipeline(transaction=True)
        pipeline.get(self.active_key())
        current_run_id, (raw,) = await execute_epoch_transaction(pipeline)
        payload = decode_cache_value(raw)
        if payload is None:
            return None
        cached_run_id = str(payload.get("redis_run_id") or "").strip()
        if not current_run_id or cached_run_id != current_run_id:
            return None
        return self._document(payload, label="active")

    async def read_for_check(self, resources: Iterable[str]) -> CheckCatalog:
        """The active catalog as one check needs it, read from Redis now: the index, then its rows.

        Raises ``CheckViewUnusable`` when it cannot answer; the caller then reads the document.
        """
        pipeline = self._redis.pipeline(transaction=True)
        pipeline.hget(self.check_key(), INDEX_FIELD)
        pipeline.getrange(self.active_key(), -ACTIVE_TAIL_BYTES, -1)
        run_id, (raw, active_tail) = await execute_epoch_transaction(pipeline)
        index = parse_index(raw, current_run_id=run_id)
        assert_active_version(index, active_tail)
        positions = index.positions_for(resources)
        if not positions:
            return CheckCatalog(index, {})
        pipeline = self._redis.pipeline(transaction=True)
        pipeline.hmget(self.check_key(), [PUBLICATION_FIELD, *(row_field(n) for n in positions)])
        _, ((publication, *rows),) = await execute_epoch_transaction(pipeline)
        assert_same_publication(index, publication)
        return CheckCatalog(
            index, {n: parse_row(index, n, row) for n, row in zip(positions, rows)})

    async def discard_active(self) -> None:
        """Drop the serving entries, the active document and its check form, so the next read goes to the durable
        catalog. Publication calls it before a changed catalog is made durable and again when installing it fails:
        no previous catalog may keep serving after a failed replacement (W469; the operator's ruling of 19 Dec 2026,
        no kept copy of access answers on the server, the catalogue included)."""
        await self._redis.delete(self.active_key(), self.check_key())

    async def discard_check(self) -> None:
        """Drop a check form that does not fit; installing the active document writes it again."""
        await self._redis.delete(self.check_key())

    async def read_version(self, version: str) -> CatalogDocument | None:
        return await self._read(self.version_key(version), label=f"version:{version}")

    async def publish_active(self, document: CatalogDocument, *, ttl_seconds: int) -> bool:
        """Install a newly registered active document, refreshing residency."""
        return await self._install_active(document, ttl_seconds=ttl_seconds, allow_equal=True)

    async def restore_active(self, document: CatalogDocument, *, ttl_seconds: int) -> bool:
        """Repopulate after a miss. Never displaces a newer or equal live entry."""
        return await self._install_active(document, ttl_seconds=ttl_seconds, allow_equal=False)

    async def cache_version(self, document: CatalogDocument, *, ttl_seconds: int) -> None:
        """Immutable historical documents need no compare: identity is the key."""
        document.verify()
        await self._redis.set(
            self.version_key(document.version),
            encode_cache_value(document.to_dict()),
            ex=max(1, int(ttl_seconds)),
        )

    async def _install_active(
        self, document: CatalogDocument, *, ttl_seconds: int, allow_equal: bool
    ) -> bool:
        document.verify()
        run_id = await redis_run_id(self._redis)
        if not run_id:
            raise RuntimeError("delegated catalog Redis run id is unavailable")
        payload = {**document.to_dict(), "redis_run_id": run_id}
        check_fields = check_view_fields(document, redis_run_id=run_id)
        result = await self._redis.eval(
            _INSTALL_ACTIVE_LUA,
            2,
            self.active_key(),
            self.check_key(),
            encode_cache_value(payload),
            document.version,
            "1" if allow_equal else "0",
            str(max(1, int(ttl_seconds))),
            run_id,
            *(part for field in check_fields.items() for part in field),
        )
        installed = bool(int(result or 0))
        if not installed:
            _LOGGER.info(
                "[connection-hub.delegated-catalog] refused active install version=%s allow_equal=%s",
                document.version,
                allow_equal,
            )
        return installed

    async def _read(self, key: str, *, label: str) -> CatalogDocument | None:
        payload = decode_cache_value(await self._redis.get(key))
        if payload is None:
            return None
        return self._document(payload, label=label)

    @staticmethod
    def _document(payload: Any, *, label: str) -> CatalogDocument | None:
        try:
            return CatalogDocument.from_mapping(payload, owned=True)
        except CatalogDocumentError as exc:
            # Unusable cache data, not authority: the caller read-throughs.
            _LOGGER.warning(
                "[connection-hub.delegated-catalog] discarding cached %s: %s", label, exc.reason
            )
            return None


__all__ = ["DelegatedCatalogRuntimeCache"]
