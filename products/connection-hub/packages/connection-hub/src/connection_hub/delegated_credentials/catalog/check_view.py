# SPDX-License-Identifier: MIT
# Copyright (c) 2026 Elena Viter

"""What one access check reads of the active catalog: an index, then the rows it needs.

The active document also carries what people read (labels, descriptions, groups)
and parts no check uses. A publication therefore writes a second form beside it,
in the same Redis step: an index of every row in its order, and one entry per
row. A check reads the index fresh, lets the catalog's own matching choose the
row for its request, and reads that row.

Nothing here is kept between checks. Whatever does not fit (absent, another
Redis run, replaced while it was read, damaged) is reported, and the caller
reads the whole document instead.
"""

from __future__ import annotations

import hashlib
from dataclasses import dataclass, replace
from typing import Any, Iterable, Mapping

from connection_hub.delegated_credentials.cache_io import (
    decode_cache_value,
    encode_cache_value,
    pack_cache_value,
    unpack_cache_value,
)
from connection_hub.delegated_credentials.catalog.models import CatalogDocument
from connection_hub.delegated_credentials.oauth.config import (
    OAuthDelegatedClientConfig,
    OAuthDelegatedResourceConfig,
    OAuthDelegatedToolConfig,
    oauth_delegated_config_from_connections,
)
from connection_hub.delegated_credentials.resource_operations import resource_matches

# v1 cannot say which tools go only through a project's own door: read as nothing, so the whole catalog answers.
CHECK_VIEW_SCHEMA = "connection_hub.delegated_catalog_check.v3"
OWN_DOOR_MARKS = ("asked_only", "for_host")
INDEX_FIELD = "index"
# Names one publication: the second read asks for it, so rows of another are never taken.
PUBLICATION_FIELD = "publication"
# The end of the active document that holds its version; a version name is far shorter.
ACTIVE_TAIL_BYTES = 256


class CheckViewUnusable(RuntimeError):
    """The check form cannot answer; ``reason`` says why, for the log and the count."""

    def __init__(self, reason: str) -> None:
        super().__init__(reason)
        self.reason = reason


class CatalogRowNotRead(RuntimeError):
    """A check asked about a row it had not named before reading."""


def assert_active_version(index: CheckIndex, active_tail: Any) -> None:
    """The form must describe the catalog that is active now, read in the same transaction.

    A writer that does not know this form replaces only the active document. That document is encoded
    with sorted keys and ``version`` is its last one, so its end names it.
    """
    if not _text(active_tail).endswith(encode_cache_value({"version": index.version})[1:]):
        raise CheckViewUnusable("not_the_active_version")


def row_field(position: int) -> str:
    return f"row:{position}"


def _digest(encoded: str) -> str:
    return hashlib.sha256(encoded.encode("utf-8")).hexdigest()[:32]


def _text(raw: Any) -> str:
    return raw.decode("utf-8", "replace") if isinstance(raw, (bytes, bytearray)) else str(raw or "")


def _config_with(rows: tuple[OAuthDelegatedResourceConfig, ...]) -> OAuthDelegatedClientConfig:
    """The catalog's own matching over these rows."""
    return replace(oauth_delegated_config_from_connections({}), resources=rows)


def _project_needs(tool: Any) -> dict[str, Any]:
    """What the same reading needs to come to the same answer again."""
    door = {"sends": True} if tool.project_door_only else {}
    if tool.project_needs is None:
        return {"stricter_way": True, **door}
    return {**door, "accounts": {provider: list(rights) for provider, rights in tool.project_needs[1].items()}}


def _own_door(tool: Any) -> dict[str, Any]:
    """The marks that leave a tool to the own door alone. They count for every caller, whoever decides about the row."""
    return {mark: True for mark in OWN_DOOR_MARKS if getattr(tool, mark)}


def _row_mapping(row: OAuthDelegatedResourceConfig) -> dict[str, Any]:
    """Everything of a row that decides access; the parser reads it back to the same values."""
    return {
        "resource": row.resource,
        "grants": list(row.grants),
        "tools": [{"name": tool.name, "grants": list(tool.grants),
                   **(_project_needs(tool) if row.project_decides else {}), **_own_door(tool)} for tool in row.tools],
        "identity_scope": row.identity_scope,
        "named_services": dict(row.named_services),
        "admin_only": row.admin_only,
        "resource_selection": row.resource_selection,
        "entry_bound": row.entry_bound,
        "project_decides": row.project_decides,
        "selector_type": row.selector_type,
        "managed_grants": list(row.managed_grants),
        "tools_from_server": row.tools_from_server,
    }


def check_view_fields(document: CatalogDocument, *, redis_run_id: str) -> dict[str, str]:
    """The Redis hash of one published document: its index and one packed field per row.

    A row is mostly the names of its operations, and every check of that resource reads it.
    """
    rows = oauth_delegated_config_from_connections(document.connections).resources
    encoded = [pack_cache_value(_row_mapping(row)) for row in rows]
    index = {
        "schema": CHECK_VIEW_SCHEMA,
        "version": document.version,
        "redis_run_id": redis_run_id,
        "rows": [
            {"resource": row.resource, "entry_bound": row.entry_bound, "project_decides": row.project_decides,
             "own_door": {tool.name: list(_own_door(tool)) for tool in row.tools if _own_door(tool)}, "digest": _digest(value)}
            for row, value in zip(rows, encoded)
        ],
    }
    encoded_index = encode_cache_value(index)
    return {
        INDEX_FIELD: encoded_index,
        PUBLICATION_FIELD: _digest(encoded_index),
        **{row_field(position): value for position, value in enumerate(encoded)},
    }


@dataclass(frozen=True)
class CheckIndex:
    publication: str
    version: str
    redis_run_id: str
    rows: tuple[OAuthDelegatedResourceConfig, ...]
    digests: tuple[str, ...]

    def positions_for(self, resources: Iterable[str]) -> tuple[int, ...]:
        """The rows the catalog's own matching can return for these requests or Card keys."""
        resources = tuple(resources)
        config = _config_with(self.rows)
        chosen = [
            config.card_selector_config(selector, request_resource=resource)
            for resource in resources
            for selector in ("*", resource)
        ]
        return tuple(n for n, row in enumerate(self.rows) if any(row is match for match in chosen)
                     or row.project_decides and any(resource_matches(row.resource, one) for one in resources))


def parse_index(raw: Any, *, current_run_id: str) -> CheckIndex:
    if raw is None:
        raise CheckViewUnusable("absent")
    payload = decode_cache_value(raw) or {}
    if payload.get("schema") != CHECK_VIEW_SCHEMA:
        raise CheckViewUnusable("unreadable")
    run_id = str(payload.get("redis_run_id") or "")
    if not current_run_id or run_id != current_run_id:
        raise CheckViewUnusable("other_redis_run")
    entries = payload.get("rows")
    version = str(payload.get("version") or "")
    if not version or not isinstance(entries, list) or not all(isinstance(item, Mapping) for item in entries):
        raise CheckViewUnusable("unreadable")
    if not all(isinstance(item.get("project_decides"), bool) for item in entries):
        # Written before the mark existed, so it can't say which rows have it: the whole catalog answers.
        raise CheckViewUnusable("unreadable")
    if not all(isinstance(item.get("own_door"), Mapping) for item in entries):
        raise CheckViewUnusable("unreadable")   # the same for the tools only the own door may call
    return CheckIndex(
        publication=_digest(_text(raw)),
        version=version,
        redis_run_id=run_id,
        rows=tuple(
            OAuthDelegatedResourceConfig(
                resource=str(item.get("resource") or ""), grants=(), entry_bound=item.get("entry_bound") is True,
                project_decides=item["project_decides"], tools=tuple(
                    OAuthDelegatedToolConfig(name=str(name), label=str(name), **{mark: mark in marks for mark in OWN_DOOR_MARKS})
                    for name, marks in item["own_door"].items()))
            for item in entries
        ),
        digests=tuple(str(item.get("digest") or "") for item in entries),
    )


def assert_same_publication(index: CheckIndex, raw: Any) -> None:
    if _text(raw) != index.publication:
        raise CheckViewUnusable("replaced_while_read")


def parse_row(index: CheckIndex, position: int, raw: Any) -> OAuthDelegatedResourceConfig:
    text = _text(raw)
    if not text or _digest(text) != index.digests[position]:
        raise CheckViewUnusable("row_mismatch")
    # A row written before the packed form is plain JSON; the next publication replaces it.
    row = decode_cache_value(text) if text.startswith("{") else unpack_cache_value(text)
    parsed = oauth_delegated_config_from_connections(
        {"delegated_credentials": {"oauth": {"resources": [row or {}]}}}
    ).resources
    if len(parsed) != 1:
        raise CheckViewUnusable("row_mismatch")
    return parsed[0]


class CheckCatalog:
    """The active catalog for one check: every row's pattern, and the whole of the rows it read.

    ``authorization.ActiveCatalogCapabilities`` decides on it as on the whole document.
    """

    def __init__(self, index: CheckIndex, rows: Mapping[int, OAuthDelegatedResourceConfig]) -> None:
        self.version = index.version
        self.config = _config_with(tuple(rows.get(n, row) for n, row in enumerate(index.rows)))
        self._not_read = tuple(row for n, row in enumerate(index.rows) if n not in rows)

    def require_read(self, row: OAuthDelegatedResourceConfig | None) -> None:
        if any(row is other for other in self._not_read):
            raise CatalogRowNotRead(row.resource)


__all__ = [
    "ACTIVE_TAIL_BYTES",
    "CHECK_VIEW_SCHEMA",
    "INDEX_FIELD",
    "PUBLICATION_FIELD",
    "CatalogRowNotRead",
    "CheckCatalog",
    "CheckIndex",
    "CheckViewUnusable",
    "assert_active_version",
    "assert_same_publication",
    "check_view_fields",
    "parse_index",
    "parse_row",
    "row_field",
]
