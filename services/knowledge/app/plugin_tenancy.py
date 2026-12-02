"""Per-tenant plugin enablement.

`plugin_registration` (shared with other services) records the plugin code
installed in this image — one row per plugin, service-wide. Whether a tenant
uses a plugin is that tenant's decision, recorded here: a plugin is active
for a tenant only when it is registered and the tenant has enabled it.
"""

from __future__ import annotations

import json
from typing import Optional

import asyncpg



def _parse(row: asyncpg.Record) -> dict:
    result = dict(row)
    if isinstance(result.get("manifest"), str):
        result["manifest"] = json.loads(result["manifest"])
    return result


async def _lock_name(conn, name: str) -> None:
    """Registering code under a name and enabling it take turns, so a check
    of who has it active still holds when the write lands."""
    await conn.execute("SELECT pg_advisory_xact_lock(hashtextextended($1, 0))", f"plugin:{name}")


async def _set_status(conn, tenant_id: str, name: str, status: str) -> None:
    await conn.execute(
        """
        INSERT INTO plugin_tenant (tenant_id, name, status) VALUES ($1, $2, $3)
        ON CONFLICT (tenant_id, name) DO UPDATE SET status = EXCLUDED.status, updated_at = now()
        """,
        tenant_id, name, status,
    )


async def set_tenant_status(pool, tenant_id: str, name: str, status: str) -> None:
    async with pool.acquire() as conn, conn.transaction():
        await _lock_name(conn, name)
        await _set_status(conn, tenant_id, name, status)


async def registration_for_tenant(pool, tenant_id: str, name: str) -> Optional[dict]:
    """The registration with `status` as this tenant sees it (`disabled`
    until the tenant enables it)."""
    row = await pool.fetchrow(
        """
        SELECT r.name, r.plugin_type, r.version, r.manifest, r.checksum, r.registered_at,
               COALESCE(t.status, 'disabled') AS status
        FROM plugin_registration r
        LEFT JOIN plugin_tenant t ON t.name = r.name AND t.tenant_id = $1
        WHERE r.name = $2
        """,
        tenant_id, name,
    )
    return None if row is None else _parse(row)


async def find_active(pool, tenant_id: str, plugin_type: str, field: str, value: str) -> Optional[dict]:
    row = await pool.fetchrow(
        """
        SELECT r.name, r.plugin_type, r.version, r.manifest, r.checksum, r.registered_at, t.status
        FROM plugin_registration r
        JOIN plugin_tenant t ON t.name = r.name AND t.tenant_id = $1 AND t.status = 'active'
        WHERE r.plugin_type = $2 AND r.manifest->>$3 = $4
        """,
        tenant_id, plugin_type, field, value,
    )
    return None if row is None else _parse(row)


async def list_active(pool, tenant_id: str, plugin_type: str) -> list[dict]:
    rows = await pool.fetch(
        """
        SELECT r.name, r.plugin_type, r.version, r.manifest, r.checksum, r.registered_at, t.status
        FROM plugin_registration r
        JOIN plugin_tenant t ON t.name = r.name AND t.tenant_id = $1 AND t.status = 'active'
        WHERE r.plugin_type = $2
        """,
        tenant_id, plugin_type,
    )
    return [_parse(row) for row in rows]


async def register(
    pool, tenant_id: str, *, entry_point: str, expected_plugin_type: str, conflict_check=None
) -> dict:
    """Records installed plugin code and enables it for `tenant_id`. The
    manifest is read in the plugin sandbox: registering never imports
    plugin code into this process."""
    from holon_common.plugin import PluginConflictError, PluginManifest, assert_entry_point_allowed

    from . import plugin_sandbox

    assert_entry_point_allowed(entry_point)
    described = await plugin_sandbox.describe(entry_point, tenant_id=tenant_id)
    manifest = PluginManifest.model_validate(described["manifest"])
    if manifest.plugin_type != expected_plugin_type:
        raise PluginConflictError(
            f"entry point {entry_point!r} declares plugin_type {manifest.plugin_type!r}, "
            f"expected {expected_plugin_type!r}"
        )
    if conflict_check is not None:
        conflict = await conflict_check(pool, manifest)
        if conflict is not None:
            raise PluginConflictError(conflict)
    checksum = described["checksum"]
    async with pool.acquire() as conn, conn.transaction():
        await _lock_name(conn, manifest.name)
        current = await conn.fetchval("SELECT checksum FROM plugin_registration WHERE name = $1", manifest.name)
        if current is not None and current != checksum:
            others = await conn.fetch(
                "SELECT tenant_id FROM plugin_tenant WHERE name = $1 AND status = 'active' AND tenant_id <> $2",
                manifest.name, tenant_id,
            )
            if others:
                raise PluginConflictError(
                    f"plugin {manifest.name!r} is active for another tenant with different code; "
                    "register it under another name"
                )
        await conn.execute(
            """
            INSERT INTO plugin_registration (name, plugin_type, version, manifest, checksum, status)
            VALUES ($1, $2, $3, $4::jsonb, $5, 'active')
            ON CONFLICT (name) DO UPDATE SET
                plugin_type = EXCLUDED.plugin_type, version = EXCLUDED.version, manifest = EXCLUDED.manifest,
                checksum = EXCLUDED.checksum, status = 'active'
            """,
            manifest.name, manifest.plugin_type, manifest.version, manifest.model_dump_json(), checksum,
        )
        await _set_status(conn, tenant_id, manifest.name, "active")
    return await registration_for_tenant(pool, tenant_id, manifest.name)
