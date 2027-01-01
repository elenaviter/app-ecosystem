# SPDX-License-Identifier: MIT
# Copyright (c) 2026 Elena Viter

"""PostgreSQL schema for minimized delegated-Card credential metadata."""

from __future__ import annotations

from typing import Any

from connection_hub.hub.authenticator_store import schema_for_scope

TABLE_CARD_HANDLE_METADATA = "connection_hub_card_handle_metadata"
TABLE_PREPARED_RESIDENT_SECRETS = "connection_hub_card_prepared_resident_secrets"
TABLE_RETIRED_RESIDENT_SECRETS = "connection_hub_card_retired_resident_secrets"


def _cleanup_columns(next_attempt_default: str = "now()") -> tuple[tuple[str, str], ...]:
    return (
        ("cleanup_attempts", "BIGINT NOT NULL DEFAULT 0"),
        ("cleanup_claim_token", "TEXT NOT NULL DEFAULT ''"),
        ("cleanup_claimed_at", "TIMESTAMPTZ"),
        ("cleanup_claim_expires_at", "TIMESTAMPTZ"),
        ("cleanup_next_attempt_at", f"TIMESTAMPTZ NOT NULL DEFAULT {next_attempt_default}"),
        ("cleanup_last_error", "TEXT NOT NULL DEFAULT ''"),
    )


def _validated_check_constraint_sql(
    *,
    schema: str,
    table: str,
    name: str,
    expression: str,
) -> str:
    return f"""
IF NOT EXISTS (
    SELECT 1 FROM pg_constraint
    WHERE conname = '{name}' AND conrelid = '{schema}.{table}'::regclass
) THEN
    ALTER TABLE {schema}.{table} ADD CONSTRAINT {name} CHECK ({expression}) NOT VALID;
END IF;
IF EXISTS (
    SELECT 1 FROM pg_constraint
    WHERE conname = '{name}' AND conrelid = '{schema}.{table}'::regclass
      AND NOT convalidated
) THEN
    ALTER TABLE {schema}.{table} VALIDATE CONSTRAINT {name};
END IF;
"""


def _add_missing_columns_sql(
    schema: str, table: str, columns: tuple[tuple[str, str], ...]
) -> str:
    return "\n".join(
        f"""
IF NOT EXISTS (
    SELECT 1 FROM pg_attribute
    WHERE attrelid = '{schema}.{table}'::regclass AND attname = '{name}'
      AND attnum > 0 AND NOT attisdropped
) THEN
    ALTER TABLE {schema}.{table} ADD COLUMN IF NOT EXISTS {name} {definition};
END IF;
"""
        for name, definition in columns
    )


async def lock_card_handle_schema(
    connection: Any, schema: str, *, shared: bool = False
) -> None:
    """Coordinate schema changes and cleanup transactions before either takes table locks."""
    lock = "pg_advisory_xact_lock_shared" if shared else "pg_advisory_xact_lock"
    await connection.execute(
        f"SELECT {lock}(hashtextextended($1, 0))",
        f"{schema}:connection-hub-card-handle-schema",
    )


def card_handle_schema(*, tenant: str, project: str) -> str:
    return schema_for_scope(tenant=tenant, project=project)


def card_handle_schema_sql(schema: str) -> str:
    """Return DDL for non-secret Card-handle metadata.

    OAuth refresh generations and access bindings already carry
    ``registry_access_id`` in their owning tables. This row therefore stores
    only the metadata that has no other durable owner: an optional host-vault
    reference for a resident-agent bearer and a durable session identifier.
    """

    prepared_columns = (
        ("state", "TEXT NOT NULL DEFAULT 'installable'"),
        *_cleanup_columns("now() + INTERVAL '5 minutes'"),
    )
    cleanup_claim_check = """
        (cleanup_claim_token = ''
            AND cleanup_claimed_at IS NULL
            AND cleanup_claim_expires_at IS NULL)
        OR
        (cleanup_claim_token ~ '^[0-9a-f]{32}$'
            AND cleanup_claimed_at IS NOT NULL
            AND cleanup_claim_expires_at IS NOT NULL
            AND cleanup_claim_expires_at > cleanup_claimed_at)
    """
    metadata_constraints = "\n".join(
        (
            _validated_check_constraint_sql(
                schema=schema,
                table=TABLE_CARD_HANDLE_METADATA,
                name="ch_card_handle_cleanup_attempts_ck",
                expression="cleanup_attempts >= 0",
            ),
            _validated_check_constraint_sql(
                schema=schema,
                table=TABLE_CARD_HANDLE_METADATA,
                name="ch_card_handle_cleanup_claim_ck",
                expression=cleanup_claim_check,
            ),
        )
    )
    prepared_constraints = "\n".join(
        (
            _validated_check_constraint_sql(
                schema=schema,
                table=TABLE_PREPARED_RESIDENT_SECRETS,
                name="ch_card_prepared_state_ck",
                expression="state IN ('installable', 'cleanup')",
            ),
            _validated_check_constraint_sql(
                schema=schema,
                table=TABLE_PREPARED_RESIDENT_SECRETS,
                name="ch_card_prepared_cleanup_attempts_ck",
                expression="cleanup_attempts >= 0",
            ),
            _validated_check_constraint_sql(
                schema=schema,
                table=TABLE_PREPARED_RESIDENT_SECRETS,
                name="ch_card_prepared_cleanup_claim_ck",
                expression=cleanup_claim_check,
            ),
        )
    )
    retired_constraints = "\n".join(
        (
            _validated_check_constraint_sql(
                schema=schema,
                table=TABLE_RETIRED_RESIDENT_SECRETS,
                name="ch_card_retired_cleanup_attempts_ck",
                expression="cleanup_attempts >= 0",
            ),
            _validated_check_constraint_sql(
                schema=schema,
                table=TABLE_RETIRED_RESIDENT_SECRETS,
                name="ch_card_retired_cleanup_claim_ck",
                expression=cleanup_claim_check,
            ),
        )
    )

    # PostgreSQL takes relation locks even for some no-op IF NOT EXISTS DDL.
    # Inspect the catalogs first, while the caller holds the schema lock.
    return f"""
DO $card_handle_schema$
BEGIN
IF NOT EXISTS (SELECT 1 FROM pg_namespace WHERE nspname = '{schema}') THEN
    CREATE SCHEMA IF NOT EXISTS {schema};
END IF;

IF to_regclass('{schema}.{TABLE_CARD_HANDLE_METADATA}') IS NULL THEN
CREATE TABLE IF NOT EXISTS {schema}.{TABLE_CARD_HANDLE_METADATA} (
    access_id                       TEXT PRIMARY KEY,
    tenant                          TEXT NOT NULL,
    project                         TEXT NOT NULL,
    card_revision                   BIGINT NOT NULL CHECK (card_revision >= 1),
    resident_access_secret_ref      TEXT NOT NULL DEFAULT '',
    resident_access_sha256          TEXT NOT NULL DEFAULT '',
    session_id                      TEXT NOT NULL DEFAULT '',
    state                           TEXT NOT NULL DEFAULT 'active'
                                    CHECK (state IN ('active', 'revoked', 'expired')),
    revision                        BIGINT NOT NULL DEFAULT 1 CHECK (revision >= 1),
    created_at                      TIMESTAMPTZ NOT NULL DEFAULT now(),
    updated_at                      TIMESTAMPTZ NOT NULL DEFAULT now(),
    retired_at                      TIMESTAMPTZ,
    expires_at                      TIMESTAMPTZ NOT NULL,
    cleanup_attempts                BIGINT NOT NULL DEFAULT 0
                                    CHECK (cleanup_attempts >= 0),
    cleanup_claim_token             TEXT NOT NULL DEFAULT '',
    cleanup_claimed_at              TIMESTAMPTZ,
    cleanup_claim_expires_at        TIMESTAMPTZ,
    cleanup_next_attempt_at         TIMESTAMPTZ NOT NULL DEFAULT now(),
    cleanup_last_error              TEXT NOT NULL DEFAULT '',
    CHECK (
        (resident_access_secret_ref = '' AND resident_access_sha256 = '')
        OR (
            resident_access_secret_ref <> ''
            AND length(resident_access_sha256) = 64
            AND resident_access_sha256 ~ '^[0-9a-f]{{64}}$'
        )
    ),
    CHECK (
        (state = 'active' AND retired_at IS NULL)
        OR (state <> 'active' AND retired_at IS NOT NULL)
    )
);
END IF;

{_add_missing_columns_sql(schema, TABLE_CARD_HANDLE_METADATA, _cleanup_columns())}

{metadata_constraints}

IF to_regclass('{schema}.connection_hub_card_handle_expiry_idx') IS NULL THEN
CREATE INDEX IF NOT EXISTS connection_hub_card_handle_expiry_idx
    ON {schema}.{TABLE_CARD_HANDLE_METADATA} (expires_at)
    WHERE state = 'active';
END IF;

IF to_regclass('{schema}.connection_hub_card_handle_current_secret_ref_uidx') IS NULL THEN
CREATE UNIQUE INDEX IF NOT EXISTS connection_hub_card_handle_current_secret_ref_uidx
    ON {schema}.{TABLE_CARD_HANDLE_METADATA} (resident_access_secret_ref)
    WHERE resident_access_secret_ref <> '';
END IF;

IF to_regclass('{schema}.connection_hub_card_handle_secret_cleanup_idx') IS NULL THEN
CREATE INDEX IF NOT EXISTS connection_hub_card_handle_secret_cleanup_idx
    ON {schema}.{TABLE_CARD_HANDLE_METADATA} (retired_at, access_id)
    WHERE state <> 'active' AND resident_access_secret_ref <> '';
END IF;

IF to_regclass('{schema}.connection_hub_card_handle_cleanup_due_idx') IS NULL THEN
CREATE INDEX IF NOT EXISTS connection_hub_card_handle_cleanup_due_idx
    ON {schema}.{TABLE_CARD_HANDLE_METADATA}
       (cleanup_next_attempt_at, retired_at, access_id)
    WHERE state <> 'active' AND resident_access_secret_ref <> '';
END IF;

IF to_regclass('{schema}.connection_hub_card_handle_retention_idx') IS NULL THEN
CREATE INDEX IF NOT EXISTS connection_hub_card_handle_retention_idx
    ON {schema}.{TABLE_CARD_HANDLE_METADATA} (retired_at, access_id)
    WHERE state <> 'active' AND resident_access_secret_ref = '';
END IF;

IF to_regclass('{schema}.{TABLE_PREPARED_RESIDENT_SECRETS}') IS NULL THEN
CREATE TABLE IF NOT EXISTS {schema}.{TABLE_PREPARED_RESIDENT_SECRETS} (
    secret_ref                      TEXT PRIMARY KEY,
    access_id                       TEXT NOT NULL,
    card_revision                   BIGINT NOT NULL CHECK (card_revision >= 1),
    resident_access_sha256          TEXT NOT NULL
                                    CHECK (resident_access_sha256 ~ '^[0-9a-f]{{64}}$'),
    envelope_created_at             TIMESTAMPTZ NOT NULL,
    expires_at                      TIMESTAMPTZ NOT NULL,
    prepared_at                     TIMESTAMPTZ NOT NULL DEFAULT now(),
    state                            TEXT NOT NULL DEFAULT 'installable'
                                    CHECK (state IN ('installable', 'cleanup')),
    cleanup_attempts                 BIGINT NOT NULL DEFAULT 0
                                    CHECK (cleanup_attempts >= 0),
    cleanup_claim_token              TEXT NOT NULL DEFAULT '',
    cleanup_claimed_at               TIMESTAMPTZ,
    cleanup_claim_expires_at         TIMESTAMPTZ,
    cleanup_next_attempt_at          TIMESTAMPTZ NOT NULL
                                    DEFAULT now() + INTERVAL '5 minutes',
    cleanup_last_error               TEXT NOT NULL DEFAULT '',
    CHECK (expires_at > envelope_created_at)
);
END IF;

{_add_missing_columns_sql(schema, TABLE_PREPARED_RESIDENT_SECRETS, prepared_columns)}

{prepared_constraints}

IF to_regclass('{schema}.connection_hub_card_prepared_secret_cleanup_idx') IS NULL THEN
CREATE INDEX IF NOT EXISTS connection_hub_card_prepared_secret_cleanup_idx
    ON {schema}.{TABLE_PREPARED_RESIDENT_SECRETS}
       (cleanup_next_attempt_at, prepared_at, access_id, secret_ref);
END IF;

IF to_regclass('{schema}.{TABLE_RETIRED_RESIDENT_SECRETS}') IS NULL THEN
CREATE TABLE IF NOT EXISTS {schema}.{TABLE_RETIRED_RESIDENT_SECRETS} (
    secret_ref                      TEXT PRIMARY KEY,
    access_id                       TEXT NOT NULL
                                    REFERENCES
                                    {schema}.{TABLE_CARD_HANDLE_METADATA}(access_id)
                                    ON DELETE RESTRICT,
    resident_access_sha256          TEXT NOT NULL
                                    CHECK (resident_access_sha256 ~ '^[0-9a-f]{{64}}$'),
    retired_at                      TIMESTAMPTZ NOT NULL DEFAULT now(),
    cleanup_attempts                BIGINT NOT NULL DEFAULT 0
                                    CHECK (cleanup_attempts >= 0),
    cleanup_claim_token             TEXT NOT NULL DEFAULT '',
    cleanup_claimed_at              TIMESTAMPTZ,
    cleanup_claim_expires_at        TIMESTAMPTZ,
    cleanup_next_attempt_at         TIMESTAMPTZ NOT NULL DEFAULT now(),
    cleanup_last_error              TEXT NOT NULL DEFAULT ''
);
END IF;

{_add_missing_columns_sql(schema, TABLE_RETIRED_RESIDENT_SECRETS, _cleanup_columns())}

{retired_constraints}

IF to_regclass('{schema}.connection_hub_card_retired_secret_cleanup_idx') IS NULL THEN
CREATE INDEX IF NOT EXISTS connection_hub_card_retired_secret_cleanup_idx
    ON {schema}.{TABLE_RETIRED_RESIDENT_SECRETS}
       (retired_at, access_id, secret_ref);
END IF;

IF to_regclass('{schema}.connection_hub_card_retired_secret_cleanup_due_idx') IS NULL THEN
CREATE INDEX IF NOT EXISTS connection_hub_card_retired_secret_cleanup_due_idx
    ON {schema}.{TABLE_RETIRED_RESIDENT_SECRETS}
       (cleanup_next_attempt_at, retired_at, access_id, secret_ref);
END IF;
END
$card_handle_schema$;
"""


__all__ = [
    "TABLE_CARD_HANDLE_METADATA",
    "TABLE_PREPARED_RESIDENT_SECRETS",
    "TABLE_RETIRED_RESIDENT_SECRETS",
    "card_handle_schema",
    "card_handle_schema_sql",
]
