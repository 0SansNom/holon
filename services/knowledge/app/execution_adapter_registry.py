"""Execution adapter plugin registry.

Registers and resolves custom execution engine adapters for ObjectTypes.
"""

from __future__ import annotations

from typing import Optional

import asyncpg

from holon_common.plugin import PluginConflictError

from . import plugin_tenancy


async def register_execution_adapter_plugin(pool: asyncpg.Pool, tenant_id: str, *, entry_point: str) -> dict:
    def _validate(manifest) -> Optional[str]:
        if not manifest.adapter_object_type:
            return "execution_adapter plugin manifest must declare adapter_object_type"
        return None

    return await plugin_tenancy.register(
        pool, tenant_id, entry_point=entry_point, expected_plugin_type="execution_adapter", validate=_validate
    )


async def get_execution_adapter_registration(pool: asyncpg.Pool, tenant_id: str, name: str) -> Optional[dict]:
    return await plugin_tenancy.registration_for_tenant(pool, tenant_id, name)


async def set_execution_adapter_status(pool: asyncpg.Pool, tenant_id: str, name: str, status: str) -> Optional[dict]:
    await plugin_tenancy.set_tenant_status(pool, tenant_id, name, status)
    return await plugin_tenancy.registration_for_tenant(pool, tenant_id, name)


async def find_active_adapter_for_object_type(pool: asyncpg.Pool, tenant_id: str, object_type: str) -> Optional[str]:
    """The entry point of the ObjectType's active adapter for this tenant, or
    `None` — the caller (`execution.py`) then uses the built-in DuckDB
    adapter. Adapters run in the plugin sandbox.
    """
    registration = await plugin_tenancy.find_active(pool, tenant_id, "execution_adapter", "adapter_object_type", object_type)
    if registration is None:
        return None
    return registration["manifest"]["entry_point"]


async def find_active_adapter_checksum(pool: asyncpg.Pool, tenant_id: str, object_type: str) -> Optional[str]:
    registration = await plugin_tenancy.find_active(pool, tenant_id, "execution_adapter", "adapter_object_type", object_type)
    if registration is None:
        return None
    return registration.get("checksum")


__all__ = [
    "register_execution_adapter_plugin",
    "get_execution_adapter_registration",
    "set_execution_adapter_status",
    "find_active_adapter_for_object_type",
    "find_active_adapter_checksum",
    "PluginConflictError",
]
