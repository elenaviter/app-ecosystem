"""W2203: the catalog reads one request shares (Connection Hub).

A read that shows several people's Control Cards reads the active catalog, and each catalog version a Card was
saved with, once for all of them, so every Card of that answer is shown against the same catalog. Nothing is kept
after the request: the shared answers live in a context variable that the read's scope sets and clears.
"""

from __future__ import annotations

import asyncio
from contextlib import asynccontextmanager
from contextvars import ContextVar
from typing import Any, AsyncIterator, Awaitable, Callable


# W2203: within one read of several people's Cards, the active catalog and each saved catalog version are read
# once and shared by every Card that read shows, so all of them are shown against the same catalog. The scope ends
# with that read; nothing is kept after it.
_SHARED_CATALOG_READS: ContextVar[dict | None] = ContextVar(
    "connection_hub_shared_catalog_reads", default=None)


@asynccontextmanager
async def shared_catalog_reads_scope() -> AsyncIterator[None]:
    """Within this block, the active catalog and each saved version are read once.

    A read still in flight when the block ends (the request was cancelled) is cancelled and awaited here, so no
    catalog read outlives the request, as ``shared_membership_scope`` does for memberships."""
    shared: dict = {}
    token = _SHARED_CATALOG_READS.set(shared)
    try:
        yield
    finally:
        _SHARED_CATALOG_READS.reset(token)
        pending = [task for task in shared.values() if not task.done()]
        for task in pending:
            task.cancel()
        if pending:
            await asyncio.gather(*pending, return_exceptions=True)


async def shared_catalog_read(key: tuple, read: Callable[[], Awaitable[Any]]) -> Any:
    """``read()`` once per key inside ``shared_catalog_reads_scope``, else every time. A failure is shared too: the
    Cards of one read are all shown against the same answer."""
    shared = _SHARED_CATALOG_READS.get()
    if shared is None:
        return await read()
    if key not in shared:
        shared[key] = asyncio.ensure_future(read())
    # Shielded: retiring one Card's read (e.g. a viewer's edit question) never cancels the shared answer.
    return await asyncio.shield(shared[key])
