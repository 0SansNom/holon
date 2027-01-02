"""Shared glue for no-code source registries.

Connectors keep connect / list / read. Conflict checks, secret resolve at
fetch time, and deferred cursor commits after Iceberg write live here so
a fix is not applied five times.
"""

from __future__ import annotations

import hashlib
import json
import re
from typing import Awaitable, Callable, Optional

import asyncpg

from holon_common.connector_safety import ConnectorSafetyError, resolve_connector_secret

from .cursor_window import _cmp, dump_boundary_keys, parse_boundary_keys, resume_is_newer

CommitCursor = Callable[[], Awaitable[None]]


def attach_resume(commit: CommitCursor, provider: Callable[[], Optional[tuple[str, str]]]) -> CommitCursor:
    """Expose the cursor this commit will store, so it can be stamped before the commit runs."""
    commit.resume = provider  # type: ignore[attr-defined]
    return commit

# Whitelisted peer tables and the label used in conflict messages.
SOURCE_DATASET_TABLES: tuple[tuple[str, str], ...] = (
    ("generic_rest_source", "REST source"),
    ("sql_source", "SQL source"),
    ("object_source", "object source"),
    ("sftp_source", "SFTP source"),
    ("salesforce_source", "Salesforce source"),
)

_ALLOWED_SOURCE_TABLES = frozenset(table for table, _ in SOURCE_DATASET_TABLES)

# table → (columns that define what the source reads, resume-state columns).
# A stored or stamped cursor is only valid for the definition it was read with.
CURSOR_DEFINITION: dict[str, tuple[tuple[str, ...], tuple[str, ...]]] = {
    "generic_rest_source": (
        ("connection_name", "base_url", "record_path", "cursor_property", "incremental_param"),
        ("last_cursor_value", "cursor_boundary_keys"),
    ),
    "sql_source": (
        ("connection_name", "table_name", "query", "cursor_property"),
        ("last_cursor_value", "cursor_boundary_keys"),
    ),
    "salesforce_source": (
        ("connection_name", "soql", "cursor_property"),
        ("last_cursor_value", "cursor_boundary_keys"),
    ),
    "object_source": (
        ("connection_name", "bucket", "object_key", "key_prefix", "format", "incremental"),
        ("last_synced_key",),
    ),
    "sftp_source": (
        ("connection_name", "remote_path", "remote_prefix", "format", "incremental"),
        ("last_synced_path",),
    ),
}


# table → (connection table, columns that say which upstream the connection reads).
# Repointing the connection invalidates every cursor read through it.
CURSOR_UPSTREAM: dict[str, tuple[str, tuple[str, ...]]] = {
    "sql_source": ("sql_connection", ("dialect", "host", "port", "database")),
}


def cursor_reset_assignments(table: str) -> str:
    """`ON CONFLICT DO UPDATE` assignments that clear the resume state when the definition changes."""
    defining, state = CURSOR_DEFINITION[table]
    same = "({}) IS NOT DISTINCT FROM ({})".format(
        ", ".join(f"{table}.{column}" for column in defining),
        ", ".join(f"EXCLUDED.{column}" for column in defining),
    )
    return ",\n".join(f"{column} = CASE WHEN {same} THEN {table}.{column} ELSE NULL END" for column in state)


async def cursor_generation(pool: asyncpg.Pool, *, table: str, tenant_id: str, name: str) -> Optional[str]:
    """Fingerprint of the source row's creation and definition.

    Stamped on snapshots next to the cursor, so a cursor written by a deleted
    source of the same name, or under another definition, is never adopted.
    """
    defining, _state = CURSOR_DEFINITION[table]
    upstream = CURSOR_UPSTREAM.get(table)
    columns = ", ".join(f"s.{column}" for column in defining)
    if upstream is None:
        sql = f"SELECT s.created_at, {columns} FROM {table} s WHERE s.tenant_id = $1 AND s.name = $2"
    else:
        connection_table, upstream_columns = upstream
        extra = ", ".join(f"c.{column} AS upstream_{column}" for column in upstream_columns)
        sql = (
            f"SELECT s.created_at, {columns}, {extra} FROM {table} s "
            f"LEFT JOIN {connection_table} c ON c.tenant_id = s.tenant_id AND c.name = s.connection_name "
            "WHERE s.tenant_id = $1 AND s.name = $2"
        )
    row = await pool.fetchrow(sql, tenant_id, name)
    if row is None:
        return None
    parts = [row["created_at"], *(row[column] for column in defining)]
    if upstream is not None:
        parts.extend(row.get(f"upstream_{column}") for column in upstream[1])
    material = json.dumps(parts, default=str)
    return hashlib.sha256(material.encode()).hexdigest()[:32]
_ALLOWED_CURSOR_COLUMNS = frozenset(
    {"last_cursor_value", "last_synced_key", "last_synced_path", "cursor_boundary_keys"}
)
# Public projections are identifier lists plus `(col IS NOT NULL) AS alias`.
_COLUMN_LIST = re.compile(r"^[A-Za-z0-9_(),\s]+$")


class SourceConflictError(ValueError):
    pass


class SourceConfigError(ValueError):
    pass


class SourceFetchError(ValueError):
    pass


class ConnectionInUseError(ValueError):
    pass


class ConnectionConflictError(ValueError):
    pass


def _require_source_table(table: str) -> None:
    if table not in _ALLOWED_SOURCE_TABLES:
        raise ValueError(f"unknown source table {table!r}")


def _require_column_list(columns: str) -> None:
    if not columns or _COLUMN_LIST.fullmatch(columns) is None:
        raise ValueError("invalid source column list")


async def get_row(
    pool: asyncpg.Pool, *, table: str, columns: str, tenant_id: str, name: str
) -> Optional[dict]:
    _require_source_table(table)
    _require_column_list(columns)
    row = await pool.fetchrow(
        f"SELECT {columns} FROM {table} WHERE tenant_id = $1 AND name = $2",
        tenant_id,
        name,
    )
    return None if row is None else dict(row)


async def list_rows(pool: asyncpg.Pool, *, table: str, columns: str, tenant_id: str) -> list[dict]:
    _require_source_table(table)
    _require_column_list(columns)
    rows = await pool.fetch(
        f"SELECT {columns} FROM {table} WHERE tenant_id = $1 ORDER BY name",
        tenant_id,
    )
    return [dict(row) for row in rows]


async def delete_row(pool: asyncpg.Pool, *, table: str, tenant_id: str, name: str) -> None:
    _require_source_table(table)
    await pool.execute(
        f"DELETE FROM {table} WHERE tenant_id = $1 AND name = $2",
        tenant_id,
        name,
    )


async def set_status(
    pool: asyncpg.Pool, *, table: str, columns: str, tenant_id: str, name: str, status: str
) -> Optional[dict]:
    _require_source_table(table)
    _require_column_list(columns)
    await pool.execute(
        f"UPDATE {table} SET status = $1 WHERE tenant_id = $2 AND name = $3",
        status,
        tenant_id,
        name,
    )
    return await get_row(pool, table=table, columns=columns, tenant_id=tenant_id, name=name)


async def is_registered(pool: asyncpg.Pool, *, table: str, tenant_id: str, name: str) -> bool:
    _require_source_table(table)
    return await pool.fetchval(
        f"SELECT true FROM {table} WHERE tenant_id = $1 AND name = $2 AND status = 'active'",
        tenant_id,
        name,
    ) or False


def resolve_source_secret(ref: Optional[str], *, tenant_id: str) -> Optional[str]:
    """Resolve a stored secret_ref, re-checking tenant scope at fetch time."""
    try:
        return resolve_connector_secret(ref, tenant_id=tenant_id)
    except ConnectorSafetyError as exc:
        raise SourceFetchError(str(exc)) from exc


async def assert_dataset_available(
    pool: asyncpg.Pool,
    *,
    tenant_id: str,
    name: str,
    reserved_dataset_names: frozenset[str] = frozenset(),
    exclude_table: Optional[str] = None,
    exclude_stream: Optional[str] = None,
    exclude_pipeline: Optional[str] = None,
) -> None:
    """Refuse a dataset name already reserved, or owned by a plugin, a source,
    an active Kafka stream or a pipeline step of this tenant.

    Iceberg tables are keyed by (tenant, name), so each name has one writer.
    ``exclude_table`` / ``exclude_stream`` / ``exclude_pipeline`` name the
    caller itself, so a re-register does not collide with itself.
    """
    if exclude_table is not None and exclude_table not in _ALLOWED_SOURCE_TABLES:
        raise ValueError(f"unknown source table {exclude_table!r}")

    if name in reserved_dataset_names:
        raise SourceConflictError(f"dataset {name!r} is reserved")

    conflicting_plugin = await pool.fetchval(
        """
        SELECT name FROM plugin_registration
        WHERE manifest->>'dataset_name' = $1
          AND status = 'active'
          AND (tenant_id IS NULL OR tenant_id = $2)
        """,
        name,
        tenant_id,
    )
    if conflicting_plugin is not None:
        raise SourceConflictError(
            f"dataset {name!r} is already claimed by active plugin {conflicting_plugin!r}"
        )

    for table, label in SOURCE_DATASET_TABLES:
        if table == exclude_table:
            continue
        conflicting = await pool.fetchval(
            f"SELECT name FROM {table} WHERE tenant_id = $1 AND name = $2 AND status = 'active'",
            tenant_id,
            name,
        )
        if conflicting is not None:
            raise SourceConflictError(
                f"dataset {name!r} is already claimed by active {label} {conflicting!r}"
            )

    stream = await pool.fetchval(
        "SELECT name FROM kafka_stream_source WHERE tenant_id = $1 AND dataset_name = $2 "
        "AND status = 'active' AND name IS DISTINCT FROM $3 LIMIT 1",
        tenant_id,
        name,
        exclude_stream,
    )
    if stream is not None:
        raise SourceConflictError(f"dataset {name!r} is already claimed by active Kafka stream {stream!r}")

    producer = await pool.fetchval(
        "SELECT d.name FROM pipeline_definition d, jsonb_array_elements(d.steps) step "
        "WHERE d.tenant_id = $1 AND step->>'output_dataset' = $2 AND d.name IS DISTINCT FROM $3 LIMIT 1",
        tenant_id,
        name,
        exclude_pipeline,
    )
    if producer is not None:
        raise SourceConflictError(f"dataset {name!r} is already written by pipeline {producer!r}")


def make_property_cursor_commit(
    pool: asyncpg.Pool,
    *,
    table: str,
    tenant_id: str,
    name: str,
    cursor: str,
    boundary_keys: str,
) -> CommitCursor:
    """Persist inclusive property-cursor resume after Iceberg write succeeds."""
    if table not in _ALLOWED_SOURCE_TABLES:
        raise ValueError(f"unknown source table {table!r}")

    async def _commit(
        cursor_value: str = cursor,
        boundary: str = boundary_keys,
    ) -> None:
        async with pool.acquire() as conn:
            async with conn.transaction():
                current = await conn.fetchrow(
                    f"SELECT last_cursor_value, cursor_boundary_keys FROM {table} "
                    "WHERE tenant_id = $1 AND name = $2 FOR UPDATE",
                    tenant_id,
                    name,
                )
                if current is None:
                    return
                stored = current["last_cursor_value"]
                same_position = stored is not None and (
                    stored == cursor_value or _cmp(cursor_value, stored) == 0
                )
                if stored is not None and not resume_is_newer(cursor_value, stored) and not same_position:
                    return
                boundary_out = boundary
                if same_position:
                    merged = parse_boundary_keys(current["cursor_boundary_keys"]) | parse_boundary_keys(boundary)
                    boundary_out = dump_boundary_keys(merged)
                await conn.execute(
                    f"UPDATE {table} SET last_cursor_value = $1, cursor_boundary_keys = $2 "
                    "WHERE tenant_id = $3 AND name = $4",
                    cursor_value,
                    boundary_out,
                    tenant_id,
                    name,
                )

    return _commit


def make_column_cursor_commit(
    pool: asyncpg.Pool,
    *,
    table: str,
    tenant_id: str,
    name: str,
    column: str,
    value: str,
) -> CommitCursor:
    """Persist a single resume column after Iceberg write succeeds."""
    if table not in _ALLOWED_SOURCE_TABLES:
        raise ValueError(f"unknown source table {table!r}")
    if column not in _ALLOWED_CURSOR_COLUMNS:
        raise ValueError(f"unknown cursor column {column!r}")

    async def _commit(cursor_value: str = value) -> None:
        async with pool.acquire() as conn:
            async with conn.transaction():
                stored = await conn.fetchval(
                    f"SELECT {column} FROM {table} WHERE tenant_id = $1 AND name = $2 FOR UPDATE",
                    tenant_id,
                    name,
                )
                if stored is not None and stored != cursor_value and not resume_is_newer(cursor_value, stored):
                    return
                await conn.execute(
                    f"UPDATE {table} SET {column} = $1 WHERE tenant_id = $2 AND name = $3",
                    cursor_value,
                    tenant_id,
                    name,
                )

    return _commit


async def get_source_row(
    pool: asyncpg.Pool, *, table: str, public_columns: str, tenant_id: str, name: str
) -> Optional[dict]:
    _require_source_table(table)
    row = await pool.fetchrow(
        f"SELECT {public_columns} FROM {table} WHERE tenant_id = $1 AND name = $2",
        tenant_id,
        name,
    )
    return None if row is None else dict(row)


async def list_sources_for_tenant(
    pool: asyncpg.Pool, *, table: str, public_columns: str, tenant_id: str
) -> list[dict]:
    _require_source_table(table)
    rows = await pool.fetch(
        f"SELECT {public_columns} FROM {table} WHERE tenant_id = $1 ORDER BY name",
        tenant_id,
    )
    return [dict(row) for row in rows]


async def delete_source_row(pool: asyncpg.Pool, *, table: str, tenant_id: str, name: str) -> None:
    _require_source_table(table)
    await pool.execute(f"DELETE FROM {table} WHERE tenant_id = $1 AND name = $2", tenant_id, name)


async def set_source_status_row(
    pool: asyncpg.Pool,
    *,
    table: str,
    public_columns: str,
    tenant_id: str,
    name: str,
    status: str,
) -> Optional[dict]:
    _require_source_table(table)
    if status == "active":
        await assert_dataset_available(pool, tenant_id=tenant_id, name=name, exclude_table=table)
    await pool.execute(
        f"UPDATE {table} SET status = $1 WHERE tenant_id = $2 AND name = $3",
        status,
        tenant_id,
        name,
    )
    return await get_source_row(
        pool, table=table, public_columns=public_columns, tenant_id=tenant_id, name=name
    )


async def list_scheduled_sources_rows(pool: asyncpg.Pool, *, table: str, tenant_id: str) -> list[dict]:
    _require_source_table(table)
    rows = await pool.fetch(
        f"SELECT name, schedule_interval_minutes FROM {table} "
        "WHERE tenant_id = $1 AND status = 'active' AND schedule_interval_minutes IS NOT NULL",
        tenant_id,
    )
    return [dict(row) for row in rows]


async def list_all_scheduled_sources_rows(pool: asyncpg.Pool, *, table: str) -> list[dict]:
    _require_source_table(table)
    rows = await pool.fetch(
        f"SELECT tenant_id, name, workspace_id, schedule_interval_minutes FROM {table} "
        "WHERE status = 'active' AND schedule_interval_minutes IS NOT NULL"
    )
    return [dict(row) for row in rows]


async def is_source_active(pool: asyncpg.Pool, *, table: str, tenant_id: str, name: str) -> bool:
    _require_source_table(table)
    return (
        await pool.fetchval(
            f"SELECT true FROM {table} WHERE tenant_id = $1 AND name = $2 AND status = 'active'",
            tenant_id,
            name,
        )
        or False
    )


async def delete_connection_if_unused(
    pool: asyncpg.Pool,
    *,
    connection_table: str,
    source_table: str,
    tenant_id: str,
    name: str,
    connection_column: str = "connection_name",
) -> None:
    """Delete a connection row when no source still references it."""
    _require_source_table(source_table)
    in_use = await pool.fetch(
        f"SELECT name FROM {source_table} WHERE tenant_id = $1 AND {connection_column} = $2",
        tenant_id,
        name,
    )
    if in_use:
        source_names = [row["name"] for row in in_use]
        raise ConnectionInUseError(
            f"connection {name!r} is still used by source(s) {source_names} — repoint or delete them first"
        )
    await pool.execute(
        f"DELETE FROM {connection_table} WHERE tenant_id = $1 AND name = $2",
        tenant_id,
        name,
    )
