# SPDX-License-Identifier: MIT
# Copyright (c) 2026 Elena Viter

"""When an account is removed here, its service is asked to end the access it gave. That may fail, and the account goes all the same.
Then an access that is out already, with a machine that had a permit for a call (``call_permit``), lasts until its own end.
So a failure leaves one line in the log: which service, and what kind of failure. Never the access, nor whose it was."""

from __future__ import annotations

import asyncio
import logging
from typing import Any

from connection_hub.remote_mcp.address import NO_HOST, host_of

LOGGER = logging.getLogger("kdcube.connection_hub.ended_access")


class _Says:
    def __init__(self, transport: Any) -> None:
        self._transport = transport

    def __getattr__(self, name: str) -> Any:
        return getattr(self._transport, name)

    async def revoke_credential(self, *, endpoint: str = "", **given: Any) -> Any:
        try:
            return await self._transport.revoke_credential(endpoint=endpoint, **given)
        except (Exception, asyncio.CancelledError) as exc:   # cancelled: it didn't answer in time
            LOGGER.warning("[connection-hub.ended-access] the access at %s could not be ended there: %s", host_of(endpoint) or NO_HOST,
                           type(exc).__name__)
            raise


def says_when_an_access_did_not_end(service: Any) -> Any:
    """The same service of a person's outside accounts."""
    if callable(getattr(service._transport, "revoke_credential", None)):
        service._transport = _Says(service._transport)
    return service


__all__ = ["says_when_an_access_did_not_end"]
