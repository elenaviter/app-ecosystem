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
  current publication does not ask again (``recent``). A Save always asks.
- Anything but a current answer leaves the stored Control as it is; the
  editor then shows that Control with its revision and time.
"""

from __future__ import annotations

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
        self._last: "OrderedDict[tuple[str, str, str, str], float]" = OrderedDict()

    async def publish_first(self, publisher: Optional[DescriptorControlPublisher], *, tenant: str, project: str,
                            application: str, agent: str, debounce: bool = True) -> DescriptorPublication:
        if card_key_held():
            raise CardStorageError("card_lock_order_violation")
        if publisher is None:
            return DescriptorPublication(STATE_NOT_BOUND)
        key = (tenant, project, application, agent)
        now = self._clock()
        last = self._last.get(key)
        if debounce and last is not None and now - last < self._debounce:
            return DescriptorPublication(STATE_RECENT)
        try:
            state = _normalized(await publisher(application, agent))
        except Exception as exc:  # noqa: BLE001 - the stored Control stands; the editor says so
            LOGGER.warning("Descriptor Control publish-first failed: application=%s agent=%s error=%s",
                           application, agent, type(exc).__name__)
            state = STATE_FAILED
        if state in (STATE_PUBLISHED, STATE_UNCHANGED):
            self._last[key] = now
            self._last.move_to_end(key)
            while len(self._last) > self._max:
                self._last.popitem(last=False)
        return DescriptorPublication(state)


def descriptor_control_changed_refusal(publication: DescriptorPublication,
                                       access: Mapping[str, Any] | None = None) -> dict[str, Any]:
    """The Save refusal when publishing first changed the Control under the administrator."""
    return {"ok": False, "error": DESCRIPTOR_CONTROL_CHANGED, "message": DESCRIPTOR_CONTROL_CHANGED_MESSAGE,
            "retryable": False, "status": 409,
            "descriptor_publication": publication.to_dict(
                published_revision=(access or {}).get("card_revision"),
                published_at=(access or {}).get("updated_at"))}


__all__ = [
    "DEBOUNCE_SECONDS",
    "DESCRIPTOR_CONTROL_CHANGED",
    "DESCRIPTOR_CONTROL_CHANGED_MESSAGE",
    "DescriptorControlPublication",
    "DescriptorControlPublisher",
    "DescriptorPublication",
    "card_key_held",
    "descriptor_control_changed_refusal",
]
