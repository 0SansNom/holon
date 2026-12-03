"""Export format plugin registry.

Registers and resolves custom export serializers for dataset output formats.
"""

from __future__ import annotations

from typing import Optional

import asyncpg

from holon_common.plugin import (
    PluginConflictError,
    find_active_by_manifest_field,
)

from . import plugin_tenancy

BUILTIN_FORMAT_NAMES = {"json"}


async def register_export_format_plugin(pool: asyncpg.Pool, tenant_id: str, *, entry_point: str) -> dict:
    async def _conflict_check(pool: asyncpg.Pool, manifest) -> Optional[str]:
        if not manifest.format_name or not manifest.content_type:
            return "export_format plugin manifest must declare format_name and content_type"
        if manifest.format_name in BUILTIN_FORMAT_NAMES:
            return f"format name {manifest.format_name!r} collides with the built-in format"
        existing = await find_active_by_manifest_field(pool, "export_format", "format_name", manifest.format_name)
        if existing is not None and existing["name"] != manifest.name:
            return f"format name {manifest.format_name!r} is already claimed by active plugin {existing['name']!r}"
        return None

    return await plugin_tenancy.register(
        pool, tenant_id, entry_point=entry_point, expected_plugin_type="export_format", conflict_check=_conflict_check
    )


async def get_export_format_registration(pool: asyncpg.Pool, tenant_id: str, name: str) -> Optional[dict]:
    return await plugin_tenancy.registration_for_tenant(pool, tenant_id, name)


async def set_export_format_status(pool: asyncpg.Pool, tenant_id: str, name: str, status: str) -> Optional[dict]:
    await plugin_tenancy.set_tenant_status(pool, tenant_id, name, status)
    return await plugin_tenancy.registration_for_tenant(pool, tenant_id, name)


async def find_active_format(pool: asyncpg.Pool, tenant_id: str, format_name: str):
    """Returns `(entry point, content_type)`, or `None` if
    `format_name` isn't a registered active plugin (the caller decides
    what to do about `json`, the always-available built-in, itself).
    """
    registration = await plugin_tenancy.find_active(pool, tenant_id, "export_format", "format_name", format_name)
    if registration is None:
        return None
    return registration["manifest"]["entry_point"], registration["manifest"]["content_type"]


__all__ = [
    "BUILTIN_FORMAT_NAMES",
    "register_export_format_plugin",
    "get_export_format_registration",
    "set_export_format_status",
    "find_active_format",
    "PluginConflictError",
]
