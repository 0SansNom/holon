"""Function plugin registry.

Registers and resolves computed logic functions used by derived properties and action side effects.
"""

from __future__ import annotations

from typing import Optional

import asyncpg

from holon_common.plugin import PluginConflictError

from . import plugin_tenancy


async def register_function_plugin(pool: asyncpg.Pool, tenant_id: str, *, entry_point: str) -> dict:
    def _validate(manifest) -> Optional[str]:
        if not manifest.function_name:
            return "function plugin manifest must declare function_name"
        return None

    return await plugin_tenancy.register(
        pool, tenant_id, entry_point=entry_point, expected_plugin_type="function", validate=_validate
    )


async def get_function_plugin_registration(pool: asyncpg.Pool, tenant_id: str, name: str) -> Optional[dict]:
    return await plugin_tenancy.registration_for_tenant(pool, tenant_id, name)


async def set_function_plugin_status(pool: asyncpg.Pool, tenant_id: str, name: str, status: str) -> Optional[dict]:
    await plugin_tenancy.set_tenant_status(pool, tenant_id, name, status)
    return await plugin_tenancy.registration_for_tenant(pool, tenant_id, name)


async def list_active_function_plugins(pool: asyncpg.Pool, tenant_id: str) -> list[dict]:
    return await plugin_tenancy.list_active(pool, tenant_id, "function")


async def find_active_function_by_name(pool: asyncpg.Pool, tenant_id: str, function_name: str) -> Optional[dict]:
    """The Function plugin backing `function_name`, if this tenant has it
    enabled — derived properties, Action edit functions and side effects
    all resolve through here."""
    return await plugin_tenancy.find_active(pool, tenant_id, "function", "function_name", function_name)


async def call(registration: dict, kwargs: dict, *, tenant_id: str):
    """One Function call, in the plugin sandbox."""
    from . import plugin_sandbox

    return await plugin_sandbox.call_one(
        registration["manifest"]["entry_point"], kwargs, tenant_id=tenant_id, checksum=registration.get("checksum"),
    )


async def call_many(registration: dict, items: list[dict], *, tenant_id: str) -> list[dict]:
    """One Function call per item, in one sandbox process."""
    from . import plugin_sandbox

    return await plugin_sandbox.call_many(
        registration["manifest"]["entry_point"], items, tenant_id=tenant_id, checksum=registration.get("checksum"),
    )


__all__ = [
    "register_function_plugin",
    "get_function_plugin_registration",
    "set_function_plugin_status",
    "list_active_function_plugins",
    "find_active_function_by_name",
    "call",
    "call_many",
    "PluginConflictError",
]
