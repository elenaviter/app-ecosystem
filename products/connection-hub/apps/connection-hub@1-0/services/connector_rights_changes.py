# SPDX-License-Identifier: MIT
# Copyright (c) 2026 Elena Viter

"""Keep a durable fence around mutations of file-backed connector authority."""

from __future__ import annotations

import logging
import uuid
from collections.abc import AsyncIterator
from contextlib import asynccontextmanager
from typing import Any

from connection_hub.hub.authenticator_store import schema_for_scope

from .application_rights import PostgresApplicationRights

LOGGER = logging.getLogger("kdcube.connection_hub.connector_rights_changes")


class ConnectorRightsChanges:
    """The caller holds the connector's file mutation lock during change and recovery."""

    def __init__(
        self, *, pool: Any, tenant: str, project: str, application: str, rights: PostgresApplicationRights,
    ) -> None:
        self._pool = pool
        self._application = application
        self._rights = rights
        schema = schema_for_scope(tenant=tenant, project=project)
        self._markers = f"{schema}.connection_hub_application_account_change"

    @asynccontextmanager
    async def change(self, owner_subject: str, connector_id: str) -> AsyncIterator[None]:
        marker = uuid.uuid4().hex
        async with self._pool.acquire() as connection, connection.transaction():
            await self._rights.lock_changes(connection, application=self._application)
            # A surviving marker represents a change of uncertain outcome. Replace it
            # without a gap in the fence. Finishing this change withdraws for both.
            await connection.execute(
                f"""INSERT INTO {self._markers} (application, owner_subject, connector_id, marker)
                    VALUES ($1,$2,$3,$4)
                    ON CONFLICT (application, owner_subject, connector_id)
                    DO UPDATE SET marker=EXCLUDED.marker, started_at=clock_timestamp()""",
                self._application, owner_subject, connector_id, marker,
            )
        yield
        try:
            await self._finish(owner_subject, connector_id, marker)
        except Exception as exc:
            # The file change may already be durable. Leave the marker in place
            # and let recovery finish the withdrawal without undoing that write.
            LOGGER.warning("[connection-hub.connector-rights] withdrawal deferred: %s", type(exc).__name__)

    async def recover(self, owner_subject: str, connector_id: str) -> None:
        """Withdraw under the fence even when a crashed writer's effect is uncertain."""
        await self._finish(owner_subject, connector_id, None)

    async def pending(self, *, limit: int = 100) -> list[tuple[str, str]]:
        async with self._pool.acquire() as connection:
            rows = await connection.fetch(
                f"""SELECT owner_subject, connector_id FROM {self._markers}
                    WHERE application=$1 ORDER BY started_at, owner_subject, connector_id LIMIT $2""",
                self._application, limit,
            )
        return [(row["owner_subject"], row["connector_id"]) for row in rows]

    async def _finish(self, owner_subject: str, connector_id: str, expected: str | None) -> None:
        key = self._application, owner_subject, connector_id
        async with self._pool.acquire() as connection, connection.transaction():
            await self._rights.lock_changes(connection, application=self._application)
            marker = await connection.fetchval(
                f"""SELECT marker FROM {self._markers}
                    WHERE application=$1 AND owner_subject=$2 AND connector_id=$3 FOR UPDATE""", *key,
            )
            if marker is None or (expected is not None and marker != expected):
                return
            await self._rights.withdraw_connector(connection, application=self._application,
                                                  owner_subject=owner_subject, connector_id=connector_id)
            await connection.execute(
                f"DELETE FROM {self._markers} WHERE application=$1 AND owner_subject=$2 AND connector_id=$3", *key,
            )
