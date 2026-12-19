# SPDX-License-Identifier: MIT
# Copyright (c) 2026 Elena Viter

"""Say that delegated authority changed, so that whoever holds an open connection asks again at once.

The message names at most one Card and never what changed: the live Card is the only answer. It is sent after the
change is readable. Nobody has to listen, and it may be lost, so nothing may depend on hearing it.
"""

from __future__ import annotations

import json
import logging
from typing import Any

_LOGGER = logging.getLogger("connection_hub.delegated_cards.change_signal")


def authority_changed_channel(tenant: str, project: str) -> str:
    return f"{tenant}:{project}:kdcube:delegated-access:changed"


async def announce_authority_changed(redis: Any, *, tenant: str, project: str, access_id: str = "") -> None:
    """``access_id`` names the one Card concerned; without it, any Card may be (a Control stands over many).

    The change is committed already, so a failure here is logged and never raised.
    """
    payload = json.dumps({"access_id": access_id} if access_id else {}, separators=(",", ":"))
    try:
        await redis.publish(authority_changed_channel(tenant, project), payload)
    except Exception as exc:  # noqa: BLE001
        _LOGGER.warning("[connection-hub.delegated-cards] change not announced error_type=%s", type(exc).__name__)


__all__ = ["announce_authority_changed", "authority_changed_channel"]
