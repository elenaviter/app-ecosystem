# SPDX-License-Identifier: MIT
# Copyright (c) 2026 Elena Viter

"""Ask an agent's application to publish its descriptor Control first.

Only the application's deployment publishes an agent's shared descriptor
Control. Before a platform administrator opens or saves that Control, the Hub
asks the platform (through a publisher it binds for requests routed to the
Hub) to publish the agent's current descriptor, so the administrator never
reviews or edits an older one.

- The publisher takes the application's own publication lock and may call the
  Hub back, so it is never called while this task holds a Card key; such a
  call is refused with ``card_lock_order_violation``.
- Opening the same agent's Control again within ``debounce_seconds`` after a
  current publication under the same catalog version does not ask again
  (``recent``); a catalog move asks again. A Save always asks.
- Concurrent asks for one agent (same tenant, project, application, agent and
  catalog version) in this process share one call to the application
  (single-flight); across processes the application's publication lock
  serializes them and the later ones get ``unchanged``.
- Anything but a current answer leaves the stored Control as it is; the
  editor then shows that Control with its revision and time.
"""

from __future__ import annotations

import asyncio
import logging
import time
from collections import OrderedDict
from dataclasses import dataclass
from typing import Any, Awaitable, Callable, Mapping, Optional

from connection_hub.delegated_credentials.cards.locks import _ROW_OPERATION
from connection_hub.delegated_credentials.cards.store import CardStorageError

LOGGER = logging.getLogger(__name__)

DescriptorControlPublisher = Callable[[str, str], Awaitable[str]]

DEBOUNCE_SECONDS = 10.0
STATE_PUBLISHED = "published"
STATE_UNCHANGED = "unchanged"
STATE_RECENT = "recent"
STATE_NOT_BOUND = "not_bound"
STATE_FAILED = "failed"
_CURRENT = (STATE_PUBLISHED, STATE_UNCHANGED, STATE_RECENT)
_KNOWN = (STATE_PUBLISHED, STATE_UNCHANGED, "busy", "unavailable")

DESCRIPTOR_CONTROL_CHANGED = "descriptor_control_changed"
DESCRIPTOR_CONTROL_CHANGED_MESSAGE = "The agent's descriptor changed; review the new Control."


@dataclass(frozen=True)
class DescriptorPublication:
    """What the application answered when asked to publish first."""

    state: str

    @property
    def changed(self) -> bool:
        """The application published a descriptor different from the stored Control."""
        return self.state == STATE_PUBLISHED

    @property
    def current(self) -> bool:
        """The stored Control now carries the application's current descriptor."""
        return self.state in _CURRENT

    def to_dict(self, *, published_revision: Any = None, published_at: Any = None) -> dict[str, Any]:
        out: dict[str, Any] = {"state": self.state, "current": self.current, "control_changed": self.changed}
        if published_revision is not None:
            out["published_revision"] = published_revision
        if published_at:
            out["published_at"] = published_at
        return out


def _normalized(outcome: Any) -> str:
    text = str(outcome or "").strip()
    if text in _KNOWN or (text.startswith("refused:") and len(text) > len("refused:")):
        return text[:160]
    return STATE_FAILED


def card_key_held() -> bool:
    """Whether this task holds a Card mutation key right now."""
    operation = _ROW_OPERATION.get()
    return operation is not None and not operation.closed and bool(operation.resources)


class DescriptorControlPublication:
    """Publish-first calls of one Hub process, debounced per agent."""

    def __init__(self, *, debounce_seconds: float = DEBOUNCE_SECONDS,
                 clock: Callable[[], float] = time.monotonic, max_agents: int = 1024) -> None:
        self._debounce = max(0.0, float(debounce_seconds))
        self._clock = clock
        self._max = max(1, int(max_agents))
        self._last: "OrderedDict[tuple[str, str, str, str, str], float]" = OrderedDict()
        self._inflight: dict[tuple[str, str, str, str, str], "asyncio.Future[str]"] = {}

    async def publish_first(self, publisher: Optional[DescriptorControlPublisher], *, tenant: str, project: str,
                            application: str, agent: str, debounce: bool = True,
                            catalog_version: str = "") -> DescriptorPublication:
        if card_key_held():
            raise CardStorageError("card_lock_order_violation")
        if publisher is None:
            return DescriptorPublication(STATE_NOT_BOUND)
        key = (tenant, project, application, agent, str(catalog_version or ""))
        now = self._clock()
        last = self._last.get(key)
        if debounce and last is not None and now - last < self._debounce:
            return DescriptorPublication(STATE_RECENT)
        inflight = self._inflight.get(key)
        if inflight is not None:
            return DescriptorPublication(await asyncio.shield(inflight))
        future: "asyncio.Future[str]" = asyncio.get_running_loop().create_future()
        self._inflight[key] = future
        try:
            try:
                state = _normalized(await publisher(application, agent))
            except Exception as exc:  # noqa: BLE001 - the stored Control stands; the editor says so
                LOGGER.warning("Descriptor Control publish-first failed: application=%s agent=%s error=%s",
                               application, agent, type(exc).__name__)
                state = STATE_FAILED
        except BaseException:
            future.set_result(STATE_FAILED)
            raise
        finally:
            if self._inflight.get(key) is future:
                self._inflight.pop(key, None)
        future.set_result(state)
        if state in (STATE_PUBLISHED, STATE_UNCHANGED):
            self._last[key] = self._clock()
            self._last.move_to_end(key)
            while len(self._last) > self._max:
                self._last.popitem(last=False)
        return DescriptorPublication(state)


def removed_control_entries(before: Any, after: Any) -> list[dict[str, str]]:
    """What a newer Control no longer holds, by catalog key: resource, dimension and value."""
    removed: list[dict[str, str]] = []
    for dimension in ("resource_grants", "resource_operations"):
        old, new = dict(getattr(before, dimension, None) or {}), dict(getattr(after, dimension, None) or {})
        for resource in sorted(old):
            for value in sorted(set(old[resource]) - set(new.get(resource, ()))):
                removed.append({"resource": resource, "dimension": dimension, "value": str(value)})
    old_named = getattr(getattr(before, "named_service_operations", None), "operations", None) or {}
    new_named = getattr(getattr(after, "named_service_operations", None), "operations", None) or {}
    for resource in sorted(old_named):
        for namespace in sorted(old_named[resource]):
            kept = set(dict(new_named.get(resource, {})).get(namespace, ()))
            for operation in sorted(set(old_named[resource][namespace]) - kept):
                removed.append({"resource": resource, "dimension": "named_service_operations",
                                "value": f"{namespace}/{operation}"})
    return removed


def descriptor_control_changed_refusal(publication: DescriptorPublication,
                                       access: Mapping[str, Any] | None = None,
                                       *, removed: list[dict[str, str]] | None = None) -> dict[str, Any]:
    """The Save refusal when publishing first changed the Control under the person saving.

    ``removed`` names what the newer Control no longer holds (the owner's Save
    after a publication that narrowed it).
    """
    out = {"ok": False, "error": DESCRIPTOR_CONTROL_CHANGED, "message": DESCRIPTOR_CONTROL_CHANGED_MESSAGE,
           "retryable": False, "status": 409,
           "descriptor_publication": publication.to_dict(
               published_revision=(access or {}).get("card_revision"),
               published_at=(access or {}).get("updated_at"))}
    if removed:
        out["removed"] = list(removed)
    return out


__all__ = [
    "DEBOUNCE_SECONDS",
    "DESCRIPTOR_CONTROL_CHANGED",
    "DESCRIPTOR_CONTROL_CHANGED_MESSAGE",
    "DescriptorControlPublication",
    "DescriptorControlPublisher",
    "DescriptorPublication",
    "card_key_held",
    "descriptor_control_changed_refusal",
    "removed_control_entries",
]
