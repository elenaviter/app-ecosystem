# SPDX-License-Identifier: MIT
"""The return address of an app that a person registered at an outside server.

It is written down there, and only its person can change it there. So the address stays with the app: it is kept in the
sign-in that was made with it, and every later sign-in with this app, the person's own or a member's to whom it is lent,
uses the one that is kept. A sign-in from before has none kept: its app knows the full address of this server.
"""
from __future__ import annotations

import json
import logging
from collections.abc import Mapping
from typing import Any

from .lent_apps import KEPT_AS, is_account, kept_return

LOGGER = logging.getLogger(__name__)


class ReturnKept:
    """The store of all sign-ins, writing down with an own app the address its sign-in came back to.

    A renewed access is written without it, by code that knows nothing of it: then it is taken from the one before."""

    def __init__(self, inner: Any, returned_to: str = "") -> None:
        self._inner, self._returned_to = inner, returned_to

    async def set(self, *, owner_subject: str, secret_ref: str, value: str) -> None:
        kept = _read(value) if is_account(secret_ref) else None
        if kept_return(kept) == "":
            address = self._returned_to or await self._before(owner_subject, secret_ref, kept)
            if address:
                value = json.dumps({**kept, KEPT_AS: address}, ensure_ascii=True, sort_keys=True, separators=(",", ":"))
        await self._inner.set(owner_subject=owner_subject, secret_ref=secret_ref, value=value)

    async def _before(self, owner_subject: str, secret_ref: str, kept: Mapping[str, Any]) -> str:
        try:
            before = _read(await self._inner.get(owner_subject=owner_subject, secret_ref=secret_ref))
        except Exception as exc:  # noqa: BLE001 - the renewed access itself has to be kept: the server ended the one before
            LOGGER.warning("[connection-hub.remote_mcp] the return address of an app wasn't carried on: %s", type(exc).__name__)
            return ""
        return kept_return(before, kept) or ""

    async def get(self, *, owner_subject: str, secret_ref: str) -> str | None:
        return await self._inner.get(owner_subject=owner_subject, secret_ref=secret_ref)

    async def delete(self, *, owner_subject: str, secret_ref: str) -> None:
        await self._inner.delete(owner_subject=owner_subject, secret_ref=secret_ref)


def _read(value: Any) -> dict[str, Any] | None:
    try:
        found = json.loads(value or "")
    except (TypeError, ValueError):
        return None
    return found if isinstance(found, dict) else None


__all__ = ["ReturnKept"]
