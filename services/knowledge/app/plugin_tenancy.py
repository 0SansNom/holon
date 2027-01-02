"""Per-tenant plugin registrations.

A tenant registers plugin code for itself: the registration, its manifest
and checksum, and whether it is enabled all belong to that tenant
(`plugin_tenant`). Another tenant can register different code under the
same name, and the function, format or adapter name a plugin claims is
claimed only within its tenant.
"""

from __future__ import annotations

import json
from typing import Optional

import asyncpg

_CLAIMS = {
    "function": "function_name",
    "export_format": "format_name",
    "execution_adapter": "adapter_object_type",
}
_COLUMNS = "name, plugin_type, version, manifest, checksum, registered_at, status"


def _parse(row: asyncpg.Record) -> dict:
    result = dict(row)
    if isinstance(result.get("manifest"), str):
        result["manifest"] = json.loads(result["manifest"])
    return result


async def _lock_tenant(conn, tenant_id: str) -> None:
    """A tenant's registrations and status changes take turns, so a claim
    checked here still holds when the write lands."""
    await conn.execute("SELECT pg_advisory_xact_lock(hashtextextended($1, 0))", f"plugin:{tenant_id}")


async def _claim_conflict(conn, tenant_id: str, name: str, plugin_type: str, manifest: dict) -> Optional[str]:
    field = _CLAIMS.get(plugin_type)
    value = manifest.get(field) if field else None
    if not value:
        return None
    holder = await conn.fetchval(
        """
        SELECT name FROM plugin_tenant
        WHERE tenant_id = $1 AND plugin_type = $2 AND status = 'active' AND manifest->>$3 = $4 AND name <> $5
        LIMIT 1
        """,
        tenant_id, plugin_type, field, value, name,
    )
    if holder is None:
        return None
    return f"{field} {value!r} is already claimed by active plugin {holder!r}"


async def set_tenant_status(pool, tenant_id: str, name: str, status: str) -> None:
    from holon_common.plugin import PluginConflictError

    async with pool.acquire() as conn, conn.transaction():
        await _lock_tenant(conn, tenant_id)
        row = await conn.fetchrow(
            "SELECT plugin_type, manifest FROM plugin_tenant WHERE tenant_id = $1 AND name = $2", tenant_id, name
        )
        if row is None:
            return
        if status == "active":
            manifest = row["manifest"]
            if isinstance(manifest, str):
                manifest = json.loads(manifest)
            conflict = await _claim_conflict(conn, tenant_id, name, row["plugin_type"], manifest)
            if conflict is not None:
                raise PluginConflictError(conflict)
        await conn.execute(
            "UPDATE plugin_tenant SET status = $3, updated_at = now() WHERE tenant_id = $1 AND name = $2",
            tenant_id, name, status,
        )


async def registration_for_tenant(pool, tenant_id: str, name: str) -> Optional[dict]:
    row = await pool.fetchrow(
        f"SELECT {_COLUMNS} FROM plugin_tenant WHERE tenant_id = $1 AND name = $2", tenant_id, name
    )
    return None if row is None else _parse(row)


async def find_active(pool, tenant_id: str, plugin_type: str, field: str, value: str) -> Optional[dict]:
    row = await pool.fetchrow(
        f"""
        SELECT {_COLUMNS} FROM plugin_tenant
        WHERE tenant_id = $1 AND status = 'active' AND plugin_type = $2 AND manifest->>$3 = $4
        """,
        tenant_id, plugin_type, field, value,
    )
    return None if row is None else _parse(row)


async def list_active(pool, tenant_id: str, plugin_type: str) -> list[dict]:
    rows = await pool.fetch(
        f"SELECT {_COLUMNS} FROM plugin_tenant WHERE tenant_id = $1 AND status = 'active' AND plugin_type = $2",
        tenant_id, plugin_type,
    )
    return [_parse(row) for row in rows]


async def register(pool, tenant_id: str, *, entry_point: str, expected_plugin_type: str, validate=None) -> dict:
    """Registers plugin code for `tenant_id` and enables it. The manifest is
    read in the plugin sandbox: registering never imports plugin code into
    this process."""
    from holon_common.plugin import PluginConflictError, PluginManifest, assert_entry_point_allowed

    from . import plugin_sandbox

    assert_entry_point_allowed(entry_point)
    described = await plugin_sandbox.describe(entry_point, tenant_id=tenant_id)
    manifest = PluginManifest.model_validate(described["manifest"])
    if manifest.entry_point != entry_point:
        raise PluginConflictError(
            f"entry point mismatch: registered {entry_point!r}, manifest declares {manifest.entry_point!r}"
        )
    if manifest.plugin_type != expected_plugin_type:
        raise PluginConflictError(
            f"entry point {entry_point!r} declares plugin_type {manifest.plugin_type!r}, "
            f"expected {expected_plugin_type!r}"
        )
    if validate is not None:
        problem = validate(manifest)
        if problem is not None:
            raise PluginConflictError(problem)
    manifest_body = json.loads(manifest.model_dump_json())
    async with pool.acquire() as conn, conn.transaction():
        await _lock_tenant(conn, tenant_id)
        conflict = await _claim_conflict(conn, tenant_id, manifest.name, manifest.plugin_type, manifest_body)
        if conflict is not None:
            raise PluginConflictError(conflict)
        await conn.execute(
            """
            INSERT INTO plugin_tenant (tenant_id, name, plugin_type, version, manifest, checksum, status)
            VALUES ($1, $2, $3, $4, $5::jsonb, $6, 'active')
            ON CONFLICT (tenant_id, name) DO UPDATE SET
                plugin_type = EXCLUDED.plugin_type, version = EXCLUDED.version, manifest = EXCLUDED.manifest,
                checksum = EXCLUDED.checksum, status = 'active', registered_at = now(), updated_at = now()
            """,
            tenant_id, manifest.name, manifest.plugin_type, manifest.version, json.dumps(manifest_body),
            described["checksum"],
        )
    return await registration_for_tenant(pool, tenant_id, manifest.name)
