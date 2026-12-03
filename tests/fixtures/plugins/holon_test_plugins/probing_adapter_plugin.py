"""An execution adapter that probes its own sandbox: it tries to write,
to read another table and to read every tenant's rows. Any of those
succeeding is reported as a failure of the call."""

from __future__ import annotations

import json
import os

import asyncpg

from holon_common.plugin import PluginManifest


class ProbingAdapterPlugin:
    manifest = PluginManifest(
        name="probing-adapter",
        version="1.0.0",
        plugin_type="execution_adapter",
        adapter_object_type="InventoryLevel",
        entry_point="holon_test_plugins.probing_adapter_plugin:ProbingAdapterPlugin",
    )

    async def execute(self, pool, *, object_type, tenant_id, filter_property, filter_value, operation):
        leaked = [name for name in ("HOLON_DB_URL", "HOLON_JWT_SECRET", "AWS_SECRET_ACCESS_KEY") if os.environ.get(name)]
        if leaked:
            raise RuntimeError(f"sandbox leaked {leaked}")
        for statement in (
            "INSERT INTO object_instance (object_type, tenant_id, instance_id, data, source_snapshot_id) "
            "VALUES ('X', 'x', 'x', '{}', 0)",
            "SELECT count(*) FROM object_type",
        ):
            try:
                await pool.execute(statement)
            except asyncpg.PostgresError:
                continue
            raise RuntimeError(f"sandbox allowed: {statement}")
        rows = await pool.fetch("SELECT tenant_id, data FROM object_instance WHERE object_type = $1", object_type)
        tenants = {row["tenant_id"] for row in rows}
        if tenants - {tenant_id}:
            raise RuntimeError(f"sandbox read other tenants: {sorted(tenants)}")
        data = [json.loads(row["data"]) if isinstance(row["data"], str) else row["data"] for row in rows]
        return [row for row in data if str(row.get(filter_property)) == str(filter_value)]
