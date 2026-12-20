"""Versions of a tenant's whole ontology.

Each governed write leaves the ontology lock through `record_ontology_version`,
which snapshots every live definition and stores it as the next version when
the content differs from the latest one. A periodic reconciler records any
change that reached the tables some other way. Drafts and branches are not
part of the ontology until published, and instance data never is.

Storage: each distinct definition body is stored once (`ontology_definition`,
keyed by its content hash); a version is a manifest {registry: {name: hash}}.
"""

from __future__ import annotations

from .errors import RestoreBlocked

import asyncio
import hashlib
import json
import logging
from contextvars import ContextVar
from typing import Any, Optional

import asyncpg

logger = logging.getLogger(__name__)

RECONCILE_INTERVAL_SECONDS = 60.0
RECONCILER_ACTOR = "system:reconciler"

_ALWAYS_EXCLUDED = ("tenant_id", "created_at")


class OntologyVersionNotFound(LookupError):
    pass


def _registries():
    from .registry import REGISTRIES

    return REGISTRIES


_restored_from: ContextVar[Optional[int]] = ContextVar("ontology_restored_from", default=None)
_columns_cache: dict[str, frozenset[str]] = {}


def _decode(value: Any) -> Any:
    return json.loads(value) if isinstance(value, str) else value


def _canonical(value: Any) -> str:
    return json.dumps(value, sort_keys=True, separators=(",", ":"), default=str)


def content_hash(value: Any) -> str:
    return hashlib.sha256(_canonical(value).encode()).hexdigest()


async def build_snapshot(conn, tenant_id: str) -> dict[str, dict[str, dict]]:
    snapshot: dict[str, dict[str, dict]] = {}
    for registry in _registries():
        key, table, key_column = registry.key, registry.table, registry.key_column
        drop = list(_ALWAYS_EXCLUDED + registry.excluded)
        rows = await conn.fetch(
            f"SELECT {key_column} AS _key, to_jsonb(t) - $2::text[] AS body "
            f"FROM {table} t WHERE tenant_id = $1 ORDER BY {key_column}",
            tenant_id, drop,
        )
        snapshot[key] = {row["_key"]: _decode(row["body"]) for row in rows}
    return snapshot


def manifest_of(snapshot: dict) -> dict[str, dict[str, str]]:
    return {key: {name: content_hash(body) for name, body in entries.items()} for key, entries in snapshot.items()}


def _changed_fields(before: dict, after: dict, *, with_values: bool):
    fields = sorted(f for f in set(before) | set(after) if before.get(f) != after.get(f))
    if not with_values:
        return fields
    return {f: {"before": before.get(f), "after": after.get(f)} for f in fields}


def diff_snapshots(old: Optional[dict], new: dict, *, with_values: bool = False) -> dict[str, dict]:
    """Per registry: names added, removed, and changed — with the changed
    fields, or with each field's before/after value."""
    old = old or {}
    out: dict[str, dict] = {}
    for key in sorted(set(old) | set(new)):
        before, after = old.get(key) or {}, new.get(key) or {}
        added = sorted(set(after) - set(before))
        removed = sorted(set(before) - set(after))
        changed = {
            name: _changed_fields(before[name], after[name], with_values=with_values)
            for name in sorted(set(before) & set(after))
            if before[name] != after[name]
        }
        if added or removed or changed:
            out[key] = {"added": added, "removed": removed, "changed": changed}
    return out


async def _store_bodies(conn, tenant_id: str, snapshot: dict, manifest: dict, only: Optional[set] = None) -> None:
    rows = [
        (tenant_id, manifest[key][name], _canonical(body))
        for key, entries in snapshot.items()
        for name, body in entries.items()
        if only is None or manifest[key][name] in only
    ]
    if rows:
        await conn.executemany(
            "INSERT INTO ontology_definition (tenant_id, content_hash, body) VALUES ($1, $2, $3::jsonb) "
            "ON CONFLICT (tenant_id, content_hash) DO NOTHING",
            rows,
        )


async def _load_bodies(conn, tenant_id: str, hashes: set[str]) -> dict[str, dict]:
    if not hashes:
        return {}
    rows = await conn.fetch(
        "SELECT content_hash, body FROM ontology_definition WHERE tenant_id = $1 AND content_hash = ANY($2::text[])",
        tenant_id, sorted(hashes),
    )
    return {row["content_hash"]: _decode(row["body"]) for row in rows}


async def load_snapshot(conn, tenant_id: str, manifest: dict) -> dict[str, dict[str, dict]]:
    bodies = await _load_bodies(conn, tenant_id, {h for entries in manifest.values() for h in entries.values()})
    return {key: {name: bodies[h] for name, h in entries.items()} for key, entries in manifest.items()}


async def _manifest_diff(conn, tenant_id: str, old: Optional[dict], new: dict, new_snapshot: dict) -> dict:
    """Changes between two manifests, loading only the bodies that differ."""
    old = old or {}
    changed_old = {
        old[key][name]
        for key in old for name in old[key]
        if name in new.get(key, {}) and new[key][name] != old[key][name]
    }
    old_bodies = await _load_bodies(conn, tenant_id, changed_old)
    out: dict[str, dict] = {}
    for key in sorted(set(old) | set(new)):
        before, after = old.get(key) or {}, new.get(key) or {}
        added = sorted(set(after) - set(before))
        removed = sorted(set(before) - set(after))
        changed = {
            name: _changed_fields(old_bodies[before[name]], new_snapshot[key][name], with_values=False)
            for name in sorted(set(before) & set(after))
            if before[name] != after[name]
        }
        if added or removed or changed:
            out[key] = {"added": added, "removed": removed, "changed": changed}
    return out


async def record_ontology_version(conn: asyncpg.Connection, tenant_id: str, *, actor_urn: str) -> Optional[int]:
    """Called with the tenant's ontology lock held. Returns the new version,
    or None when nothing changed since the latest one."""
    async with conn.transaction():
        snapshot = await build_snapshot(conn, tenant_id)
        manifest = manifest_of(snapshot)
        digest = content_hash(manifest)
        latest = await conn.fetchrow(
            "SELECT version, content_hash, manifest FROM ontology_version "
            "WHERE tenant_id = $1 ORDER BY version DESC LIMIT 1",
            tenant_id,
        )
        if latest is not None and latest["content_hash"] == digest:
            return None
        previous = _decode(latest["manifest"]) if latest else None
        known = {h for entries in (previous or {}).values() for h in entries.values()}
        fresh = {h for entries in manifest.values() for h in entries.values()} - known
        await _store_bodies(conn, tenant_id, snapshot, manifest, only=fresh)
        version = (latest["version"] + 1) if latest else 1
        changes = await _manifest_diff(conn, tenant_id, previous, manifest, snapshot)
        await conn.execute(
            "INSERT INTO ontology_version (tenant_id, version, content_hash, manifest, changes, actor_urn, restored_from) "
            "VALUES ($1, $2, $3, $4::jsonb, $5::jsonb, $6, $7)",
            tenant_id, version, digest, json.dumps(manifest), json.dumps(changes, default=str),
            actor_urn, _restored_from.get(),
        )
        return version


def _summary(row) -> dict:
    return {
        "version": row["version"],
        "content_hash": row["content_hash"],
        "changes": _decode(row["changes"]),
        "actor_urn": row["actor_urn"],
        "restored_from": row["restored_from"],
        "created_at": row["created_at"],
    }


async def list_ontology_versions(
    pool, tenant_id: str, *, limit: int = 100, before: Optional[int] = None
) -> list[dict]:
    rows = await pool.fetch(
        "SELECT version, content_hash, changes, actor_urn, restored_from, created_at FROM ontology_version "
        "WHERE tenant_id = $1 AND ($3::int IS NULL OR version < $3) ORDER BY version DESC LIMIT $2",
        tenant_id, limit, before,
    )
    return [_summary(row) for row in rows]


async def _version_row(conn, tenant_id: str, version: int):
    return await conn.fetchrow(
        "SELECT * FROM ontology_version WHERE tenant_id = $1 AND version = $2", tenant_id, version
    )


async def get_ontology_version(pool, tenant_id: str, version: int) -> Optional[dict]:
    row = await _version_row(pool, tenant_id, version)
    if row is None:
        return None
    return {**_summary(row), "snapshot": await load_snapshot(pool, tenant_id, _decode(row["manifest"]))}


async def diff_ontology_versions(pool, tenant_id: str, from_version: int, to_version: int) -> dict:
    before = await get_ontology_version(pool, tenant_id, from_version)
    after = await get_ontology_version(pool, tenant_id, to_version)
    missing = [v for v, row in ((from_version, before), (to_version, after)) if row is None]
    if missing:
        raise OntologyVersionNotFound(f"unknown ontology version(s): {missing}")
    return {
        "from": from_version,
        "to": to_version,
        "changes": diff_snapshots(before["snapshot"], after["snapshot"], with_values=True),
    }


async def _tenants_with_definitions(pool) -> list[str]:
    rows = await pool.fetch(
        " UNION ".join(f"SELECT tenant_id FROM {registry.table}" for registry in _registries())
    )
    return sorted({row["tenant_id"] for row in rows})


async def reconcile_once(pool) -> None:
    """Records the current ontology of every tenant that changed since its
    latest version — the first pass at startup is the history's baseline."""
    from .governance import ontology_write_lock, set_ontology_actor

    set_ontology_actor(RECONCILER_ACTOR)
    for tenant_id in await _tenants_with_definitions(pool):
        async with ontology_write_lock(pool, tenant_id):
            pass


async def reconcile_forever(pool, *, interval: float = RECONCILE_INTERVAL_SECONDS) -> None:
    while True:
        try:
            await reconcile_once(pool)
        except asyncio.CancelledError:
            raise
        except Exception:
            logger.exception("ontology version reconciliation failed")
        await asyncio.sleep(interval)


# --- restore ---------------------------------------------------------------


async def _columns(conn, table: str) -> frozenset[str]:
    if table not in _columns_cache:
        rows = await conn.fetch(
            "SELECT column_name FROM information_schema.columns "
            "WHERE table_schema = current_schema() AND table_name = $1",
            table,
        )
        _columns_cache[table] = frozenset(row["column_name"] for row in rows)
    return _columns_cache[table]


def _properties(ot: dict) -> set[str]:
    return set(_decode(ot.get("property_mapping")) or {}) | set(_decode(ot.get("derived_properties")) or {})


async def _restore_blockers(conn, tenant_id: str, live: dict, target: dict) -> list[str]:
    """Instance data that the target definitions would orphan."""
    from .properties import primary_key_column
    from .publishing import instance_state_keyed_by_primary_key

    problems: list[str] = []
    live_ots, target_ots = live["object_types"], target["object_types"]
    for name in sorted(set(live_ots) - set(target_ots)):
        urn = live_ots[name]["urn"]
        if await conn.fetchval(
            "SELECT EXISTS (SELECT 1 FROM object_instance_edit WHERE tenant_id = $1 AND object_type = $2) "
            "OR EXISTS (SELECT 1 FROM object_instance_tombstone WHERE tenant_id = $1 AND object_type = $2) "
            "OR EXISTS (SELECT 1 FROM instance_marking WHERE object_type_urn = $3)",
            tenant_id, name, urn,
        ):
            problems.append(f"ObjectType {name} would be removed but has instance edits, tombstones or markings")
    for name in sorted(set(live_ots) & set(target_ots)):
        before, after = live_ots[name], target_ots[name]
        removed = sorted(_properties(before) - _properties(after))
        if removed:
            rows = await conn.fetch(
                "SELECT DISTINCT property_name FROM object_instance_edit "
                "WHERE tenant_id = $1 AND object_type = $2 AND property_name = ANY($3::text[])",
                tenant_id, name, removed,
            )
            for row in rows:
                problems.append(f"ObjectType {name} would lose property {row['property_name']!r}, which has instance edits")
        if primary_key_column(before) != primary_key_column(after):
            held = await instance_state_keyed_by_primary_key(conn, {**before, "tenant_id": tenant_id})
            if held:
                problems.append(f"ObjectType {name} would change its primary key while {', '.join(held)} exist")
    for name in sorted(set(live["relation_types"]) - set(target["relation_types"])):
        urn = live["relation_types"][name]["urn"]
        if await conn.fetchval("SELECT EXISTS (SELECT 1 FROM relation_link_overlay WHERE relation_urn = $1)", urn):
            problems.append(f"RelationType {name} would be removed but has user-written links")
    for name in sorted(set(live["markings"]) - set(target["markings"])):
        marking = live["markings"][name]
        if await conn.fetchval(
            "SELECT EXISTS (SELECT 1 FROM instance_marking WHERE tenant_id = $1 AND (markings ? $2 OR markings ? $3))",
            tenant_id, name, str(marking.get("id")),
        ):
            problems.append(f"marking {name} would be removed but is applied to instances")
    return problems


async def _apply_registry(conn, tenant_id: str, key: str, live: dict, target: dict, *, update_skip=()) -> list[str]:
    """Makes one registry's rows equal to `target`; returns the names written."""
    from .registry import BY_KEY

    table, key_column = BY_KEY[key].table, BY_KEY[key].key_column
    columns = await _columns(conn, table)
    for name in sorted(set(live) - set(target)):
        await conn.execute(f'DELETE FROM {table} WHERE tenant_id = $1 AND "{key_column}" = $2', tenant_id, name)
    written: list[str] = []
    for name, body in sorted(target.items()):
        if live.get(name) == body:
            continue
        exists = name in live
        fields = [
            c for c in body
            if c in columns and c not in _ALWAYS_EXCLUDED and not (exists and c in update_skip)
        ]
        quoted = ", ".join(f'"{c}"' for c in fields)
        record = f"jsonb_populate_record(NULL::{table}, $1::jsonb)"
        if exists:
            await conn.execute(
                f'UPDATE {table} SET ({quoted}) = (SELECT {quoted} FROM {record}) '
                f'WHERE tenant_id = $2 AND "{key_column}" = $3',
                _canonical(body), tenant_id, name,
            )
        else:
            await conn.execute(
                f"INSERT INTO {table} (tenant_id, {quoted}) SELECT $2, {quoted} FROM {record}",
                _canonical(body), tenant_id,
            )
        written.append(name)
    return written


async def _remove_object_type_state(conn, urn: str) -> None:
    await conn.execute(
        "DELETE FROM ontology_review WHERE branch_id IN (SELECT id FROM ontology_branch WHERE object_type_urn = $1)", urn
    )
    await conn.execute("DELETE FROM ontology_branch WHERE object_type_urn = $1", urn)
    await conn.execute("DELETE FROM object_type_version WHERE object_type_urn = $1", urn)
    await conn.execute("DELETE FROM object_type_property WHERE object_type_urn = $1", urn)


async def _finish_object_types(conn, tenant_id: str, live: dict, written: list[str], target: dict) -> list[dict]:
    """Restored ObjectTypes get a new version number, current Value Type
    pins, a published history row and a published event."""
    from .object_types import snapshot_live_as_published, sync_classifications
    from .publishing import enqueue_published_event
    from .value_types import pin_value_type_versions

    restored: list[dict] = []
    for name in written:
        urn = target[name]["urn"]
        previous = live[name].get("version") if name in live else None
        version = await conn.fetchval(
            "SELECT GREATEST(COALESCE(MAX(version), 0), $2::int) + 1 FROM object_type_version WHERE object_type_urn = $1",
            urn, previous or 0,
        )
        pinned = await pin_value_type_versions(conn, tenant_id, _decode(target[name].get("property_types")) or {})
        await conn.execute(
            "UPDATE object_type SET version = $2, property_types = $3::jsonb WHERE urn = $1",
            urn, version, json.dumps(pinned),
        )
        await sync_classifications(conn, urn)
        await snapshot_live_as_published(conn, urn)
        await enqueue_published_event(
            conn, tenant_id=tenant_id, object_type_urn=urn, name=name, version=version, previous_version=previous,
        )
        restored.append({"name": name, "urn": urn, "version": version, "readded": name not in live})
    return restored


async def _rebump_value_types(conn, tenant_id: str, live: dict, written: list[str]) -> None:
    """A Value Type whose content changes gets a new version, its previous
    content archived — version numbers are never reused for other content."""
    from .value_types import archive_value_type_revision

    for name in written:
        if name not in live:
            continue
        await archive_value_type_revision(conn, {**live[name], "tenant_id": tenant_id, "name": name})
        await conn.execute(
            "UPDATE value_type SET version = GREATEST($3::int, COALESCE("
            "(SELECT MAX(version) FROM value_type_revision WHERE tenant_id = $1 AND name = $2), 0)) + 1 "
            "WHERE tenant_id = $1 AND name = $2",
            tenant_id, name, int(live[name].get("version") or 1),
        )


async def _replay_object_type(conn, body: dict) -> None:
    from .publishing import run_publish_validations

    from .registry import _decode as decode_field

    draft = {key: decode_field(value) for key, value in body.items()}
    draft.setdefault("object_type_urn", draft.get("urn"))
    project_urn = draft.get("project_urn")
    await run_publish_validations(
        conn,
        draft=draft,
        current=None,
        object_type_name=draft["name"],
        implements=draft.get("implements") or [],
        derived_properties=draft.get("derived_properties") or {},
        project_urn=project_urn,
        markings=draft.get("markings") or [],
        property_formats=draft.get("property_formats") or {},
        conditional_formats=draft.get("conditional_formats") or {},
        property_types=draft.get("property_types") or {},
        link_constraint_bindings=draft.get("link_constraint_bindings") or {},
        interface_property_bindings=draft.get("interface_property_bindings") or {},
        checked_project_urn=project_urn,
    )


async def _replay_checks(conn, tenant_id: str, written: dict[str, list[str]], target: dict) -> None:
    """Every restored definition passes the checks its registry runs when it
    is created, against the restored state — or the restore is refused.
    Identity is not called: a restore stays inside the database."""
    from .registry import BY_KEY, replay_create

    problems: list[str] = []
    for key, names in written.items():
        registry = BY_KEY[key]
        for name in names:
            body = target[key][name]
            try:
                if key == "object_types":
                    await _replay_object_type(conn, {**body, "tenant_id": tenant_id})
                elif registry.create is not None:
                    await replay_create(conn, registry, tenant_id=tenant_id, name=name, body=body)
            except ValueError as exc:
                problems.append(f"{key} {name}: {exc}")
    if problems:
        raise RestoreBlocked("the restored ontology does not pass its own checks: " + "; ".join(problems))


async def plan_restore(pool, tenant_id: str, version: int) -> dict:
    """What restoring `version` would change, without changing anything."""
    row = await _version_row(pool, tenant_id, version)
    if row is None:
        raise OntologyVersionNotFound(f"unknown ontology version: {version}")
    async with pool.acquire() as conn:
        target = await load_snapshot(conn, tenant_id, _decode(row["manifest"]))
        live = await build_snapshot(conn, tenant_id)
        blockers = await _restore_blockers(conn, tenant_id, live, target)
    return {
        "version": version,
        "changes": diff_snapshots(live, target),
        "blockers": blockers,
        "_live": live,
        "_target": target,
    }


async def restore_ontology_version(
    pool, tenant_id: str, version: int, *, authorize=None, before_commit=None,
) -> dict:
    """Makes the live definitions equal to `version`, in one transaction, and
    records the result as a new version. Refused when instance data would be
    orphaned. The target was a validated ontology when it was recorded.

    `authorize(plan)` checks the exact changes applied, under the lock;
    `before_commit(db, result)` runs in the transaction, before it commits."""
    from . import definition_cache
    from .governance import ontology_write_lock

    token = _restored_from.set(version)
    try:
        async with ontology_write_lock(pool, tenant_id) as db:
            row = await _version_row(db, tenant_id, version)
            if row is None:
                raise OntologyVersionNotFound(f"unknown ontology version: {version}")
            async with db.acquire() as conn:
                target = await load_snapshot(conn, tenant_id, _decode(row["manifest"]))
                live = await build_snapshot(conn, tenant_id)
                changes = diff_snapshots(live, target)
                if not changes:
                    return {"restored_from": version, "changes": {}, "object_types": [], "relation_types": []}
                if authorize is not None:
                    await authorize({"version": version, "changes": changes, "_live": live, "_target": target})
                blockers = await _restore_blockers(conn, tenant_id, live, target)
                if blockers:
                    raise RestoreBlocked(f"cannot restore version {version}: {'; '.join(blockers)}")
                for name in sorted(set(live["object_types"]) - set(target["object_types"])):
                    await _remove_object_type_state(conn, live["object_types"][name]["urn"])
                for name in sorted(set(live["relation_types"]) - set(target["relation_types"])):
                    urn = live["relation_types"][name]["urn"]
                    await conn.execute("DELETE FROM relation_link WHERE relation_urn = $1", urn)
                    await conn.execute("DELETE FROM relation_link_sync WHERE relation_urn = $1", urn)
                for name in sorted(set(live["value_types"]) - set(target["value_types"])):
                    await conn.execute(
                        "DELETE FROM value_type_revision WHERE tenant_id = $1 AND name = $2", tenant_id, name
                    )
                written: dict[str, list[str]] = {}
                try:
                    async with conn.transaction():
                        for key in (registry.key for registry in _registries()):
                            written[key] = await _apply_registry(
                                conn, tenant_id, key, live[key], target[key], update_skip=("version",),
                            )
                except asyncpg.IntegrityConstraintViolationError as exc:
                    raise RestoreBlocked(f"cannot restore version {version}: the database refuses it: {exc}") from exc
                await _rebump_value_types(conn, tenant_id, live["value_types"], written["value_types"])
                object_types = await _finish_object_types(
                    conn, tenant_id, live["object_types"], written["object_types"], target["object_types"],
                )
                await _replay_checks(conn, tenant_id, written, target)
            result = {
                "restored_from": version,
                "changes": changes,
                "object_types": object_types,
                "relation_types": [
                    {**target["relation_types"][name], "readded": name not in live["relation_types"]}
                    for name in written["relation_types"]
                ],
            }
            definition_cache.clear()
            if before_commit is not None:
                await before_commit(db, result)
        return result
    finally:
        _restored_from.reset(token)
