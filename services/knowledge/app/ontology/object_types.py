"""ObjectType core: self-serve creation and version history reads."""

from __future__ import annotations

import json
import logging
from typing import Optional

import asyncpg

from holon_common import Classification, most_restrictive

from .errors import AlreadyExists, InvalidDefinition, StateConflict, UnknownReference
from . import definition_cache
from .urns import local_name, object_type_urn, tenant_of, validate_definition_name
from .governance import governed
from .properties import resolve_property_value
from .lifecycle import (
    NON_DELETABLE_OBJECT_TYPE_STATUSES,
    normalize_deprecation_metadata,
)

logger = logging.getLogger(__name__)

INITIAL_CLASSIFICATION = "internal"


def _tenant_of_urn(urn: str) -> str | None:
    if not urn.startswith("hl:"):
        return None
    try:
        return tenant_of(urn)
    except Exception:
        return None


async def _see_epoch(pool, tenant_id: str | None) -> None:
    """Drop this process's cached definitions when another replica has written."""
    if not tenant_id:
        return
    try:
        epoch = await pool.fetchval("SELECT epoch FROM ontology_epoch WHERE tenant_id = $1", tenant_id)
    except Exception:
        logger.exception("ontology epoch read failed for %s; dropping cached definitions", tenant_id)
        definition_cache.drop_tenant(tenant_id)
        return
    definition_cache.observe_epoch(tenant_id, int(epoch or 0))

VALID_VISIBILITIES = frozenset({"prominent", "normal", "hidden"})


# All JSONB columns on `object_type`; a subset (without `column_classification`)
# covers `object_type_version`. Centralised so adding a new JSONB column only
# requires touching this constant — not the four independent call sites below.
_OT_JSONB_KEYS: tuple[str, ...] = (
    "property_mapping", "implements", "derived_properties", "markings",
    "property_formats", "conditional_formats", "property_types",
    "link_constraint_bindings", "interface_property_bindings", "column_classification",
)
# object_type_version has no column_classification column.
_OTV_JSONB_KEYS: tuple[str, ...] = _OT_JSONB_KEYS[:-1] + ("renamed_properties",)

# Scalar metadata mirrored on live + version rows.
_OT_META_KEYS: tuple[str, ...] = (
    "primary_key", "title_key", "plural_display_name", "lifecycle_status", "visibility", "icon",
    "deprecation_reason", "deprecation_deadline", "replacement_urn",
)


def title_of(instance: dict, object_type: dict | None = None) -> str:
    """Display title for an object instance — title_key, else primary_key, else name."""
    keys: list[str] = []
    if object_type:
        if object_type.get("title_key"):
            keys.append(object_type["title_key"])
        if object_type.get("primary_key"):
            keys.append(object_type["primary_key"])
    keys.append("name")
    mapping = (object_type or {}).get("property_mapping") or {}
    for key in keys:
        value = resolve_property_value(instance, key, mapping)
        if value not in (None, ""):
            return str(value)
    return str(instance.get("__primaryKey") or instance.get("id") or "")


def validate_ot_metadata(
    *,
    property_mapping: dict,
    primary_key: str,
    title_key: str | None,
    lifecycle_status: str,
    visibility: str,
    deprecation_reason: str | None = None,
    deprecation_deadline=None,
    replacement_urn: str | None = None,
) -> dict:
    """Validate OT identity metadata. Returns normalized deprecation fields."""
    if visibility not in VALID_VISIBILITIES:
        raise InvalidDefinition(f"invalid visibility: {visibility!r} (must be one of {sorted(VALID_VISIBILITIES)})")
    if not primary_key:
        raise InvalidDefinition("primary_key is required")
    if primary_key not in property_mapping:
        raise InvalidDefinition(f"primary_key {primary_key!r} must be a key in property_mapping")
    if title_key and title_key not in property_mapping:
        raise InvalidDefinition(f"title_key {title_key!r} must be a key in property_mapping")
    return normalize_deprecation_metadata(
        lifecycle_status,
        deprecation_reason=deprecation_reason,
        deprecation_deadline=deprecation_deadline,
        replacement_urn=replacement_urn,
        target="object_type",
    )


def _parse_jsonb_keys(row: asyncpg.Record, keys: tuple[str, ...]) -> dict:
    """Deserialise the JSONB columns of an asyncpg record.

    asyncpg may return JSONB columns either as an unparsed string or already
    as a Python object depending on the driver/codec configuration — the
    isinstance guard handles both without failing on either. API callers
    always receive structured dicts/lists, never raw JSON strings.
    """
    result = dict(row)
    for key in keys:
        if isinstance(result.get(key), str):
            result[key] = json.loads(result[key])
    return result


_OTV_SNAPSHOT_COLUMNS = (
    "property_mapping, description, implements, derived_properties, project_urn, markings, "
    "property_formats, conditional_formats, property_types, link_constraint_bindings, "
    "interface_property_bindings, primary_key, title_key, plural_display_name, lifecycle_status, "
    "visibility, icon, deprecation_reason, deprecation_deadline, replacement_urn"
)


async def snapshot_initial_version(conn, urn: str) -> None:
    """History row for version 1, so v1 can be diffed and rebased onto."""
    await conn.execute(
        f"""
        INSERT INTO object_type_version (object_type_urn, tenant_id, version, {_OTV_SNAPSHOT_COLUMNS}, status, published_at)
        SELECT urn, tenant_id, 1, {_OTV_SNAPSHOT_COLUMNS}, 'published', created_at
        FROM object_type WHERE urn = $1 AND version = 1
        ON CONFLICT (object_type_urn, version) DO NOTHING
        """,
        urn,
    )


async def snapshot_live_as_published(conn, urn: str) -> None:
    """History row for the live definition at its current version number."""
    await conn.execute(
        f"""
        INSERT INTO object_type_version (object_type_urn, tenant_id, version, {_OTV_SNAPSHOT_COLUMNS}, status, published_at)
        SELECT urn, tenant_id, version, {_OTV_SNAPSHOT_COLUMNS}, 'published', now()
        FROM object_type WHERE urn = $1
        """,
        urn,
    )


def _with_effective_lifecycle(parsed: dict) -> dict:
    """Adds `properties` (one entry per property, every map joined) and
    `effective_property_lifecycle`: each property's own status capped by
    the ObjectType's (never written back into property_types)."""
    from .properties import property_view

    parsed["properties"] = property_view(parsed)
    parsed["effective_property_lifecycle"] = {
        p["name"]: p["effective_lifecycle_status"] for p in parsed["properties"]
    }
    return parsed


def _parse_object_type_row(row: asyncpg.Record) -> dict:
    return _with_effective_lifecycle(_parse_jsonb_keys(row, _OT_JSONB_KEYS))


@governed
async def create_object_type(
    pool: asyncpg.Pool,
    *,
    tenant_id: str,
    workspace_id: str,
    name: str,
    source_dataset_urn: str,
    property_mapping: dict,
    description: str,
    column_classification: Optional[dict[str, str]] = None,
    primary_key: str = "id",
    title_key: Optional[str] = None,
    plural_display_name: str = "",
    lifecycle_status: str = "experimental",
    visibility: str = "normal",
    icon: Optional[str] = None,
    deprecation_reason: Optional[str] = None,
    deprecation_deadline=None,
    replacement_urn: Optional[str] = None,
) -> dict:
    """Register a self-serve ObjectType mapped to a source dataset."""
    validate_definition_name(name, kind="ObjectType")
    if source_dataset_urn and source_dataset_urn.startswith("hl:"):
        from holon_common.urn import parse as parse_urn

        try:
            ds_urn = parse_urn(source_dataset_urn)
        except ValueError as exc:
            raise InvalidDefinition(f"invalid source_dataset_urn {source_dataset_urn!r}: {exc}") from exc
        if ds_urn.tenant != tenant_id:
            raise InvalidDefinition(
                f"source_dataset_urn tenant {ds_urn.tenant!r} does not match tenant {tenant_id!r}"
            )
    dep = validate_ot_metadata(
        property_mapping=property_mapping,
        primary_key=primary_key,
        title_key=title_key,
        lifecycle_status=lifecycle_status,
        visibility=visibility,
        deprecation_reason=deprecation_reason,
        deprecation_deadline=deprecation_deadline,
        replacement_urn=replacement_urn,
    )
    urn = object_type_urn(tenant_id, workspace_id, name)
    declared = column_classification or {}
    classification = (
        most_restrictive(*(Classification(value) for value in declared.values())).value
        if declared
        else INITIAL_CLASSIFICATION
    )
    async with pool.acquire() as conn, conn.transaction():
        inserted = await conn.fetchval(
            """
            INSERT INTO object_type (
                urn, tenant_id, name, source_dataset_urn, property_mapping, classification, description,
                column_classification, primary_key, title_key, plural_display_name,
                lifecycle_status, visibility, icon, deprecation_reason, deprecation_deadline, replacement_urn
            )
            VALUES ($1, $2, $3, $4, $5::jsonb, $6, $7, $8::jsonb, $9, $10, $11, $12, $13, $14, $15, $16, $17)
            ON CONFLICT DO NOTHING
            RETURNING urn
            """,
            urn, tenant_id, name, source_dataset_urn, json.dumps(property_mapping), classification, description,
            json.dumps(declared), primary_key, title_key, plural_display_name or "",
            dep["lifecycle_status"], visibility, icon,
            dep["deprecation_reason"], dep["deprecation_deadline"], dep["replacement_urn"],
        )
        if inserted is None:
            raise AlreadyExists(f"an ObjectType named {name!r} already exists")
        await sync_classifications(conn, urn)
        await snapshot_initial_version(conn, urn)
    definition_cache.invalidate_object_type(urn=urn, tenant_id=tenant_id)
    return await get_object_type(pool, urn)


async def get_object_type_by_dataset(pool: asyncpg.Pool, tenant_id: str, source_dataset_urn: str) -> dict | None:
    await _see_epoch(pool, tenant_id)
    cache_key = definition_cache.object_type_dataset_key(tenant_id, source_dataset_urn)
    if definition_cache.has(cache_key):
        return definition_cache.get(cache_key)
    row = await pool.fetchrow(
        "SELECT * FROM object_type WHERE tenant_id = $1 AND source_dataset_urn = $2", tenant_id, source_dataset_urn
    )
    parsed = _parse_object_type_row(row) if row is not None else None
    if parsed is not None:
        definition_cache.put(cache_key, parsed)
    return parsed


async def resolve_object_type_urn(pool, tenant_id: str, name: str) -> Optional[str]:
    """An ObjectType's name is unique per tenant; its URN records the
    workspace it was created in, so it cannot be rebuilt from the name."""
    await _see_epoch(pool, tenant_id)
    cache_key = definition_cache.object_type_name_key(tenant_id, name)
    if definition_cache.has(cache_key):
        return definition_cache.get(cache_key)
    urn = await pool.fetchval(
        "SELECT urn FROM object_type WHERE tenant_id = $1 AND name = $2", tenant_id, name
    )
    if urn is not None:
        definition_cache.put(cache_key, urn)
    return urn


async def get_object_type_by_name(pool, tenant_id: str, name: str) -> dict | None:
    urn = await resolve_object_type_urn(pool, tenant_id, name)
    return await get_object_type(pool, urn) if urn else None


async def get_object_type(pool: asyncpg.Pool, urn: str) -> dict | None:
    await _see_epoch(pool, _tenant_of_urn(urn))
    cache_key = definition_cache.object_type_key(urn)
    if definition_cache.has(cache_key):
        return definition_cache.get(cache_key)
    row = await pool.fetchrow("SELECT * FROM object_type WHERE urn = $1", urn)
    parsed = _parse_object_type_row(row) if row is not None else None
    if parsed is not None:
        definition_cache.put(cache_key, parsed)
    return parsed


def _parse_version_row(row: asyncpg.Record) -> dict:
    return _parse_jsonb_keys(row, _OTV_JSONB_KEYS)


async def list_object_type_versions(pool: asyncpg.Pool, object_type_urn: str) -> list[dict]:
    rows = await pool.fetch(
        "SELECT * FROM object_type_version WHERE object_type_urn = $1 ORDER BY version DESC", object_type_urn
    )
    return [_parse_version_row(row) for row in rows]


async def get_object_type_version(pool: asyncpg.Pool, object_type_urn: str, version: int) -> Optional[dict]:
    row = await pool.fetchrow(
        "SELECT * FROM object_type_version WHERE object_type_urn = $1 AND version = $2", object_type_urn, version
    )
    return _parse_version_row(row) if row else None


async def upsert_property_classification(
    conn: asyncpg.Connection, object_type_urn: str, property_name: str, classification: str
) -> None:
    await conn.execute(
        """
        INSERT INTO object_type_property (object_type_urn, property_name, classification)
        VALUES ($1, $2, $3)
        ON CONFLICT (object_type_urn, property_name) DO UPDATE SET classification = EXCLUDED.classification
        """,
        object_type_urn, property_name, classification,
    )
    definition_cache.invalidate(definition_cache.property_classifications_key(object_type_urn))


async def sync_classifications(conn, urn: str) -> None:
    """Per-column classifications and the ObjectType rollup, derived from the
    definition (`column_classification`, `internal` by default) for every
    mapped column. Written with the definition — at create, publish and
    restore — never by ingest."""
    from holon_common import Classification, most_restrictive

    row = await conn.fetchrow("SELECT property_mapping, column_classification FROM object_type WHERE urn = $1", urn)
    if row is None:
        return
    mapping = row["property_mapping"]
    mapping = json.loads(mapping) if isinstance(mapping, str) else (mapping or {})
    declared = row["column_classification"]
    declared = json.loads(declared) if isinstance(declared, str) else (declared or {})
    per_column = {col: declared.get(col, INITIAL_CLASSIFICATION) for col in mapping.values()}
    await conn.execute(
        "DELETE FROM object_type_property WHERE object_type_urn = $1 AND NOT (property_name = ANY($2::text[]))",
        urn, list(per_column),
    )
    for column, level in per_column.items():
        await upsert_property_classification(conn, urn, column, level)
    rollup = most_restrictive(*(Classification(v) for v in per_column.values())).value if per_column else INITIAL_CLASSIFICATION
    await conn.execute("UPDATE object_type SET classification = $2 WHERE urn = $1", urn, rollup)


async def get_property_classifications(pool: asyncpg.Pool, object_type_urn: str) -> dict[str, str]:
    await _see_epoch(pool, _tenant_of_urn(object_type_urn))
    cache_key = definition_cache.property_classifications_key(object_type_urn)
    if definition_cache.has(cache_key):
        return definition_cache.get(cache_key) or {}
    rows = await pool.fetch(
        "SELECT property_name, classification FROM object_type_property WHERE object_type_urn = $1", object_type_urn
    )
    parsed = {row["property_name"]: row["classification"] for row in rows}
    definition_cache.put(cache_key, parsed)
    return parsed


async def list_object_types(pool: asyncpg.Pool, tenant_id: str) -> list[dict]:
    """List all ObjectTypes for a tenant."""
    await _see_epoch(pool, tenant_id)
    cache_key = definition_cache.object_type_list_key(tenant_id)
    if definition_cache.has(cache_key):
        return definition_cache.get(cache_key) or []
    rows = await pool.fetch("SELECT * FROM object_type WHERE tenant_id = $1 ORDER BY name", tenant_id)
    parsed = [_parse_object_type_row(row) for row in rows]
    definition_cache.put(cache_key, parsed)
    return parsed


async def _incoming_references(conn: asyncpg.Connection, urn: str) -> list[str]:
    """Definitions that would dangle if this ObjectType disappeared."""
    tenant_id, name = tenant_of(urn), local_name(urn)
    refs: list[str] = []
    for row in await conn.fetch(
        """
        SELECT name FROM relation_type
        WHERE source_object_type_urn = $1 OR target_object_type_urn = $1 OR mid_object_type_urn = $1
        ORDER BY name
        """,
        urn,
    ):
        refs.append(f"RelationType {row['name']}")
    for row in await conn.fetch(
        "SELECT name FROM action_type WHERE tenant_id = $1 AND target_object_type = $2 ORDER BY name",
        tenant_id, name,
    ):
        refs.append(f"ActionType {row['name']}")
    for row in await conn.fetch("SELECT name FROM object_set WHERE object_type_urn = $1 ORDER BY name", urn):
        refs.append(f"ObjectSet {row['name']}")
    for row in await conn.fetch(
        "SELECT name FROM object_type_group WHERE tenant_id = $1 AND object_types ? $2 ORDER BY name",
        tenant_id, name,
    ):
        refs.append(f"ObjectTypeGroup {row['name']}")
    for row in await conn.fetch(
        "SELECT name FROM interface_type WHERE tenant_id = $1 AND link_constraints @> $2::jsonb ORDER BY name",
        tenant_id, json.dumps([{"target_kind": "object_type", "target": name}]),
    ):
        refs.append(f"Interface {row['name']} (link constraint)")
    return refs


@governed
async def delete_object_type(pool: asyncpg.Pool, urn: str) -> None:
    """Delete an ObjectType that never left version 1 and nothing references."""
    definition_cache.invalidate_object_type(urn=urn)
    async with pool.acquire() as conn, conn.transaction():
        row = await conn.fetchrow(
            "SELECT lifecycle_status FROM object_type WHERE urn = $1 FOR UPDATE", urn
        )
        if row is None:
            raise UnknownReference(f"unknown ObjectType: {urn}")
        # Version 1 is the creation snapshot; anything beyond it means the
        # type entered governance (a proposal or a publish).
        version_count = await conn.fetchval(
            "SELECT COUNT(*) FROM object_type_version WHERE object_type_urn = $1 AND version > 1", urn
        )
        if version_count:
            if (row["lifecycle_status"] or "experimental") in NON_DELETABLE_OBJECT_TYPE_STATUSES:
                raise StateConflict(
                    "cannot delete an active ObjectType — set lifecycle_status to deprecated "
                    "(or experimental) first"
                )
            raise StateConflict(
                f"refusing to delete {urn}: {version_count} object_type_version row(s) already exist"
            )
        branch_count = await conn.fetchval(
            "SELECT COUNT(*) FROM ontology_branch WHERE object_type_urn = $1", urn
        )
        if branch_count:
            raise StateConflict(f"refusing to delete {urn}: {branch_count} ontology_branch row(s) already exist")
        refs = await _incoming_references(conn, urn)
        if refs:
            raise StateConflict(f"refusing to delete {urn}: still referenced by {', '.join(refs)}")
        await conn.execute("DELETE FROM object_type_version WHERE object_type_urn = $1", urn)
        await conn.execute("DELETE FROM object_type_property WHERE object_type_urn = $1", urn)
        await conn.execute("DELETE FROM instance_marking WHERE object_type_urn = $1", urn)
        result = await conn.execute("DELETE FROM object_type WHERE urn = $1", urn)
        if result == "DELETE 0":
            raise UnknownReference(f"unknown ObjectType: {urn}")
