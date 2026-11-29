"""Versions of a tenant's whole ontology.

Each governed write leaves the ontology lock through `record_ontology_version`,
which snapshots every live definition and stores it as the next version when
the content differs from the latest one. Drafts and branches are not part of
the ontology until published, and instance data never is.
"""

from __future__ import annotations

import hashlib
import json
from typing import Any, Optional

import asyncpg

# (snapshot key, table, key column, columns that are not definition content)
_REGISTRIES: tuple[tuple[str, str, str, tuple[str, ...]], ...] = (
    # `classification` is recomputed from the source data on every sync.
    ("object_types", "object_type", "name", ("classification",)),
    ("relation_types", "relation_type", "name", ()),
    ("interfaces", "interface_type", "name", ()),
    ("action_types", "action_type", "name", ()),
    ("value_types", "value_type", "name", ()),
    ("shared_property_types", "shared_property_type", "api_name", ()),
    ("object_type_groups", "object_type_group", "name", ()),
    ("object_sets", "object_set", "name", ()),
)
_ALWAYS_EXCLUDED = ("tenant_id", "created_at")


def _decode(value: Any) -> Any:
    return json.loads(value) if isinstance(value, str) else value


async def build_snapshot(conn, tenant_id: str) -> dict[str, dict[str, dict]]:
    snapshot: dict[str, dict[str, dict]] = {}
    for key, table, key_column, excluded in _REGISTRIES:
        drop = list(_ALWAYS_EXCLUDED + excluded)
        rows = await conn.fetch(
            f"SELECT {key_column} AS _key, to_jsonb(t) - $2::text[] AS body "
            f"FROM {table} t WHERE tenant_id = $1 ORDER BY {key_column}",
            tenant_id, drop,
        )
        snapshot[key] = {row["_key"]: _decode(row["body"]) for row in rows}
    return snapshot


def content_hash(snapshot: dict) -> str:
    canonical = json.dumps(snapshot, sort_keys=True, separators=(",", ":"), default=str)
    return hashlib.sha256(canonical.encode()).hexdigest()


def diff_snapshots(old: Optional[dict], new: dict) -> dict[str, dict]:
    """Per registry: names added, removed, and changed (with the fields)."""
    old = old or {}
    out: dict[str, dict] = {}
    for key in sorted(set(old) | set(new)):
        before, after = old.get(key) or {}, new.get(key) or {}
        added = sorted(set(after) - set(before))
        removed = sorted(set(before) - set(after))
        changed = {
            name: sorted(
                field for field in set(before[name]) | set(after[name])
                if before[name].get(field) != after[name].get(field)
            )
            for name in sorted(set(before) & set(after))
            if before[name] != after[name]
        }
        if added or removed or changed:
            out[key] = {"added": added, "removed": removed, "changed": changed}
    return out


async def record_ontology_version(conn: asyncpg.Connection, tenant_id: str) -> Optional[int]:
    """Called with the tenant's ontology lock held. Returns the new version,
    or None when nothing changed since the latest one."""
    async with conn.transaction():
        snapshot = await build_snapshot(conn, tenant_id)
        digest = content_hash(snapshot)
        latest = await conn.fetchrow(
            "SELECT version, content_hash, snapshot FROM ontology_version "
            "WHERE tenant_id = $1 ORDER BY version DESC LIMIT 1",
            tenant_id,
        )
        if latest is not None and latest["content_hash"] == digest:
            return None
        version = (latest["version"] + 1) if latest else 1
        changes = diff_snapshots(_decode(latest["snapshot"]) if latest else None, snapshot)
        await conn.execute(
            "INSERT INTO ontology_version (tenant_id, version, content_hash, snapshot, changes) "
            "VALUES ($1, $2, $3, $4::jsonb, $5::jsonb)",
            tenant_id, version, digest,
            json.dumps(snapshot, default=str), json.dumps(changes),
        )
        return version


def _row(row, *, with_snapshot: bool) -> dict:
    out = {
        "version": row["version"],
        "content_hash": row["content_hash"],
        "changes": _decode(row["changes"]),
        "created_at": row["created_at"],
    }
    if with_snapshot:
        out["snapshot"] = _decode(row["snapshot"])
    return out


async def list_ontology_versions(pool, tenant_id: str, *, limit: int = 100) -> list[dict]:
    rows = await pool.fetch(
        "SELECT version, content_hash, changes, created_at FROM ontology_version "
        "WHERE tenant_id = $1 ORDER BY version DESC LIMIT $2",
        tenant_id, limit,
    )
    return [_row(row, with_snapshot=False) for row in rows]


async def get_ontology_version(pool, tenant_id: str, version: int) -> Optional[dict]:
    row = await pool.fetchrow(
        "SELECT * FROM ontology_version WHERE tenant_id = $1 AND version = $2", tenant_id, version
    )
    return _row(row, with_snapshot=True) if row else None


async def diff_ontology_versions(pool, tenant_id: str, from_version: int, to_version: int) -> dict:
    before = await get_ontology_version(pool, tenant_id, from_version)
    after = await get_ontology_version(pool, tenant_id, to_version)
    missing = [v for v, row in ((from_version, before), (to_version, after)) if row is None]
    if missing:
        raise LookupError(f"unknown ontology version(s): {missing}")
    return {
        "from": from_version,
        "to": to_version,
        "changes": diff_snapshots(before["snapshot"], after["snapshot"]),
    }


async def record_baselines(pool) -> None:
    """At startup: every tenant with definitions gets a current version, so
    history starts from the ontology as deployed, not from its next edit."""
    from .governance import ontology_write_lock

    tenants = await pool.fetch(
        " UNION ".join(f"SELECT tenant_id FROM {table}" for _, table, _, _ in _REGISTRIES)
    )
    for row in tenants:
        async with ontology_write_lock(pool, row["tenant_id"]):
            pass
