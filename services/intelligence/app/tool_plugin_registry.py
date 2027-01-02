"""External agent tool plugin registry.

Registers and resolves synthetic agent tools exposed to the Agent Runtime.
"""

from __future__ import annotations

import json
from typing import Optional

import asyncpg
import httpx
from .knowledge_urls import holon_url

from holon_common.plugin import (
    PluginConflictError,
    PluginManifest,
    load_entry_point,
)

from . import tool_plugin_sandbox
from .tool_plugin_entry import assert_entry_point_allowed

_PLUGIN_TYPE = "agent_tool"


def _parse_row(row) -> dict:
    result = dict(row)
    if isinstance(result["manifest"], str):
        result["manifest"] = json.loads(result["manifest"])
    return result


async def claim_legacy_tool_plugins(pool: asyncpg.Pool, tenant_id: str) -> None:
    """Rows registered before plugins were tenant-scoped belong to the process tenant."""
    await pool.execute("UPDATE plugin_registration SET tenant_id = $1 WHERE tenant_id IS NULL", tenant_id)


async def register_tool_plugin(
    pool: asyncpg.Pool,
    http: httpx.AsyncClient,
    *,
    tenant_id: str,
    entry_point: str,
    knowledge_url: str,
    headers: dict,
) -> dict:
    assert_entry_point_allowed(entry_point)
    # Real Knowledge Action tool names, computed the identical way
    # `agent_runtime._list_tools` does — a plugin can't register a tool
    # name that would collide with (and, to the model, be indistinguishable
    # from) a genuine, audited ontology Action.
    response = await http.get(holon_url(knowledge_url, "/actions"), headers=headers)
    response.raise_for_status()
    knowledge_tool_names = {action["name"].replace(".", "_") for action in response.json()}

    described = await tool_plugin_sandbox.describe_tool_plugin(entry_point)
    manifest = PluginManifest.model_validate(described["manifest"])
    plugin_checksum = described["checksum"]
    if manifest.entry_point != entry_point:
        raise PluginConflictError(
            f"manifest entry_point {manifest.entry_point!r} does not match requested {entry_point!r}"
        )
    if manifest.plugin_type != _PLUGIN_TYPE:
        raise PluginConflictError(
            f"entry point {entry_point!r} declares plugin_type {manifest.plugin_type!r}, expected {_PLUGIN_TYPE!r}"
        )
    if not manifest.tool_name or not manifest.tool_description or not manifest.input_schema:
        raise PluginConflictError(
            "agent_tool plugin manifest must declare tool_name, tool_description, and input_schema"
        )
    if manifest.tool_name in knowledge_tool_names:
        raise PluginConflictError(f"tool name {manifest.tool_name!r} collides with a real Knowledge Action")
    existing = await pool.fetchrow(
        "SELECT name FROM plugin_registration WHERE tenant_id = $1 AND plugin_type = $2 "
        "AND manifest->>'tool_name' = $3 AND status = 'active'",
        tenant_id, _PLUGIN_TYPE, manifest.tool_name,
    )
    if existing is not None and existing["name"] != manifest.name:
        raise PluginConflictError(
            f"tool name {manifest.tool_name!r} is already claimed by active plugin {existing['name']!r}"
        )

    await pool.execute(
        """
        INSERT INTO plugin_registration (tenant_id, name, plugin_type, version, manifest, checksum, status)
        VALUES ($1, $2, $3, $4, $5::jsonb, $6, 'active')
        ON CONFLICT (tenant_id, name) DO UPDATE SET
            plugin_type = EXCLUDED.plugin_type, version = EXCLUDED.version, manifest = EXCLUDED.manifest,
            checksum = EXCLUDED.checksum, status = 'active'
        """,
        tenant_id, manifest.name, manifest.plugin_type, manifest.version, manifest.model_dump_json(),
        plugin_checksum,
    )
    return await get_tool_plugin_registration(pool, tenant_id, manifest.name)


async def get_tool_plugin_registration(pool: asyncpg.Pool, tenant_id: str, name: str) -> Optional[dict]:
    row = await pool.fetchrow(
        "SELECT * FROM plugin_registration WHERE tenant_id = $1 AND name = $2 AND plugin_type = $3",
        tenant_id, name, _PLUGIN_TYPE,
    )
    return None if row is None else _parse_row(row)


async def set_tool_plugin_status(pool: asyncpg.Pool, tenant_id: str, name: str, status: str) -> Optional[dict]:
    await pool.execute(
        "UPDATE plugin_registration SET status = $3 WHERE tenant_id = $1 AND name = $2 AND plugin_type = $4",
        tenant_id, name, status, _PLUGIN_TYPE,
    )
    return await get_tool_plugin_registration(pool, tenant_id, name)


async def list_active_tool_plugins(pool: asyncpg.Pool, tenant_id: str) -> list[dict]:
    """Called from `agent_runtime._list_tools()` every turn — recomputed fresh
    so disabling a plugin takes effect on the very next turn.
    """
    rows = await pool.fetch(
        "SELECT * FROM plugin_registration WHERE tenant_id = $1 AND plugin_type = $2 AND status = 'active'",
        tenant_id, _PLUGIN_TYPE,
    )
    return [_parse_row(row) for row in rows]


def load_tool_plugin(manifest: dict):
    return load_entry_point(manifest["entry_point"])


__all__ = [
    "claim_legacy_tool_plugins",
    "register_tool_plugin",
    "get_tool_plugin_registration",
    "set_tool_plugin_status",
    "list_active_tool_plugins",
    "load_tool_plugin",
    "PluginConflictError",
]
