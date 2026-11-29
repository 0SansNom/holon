"""RelationType registry — link definitions across foreign keys, join datasets, and object-backed links."""
from __future__ import annotations

import json
from typing import Optional

import asyncpg

from .governance import ontology_write_lock
from .lifecycle import normalize_deprecation_metadata
from .object_types import get_object_type, resolve_object_type_urn
from .relation_type_validate import (  # noqa: F401
    VALID_CARDINALITIES,
    VALID_STORAGE_KINDS,
    _local_accessor,
    _normalize_side_metadata,
    _normalize_type_classes,
    _parse_jsonb,
    _row_to_dict,
    _validate_storage,
)
from .urns import relation_type_urn, validate_definition_name


# Endpoint statuses ride along so `effective_lifecycle_status` is computed
# on every read instead of being cascaded into the stored status.
_SELECT = """
    SELECT rt.*,
           s.lifecycle_status AS _source_status,
           t.lifecycle_status AS _target_status,
           m.lifecycle_status AS _mid_status
    FROM relation_type rt
    LEFT JOIN object_type s ON s.urn = rt.source_object_type_urn
    LEFT JOIN object_type t ON t.urn = rt.target_object_type_urn
    LEFT JOIN object_type m ON m.urn = rt.mid_object_type_urn
"""


async def resolve_relation_type_urn(pool, tenant_id: str, name: str) -> Optional[str]:
    return await pool.fetchval(
        "SELECT urn FROM relation_type WHERE tenant_id = $1 AND name = $2", tenant_id, name
    )


async def get_relation_type_by_name(pool, tenant_id: str, name: str) -> dict | None:
    urn = await resolve_relation_type_urn(pool, tenant_id, name)
    return await get_relation_type(pool, urn) if urn else None


async def get_relation_type(pool: asyncpg.Pool, urn: str) -> dict | None:
    row = await pool.fetchrow(f"{_SELECT} WHERE rt.urn = $1", urn)
    return _row_to_dict(row) if row else None

async def list_relation_types(pool: asyncpg.Pool, tenant_id: str) -> list[dict]:
    rows = await pool.fetch(f"{_SELECT} WHERE rt.tenant_id = $1 ORDER BY rt.name", tenant_id)
    return [_row_to_dict(row) for row in rows]

async def list_relation_types_for_join_dataset(
    pool: asyncpg.Pool, tenant_id: str, join_dataset_urn: str
) -> list[dict]:
    """RelationTypes whose M:N bridge is this dataset — used at catalog ingest."""
    rows = await pool.fetch(
        f"{_SELECT} WHERE rt.tenant_id = $1 AND rt.join_dataset_urn = $2 ORDER BY rt.name",
        tenant_id,
        join_dataset_urn,
    )
    return [_row_to_dict(row) for row in rows]

async def list_join_dataset_relation_types(pool: asyncpg.Pool) -> list[dict]:
    """Every join_dataset RelationType — used to backfill `relation_link` after migrate."""
    rows = await pool.fetch(
        f"{_SELECT} WHERE rt.storage_kind = 'join_dataset' ORDER BY rt.tenant_id, rt.name"
    )
    return [_row_to_dict(row) for row in rows]

def _require_property(object_type: dict, prop: Optional[str], *, role: str) -> None:
    if prop and prop not in (object_type.get("property_mapping") or {}):
        raise ValueError(
            f"{role} {prop!r} is not a property of ObjectType {object_type['name']!r} "
            f"(known: {sorted(object_type.get('property_mapping') or {})})"
        )


def _validate_endpoint_properties(
    *,
    storage_kind: str,
    source: dict,
    source_property: Optional[str],
    mid: Optional[dict],
    mid_source_property: Optional[str],
    mid_target_property: Optional[str],
) -> None:
    if storage_kind == "foreign_key":
        _require_property(source, source_property, role="source_property")
    elif storage_kind == "object_backed" and mid is not None:
        _require_property(mid, mid_source_property, role="mid_source_property")
        _require_property(mid, mid_target_property, role="mid_target_property")


async def _has_links(pool: asyncpg.Pool, tenant_id: str, urn: str) -> bool:
    return bool(await pool.fetchval(
        """
        SELECT EXISTS (SELECT 1 FROM relation_link WHERE tenant_id = $1 AND relation_urn = $2)
            OR EXISTS (SELECT 1 FROM relation_link_overlay WHERE tenant_id = $1 AND relation_urn = $2)
        """,
        tenant_id, urn,
    ))


async def _binding_object_types(pool: asyncpg.Pool, tenant_id: str, relation_name: str) -> list[str]:
    """ObjectTypes whose interface link bindings point at this relation."""
    from .object_types import list_object_types

    names = []
    for ot in await list_object_types(pool, tenant_id):
        for bindings in (ot.get("link_constraint_bindings") or {}).values():
            if isinstance(bindings, dict) and relation_name in bindings.values():
                names.append(ot["name"])
                break
    return names


async def create_relation_type(
    pool: asyncpg.Pool,
    *,
    tenant_id: str,
    workspace_id: str,
    name: str,
    source_object_type: str,
    target_object_type: str,
    source_property: str,
    target_property: str,
    cardinality: str,
    storage_kind: str = "foreign_key",
    join_dataset_urn: Optional[str] = None,
    join_source_column: Optional[str] = None,
    join_target_column: Optional[str] = None,
    mid_object_type: Optional[str] = None,
    mid_source_property: Optional[str] = None,
    mid_target_property: Optional[str] = None,
    source_display_name: str = "",
    source_plural_display_name: str = "",
    source_api_name: Optional[str] = None,
    source_visibility: str = "normal",
    target_display_name: str = "",
    target_plural_display_name: str = "",
    target_api_name: Optional[str] = None,
    target_visibility: str = "normal",
    lifecycle_status: str = "experimental",
    type_classes: Optional[list[str]] = None,
    project_urn: Optional[str] = None,
    deprecation_reason: Optional[str] = None,
    deprecation_deadline=None,
    replacement_urn: Optional[str] = None,
) -> dict:
    async with ontology_write_lock(pool, tenant_id):
        return await _create_relation_type_unlocked(pool, **{k: v for k, v in locals().items() if k != "pool"})


async def _create_relation_type_unlocked(
    pool: asyncpg.Pool,
    *,
    tenant_id: str,
    workspace_id: str,
    name: str,
    source_object_type: str,
    target_object_type: str,
    source_property: str,
    target_property: str,
    cardinality: str,
    storage_kind: str = "foreign_key",
    join_dataset_urn: Optional[str] = None,
    join_source_column: Optional[str] = None,
    join_target_column: Optional[str] = None,
    mid_object_type: Optional[str] = None,
    mid_source_property: Optional[str] = None,
    mid_target_property: Optional[str] = None,
    source_display_name: str = "",
    source_plural_display_name: str = "",
    source_api_name: Optional[str] = None,
    source_visibility: str = "normal",
    target_display_name: str = "",
    target_plural_display_name: str = "",
    target_api_name: Optional[str] = None,
    target_visibility: str = "normal",
    lifecycle_status: str = "experimental",
    type_classes: Optional[list[str]] = None,
    project_urn: Optional[str] = None,
    deprecation_reason: Optional[str] = None,
    deprecation_deadline=None,
    replacement_urn: Optional[str] = None,
) -> dict:
    if cardinality not in VALID_CARDINALITIES:
        raise ValueError(f"invalid cardinality: {cardinality!r} (must be one of {sorted(VALID_CARDINALITIES)})")
    if not target_property:
        raise ValueError("target_property is required — the reverse-direction accessor name")
    dep = normalize_deprecation_metadata(
        lifecycle_status,
        deprecation_reason=deprecation_reason,
        deprecation_deadline=deprecation_deadline,
        replacement_urn=replacement_urn,
    )

    validate_definition_name(name, kind="RelationType")
    if await resolve_relation_type_urn(pool, tenant_id, name) is not None:
        raise ValueError(f"a RelationType named {name!r} already exists")

    source_urn = await resolve_object_type_urn(pool, tenant_id, source_object_type)
    source_ot = await get_object_type(pool, source_urn) if source_urn else None
    if source_ot is None:
        raise ValueError(f"source_object_type does not exist: {source_object_type}")

    target_urn = await resolve_object_type_urn(pool, tenant_id, target_object_type)
    if target_urn is None:
        raise ValueError(f"target_object_type does not exist: {target_object_type}")

    mid_urn = None
    mid_ot = None
    if mid_object_type:
        mid_urn = await resolve_object_type_urn(pool, tenant_id, mid_object_type)
        mid_ot = await get_object_type(pool, mid_urn) if mid_urn else None
        if mid_ot is None:
            raise ValueError(f"mid_object_type does not exist: {mid_object_type}")

    _validate_storage(
        storage_kind=storage_kind,
        cardinality=cardinality,
        source_property=source_property or "",
        join_dataset_urn=join_dataset_urn,
        join_source_column=join_source_column,
        join_target_column=join_target_column,
        mid_object_type_urn=mid_urn,
        mid_source_property=mid_source_property,
        mid_target_property=mid_target_property,
    )

    _validate_endpoint_properties(
        storage_kind=storage_kind,
        source=source_ot,
        source_property=source_property,
        mid=mid_ot,
        mid_source_property=mid_source_property,
        mid_target_property=mid_target_property,
    )

    # FK storage still needs a non-empty source_property; join/object_backed
    # may use a placeholder when the join is not property-on-source.
    effective_source_property = source_property or (
        join_source_column if storage_kind == "join_dataset" else mid_source_property or "_"
    )

    src_disp, src_plural, src_api, src_vis = _normalize_side_metadata(
        display_name=source_display_name,
        plural_display_name=source_plural_display_name,
        api_name=source_api_name if source_api_name is not None else _local_accessor(name),
        visibility=source_visibility,
        side="source",
    )
    tgt_disp, tgt_plural, tgt_api, tgt_vis = _normalize_side_metadata(
        display_name=target_display_name,
        plural_display_name=target_plural_display_name,
        api_name=target_api_name if target_api_name is not None else target_property,
        visibility=target_visibility,
        side="target",
    )
    classes = _normalize_type_classes(type_classes)

    urn = relation_type_urn(tenant_id, workspace_id, name)
    await pool.execute(
        """
        INSERT INTO relation_type (
            urn, tenant_id, name, source_object_type_urn, target_object_type_urn,
            source_property, target_property, cardinality, storage_kind,
            join_dataset_urn, join_source_column, join_target_column,
            mid_object_type_urn, mid_source_property, mid_target_property,
            source_display_name, source_plural_display_name, source_api_name, source_visibility,
            target_display_name, target_plural_display_name, target_api_name, target_visibility,
            lifecycle_status, type_classes, project_urn,
            deprecation_reason, deprecation_deadline, replacement_urn
        )
        VALUES (
            $1, $2, $3, $4, $5, $6, $7, $8, $9, $10, $11, $12, $13, $14, $15,
            $16, $17, $18, $19, $20, $21, $22, $23, $24, $25::jsonb, $26,
            $27, $28, $29
        )
        """,
        urn,
        tenant_id,
        name,
        source_urn,
        target_urn,
        effective_source_property,
        target_property,
        cardinality,
        storage_kind,
        join_dataset_urn,
        join_source_column,
        join_target_column,
        mid_urn,
        mid_source_property,
        mid_target_property,
        src_disp,
        src_plural,
        src_api,
        src_vis,
        tgt_disp,
        tgt_plural,
        tgt_api,
        tgt_vis,
        dep["lifecycle_status"],
        json.dumps(classes),
        project_urn.strip() if isinstance(project_urn, str) and project_urn.strip() else None,
        dep["deprecation_reason"],
        dep["deprecation_deadline"],
        dep["replacement_urn"],
    )
    return await get_relation_type(pool, urn)

async def update_relation_type(
    pool: asyncpg.Pool,
    *,
    tenant_id: str,
    workspace_id: str,
    name: str,
    target_property: Optional[str] = None,
    cardinality: Optional[str] = None,
    storage_kind: Optional[str] = None,
    join_dataset_urn: Optional[str] = None,
    join_source_column: Optional[str] = None,
    join_target_column: Optional[str] = None,
    mid_object_type: Optional[str] = None,
    mid_source_property: Optional[str] = None,
    mid_target_property: Optional[str] = None,
    source_display_name: Optional[str] = None,
    source_plural_display_name: Optional[str] = None,
    source_api_name: Optional[str] = None,
    source_visibility: Optional[str] = None,
    target_display_name: Optional[str] = None,
    target_plural_display_name: Optional[str] = None,
    target_api_name: Optional[str] = None,
    target_visibility: Optional[str] = None,
    lifecycle_status: Optional[str] = None,
    type_classes: Optional[list[str]] = None,
    project_urn: Optional[str] = None,
    clear_project_urn: bool = False,
    deprecation_reason: Optional[str] = None,
    deprecation_deadline=None,
    replacement_urn: Optional[str] = None,
) -> dict:
    """Partial update. Source/target ObjectType and `source_property` are
    structural identity and are not accepted here. Storage wiring can only
    change while no link rows exist, and a cardinality change must keep
    every interface binding on this relation satisfied.
    """
    async with ontology_write_lock(pool, tenant_id):
        return await _update_relation_type_unlocked(pool, **{k: v for k, v in locals().items() if k != "pool"})


async def _update_relation_type_unlocked(
    pool: asyncpg.Pool,
    *,
    tenant_id: str,
    workspace_id: str,
    name: str,
    target_property: Optional[str] = None,
    cardinality: Optional[str] = None,
    storage_kind: Optional[str] = None,
    join_dataset_urn: Optional[str] = None,
    join_source_column: Optional[str] = None,
    join_target_column: Optional[str] = None,
    mid_object_type: Optional[str] = None,
    mid_source_property: Optional[str] = None,
    mid_target_property: Optional[str] = None,
    source_display_name: Optional[str] = None,
    source_plural_display_name: Optional[str] = None,
    source_api_name: Optional[str] = None,
    source_visibility: Optional[str] = None,
    target_display_name: Optional[str] = None,
    target_plural_display_name: Optional[str] = None,
    target_api_name: Optional[str] = None,
    target_visibility: Optional[str] = None,
    lifecycle_status: Optional[str] = None,
    type_classes: Optional[list[str]] = None,
    project_urn: Optional[str] = None,
    clear_project_urn: bool = False,
    deprecation_reason: Optional[str] = None,
    deprecation_deadline=None,
    replacement_urn: Optional[str] = None,
) -> dict:
    urn = await resolve_relation_type_urn(pool, tenant_id, name)
    current = await get_relation_type(pool, urn) if urn else None
    if current is None:
        raise ValueError(f"unknown RelationType: {name!r}")

    new_target_property = current["target_property"] if target_property is None else target_property
    new_cardinality = current["cardinality"] if cardinality is None else cardinality
    new_storage = current.get("storage_kind") or "foreign_key"
    if storage_kind is not None:
        new_storage = storage_kind
    new_join_urn = current.get("join_dataset_urn") if join_dataset_urn is None else join_dataset_urn
    new_join_src = current.get("join_source_column") if join_source_column is None else join_source_column
    new_join_tgt = current.get("join_target_column") if join_target_column is None else join_target_column
    new_mid_src = current.get("mid_source_property") if mid_source_property is None else mid_source_property
    new_mid_tgt = current.get("mid_target_property") if mid_target_property is None else mid_target_property
    new_mid_urn = current.get("mid_object_type_urn")
    if mid_object_type is not None:
        new_mid_urn = await resolve_object_type_urn(pool, tenant_id, mid_object_type)
        if new_mid_urn is None:
            raise ValueError(f"mid_object_type does not exist: {mid_object_type}")
    new_mid_ot = await get_object_type(pool, new_mid_urn) if new_mid_urn else None

    if not new_target_property:
        raise ValueError("target_property is required — the reverse-direction accessor name")
    if new_cardinality not in VALID_CARDINALITIES:
        raise ValueError(f"invalid cardinality: {new_cardinality!r} (must be one of {sorted(VALID_CARDINALITIES)})")

    _validate_storage(
        storage_kind=new_storage,
        cardinality=new_cardinality,
        source_property=current["source_property"] or "",
        join_dataset_urn=new_join_urn,
        join_source_column=new_join_src,
        join_target_column=new_join_tgt,
        mid_object_type_urn=new_mid_urn,
        mid_source_property=new_mid_src,
        mid_target_property=new_mid_tgt,
        # Legacy rows predating the rule stay editable (e.g. to deprecate
        # them); only a change to cardinality/storage must comply.
        enforce_fk_cardinality=(
            new_cardinality != current["cardinality"]
            or new_storage != (current.get("storage_kind") or "foreign_key")
        ),
    )
    if new_storage == "object_backed":
        _validate_endpoint_properties(
            storage_kind=new_storage,
            source={},
            source_property=None,
            mid=new_mid_ot,
            mid_source_property=new_mid_src,
            mid_target_property=new_mid_tgt,
        )

    wiring_changed = (
        new_storage != (current.get("storage_kind") or "foreign_key")
        or new_join_urn != current.get("join_dataset_urn")
        or new_join_src != current.get("join_source_column")
        or new_join_tgt != current.get("join_target_column")
        or new_mid_urn != current.get("mid_object_type_urn")
        or new_mid_src != current.get("mid_source_property")
        or new_mid_tgt != current.get("mid_target_property")
    )
    if wiring_changed and await _has_links(pool, tenant_id, urn):
        raise ValueError(
            f"cannot change the storage of RelationType {name!r} while it has links — "
            f"existing link rows were written for the current storage"
        )
    if new_cardinality != current["cardinality"]:
        from .publishing_validate_implements import revalidate_relation_bindings

        await revalidate_relation_bindings(
            pool, tenant_id=tenant_id, relation_name=name,
            relation_override={**current, "cardinality": new_cardinality},
        )

    src_disp, src_plural, src_api, src_vis = _normalize_side_metadata(
        display_name=current.get("source_display_name") or "" if source_display_name is None else source_display_name,
        plural_display_name=(
            current.get("source_plural_display_name") or ""
            if source_plural_display_name is None
            else source_plural_display_name
        ),
        api_name=(
            (current.get("source_api_name") or _local_accessor(name))
            if source_api_name is None
            else source_api_name
        ),
        visibility=(current.get("source_visibility") or "normal") if source_visibility is None else source_visibility,
        side="source",
    )
    tgt_disp, tgt_plural, tgt_api, tgt_vis = _normalize_side_metadata(
        display_name=current.get("target_display_name") or "" if target_display_name is None else target_display_name,
        plural_display_name=(
            current.get("target_plural_display_name") or ""
            if target_plural_display_name is None
            else target_plural_display_name
        ),
        api_name=(
            (current.get("target_api_name") or current["target_property"])
            if target_api_name is None
            else target_api_name
        ),
        visibility=(current.get("target_visibility") or "normal") if target_visibility is None else target_visibility,
        side="target",
    )
    new_status = current.get("lifecycle_status") or "experimental"
    if lifecycle_status is not None:
        new_status = lifecycle_status
    new_dep_reason = (
        current.get("deprecation_reason") if deprecation_reason is None else deprecation_reason
    )
    new_dep_deadline = (
        current.get("deprecation_deadline") if deprecation_deadline is None else deprecation_deadline
    )
    new_replacement = current.get("replacement_urn") if replacement_urn is None else replacement_urn
    dep = normalize_deprecation_metadata(
        new_status,
        deprecation_reason=new_dep_reason,
        deprecation_deadline=new_dep_deadline,
        replacement_urn=new_replacement,
    )
    classes = (
        list(current.get("type_classes") or [])
        if type_classes is None
        else _normalize_type_classes(type_classes)
    )
    if clear_project_urn:
        new_project_urn = None
    elif project_urn is not None:
        new_project_urn = project_urn.strip() or None
    else:
        new_project_urn = current.get("project_urn")

    await pool.execute(
        """
        UPDATE relation_type SET
            target_property = $1, cardinality = $2, storage_kind = $3,
            join_dataset_urn = $4, join_source_column = $5, join_target_column = $6,
            mid_object_type_urn = $7, mid_source_property = $8, mid_target_property = $9,
            source_display_name = $10, source_plural_display_name = $11,
            source_api_name = $12, source_visibility = $13,
            target_display_name = $14, target_plural_display_name = $15,
            target_api_name = $16, target_visibility = $17,
            lifecycle_status = $18, type_classes = $19::jsonb, project_urn = $20,
            deprecation_reason = $21, deprecation_deadline = $22, replacement_urn = $23
        WHERE urn = $24
        """,
        new_target_property,
        new_cardinality,
        new_storage,
        new_join_urn,
        new_join_src,
        new_join_tgt,
        new_mid_urn,
        new_mid_src,
        new_mid_tgt,
        src_disp,
        src_plural,
        src_api,
        src_vis,
        tgt_disp,
        tgt_plural,
        tgt_api,
        tgt_vis,
        dep["lifecycle_status"],
        json.dumps(classes),
        new_project_urn,
        dep["deprecation_reason"],
        dep["deprecation_deadline"],
        dep["replacement_urn"],
        urn,
    )
    return await get_relation_type(pool, urn)

async def delete_relation_type(
    pool: asyncpg.Pool,
    *,
    tenant_id: str,
    workspace_id: str,
    name: str,
) -> None:
    async with ontology_write_lock(pool, tenant_id):
        await _delete_relation_type_unlocked(pool, tenant_id=tenant_id, workspace_id=workspace_id, name=name)


async def _delete_relation_type_unlocked(pool: asyncpg.Pool, *, tenant_id: str, workspace_id: str, name: str) -> None:
    urn = await resolve_relation_type_urn(pool, tenant_id, name)
    current = await get_relation_type(pool, urn) if urn else None
    if current is None:
        raise ValueError(f"unknown RelationType: {name!r}")
    if (current.get("lifecycle_status") or "experimental") == "active":
        raise ValueError(
            "cannot delete an active RelationType — set lifecycle_status to deprecated (or experimental) first"
        )
    binders = await _binding_object_types(pool, tenant_id, name)
    if binders:
        raise ValueError(
            f"cannot delete RelationType {name!r}: interface link bindings on {binders} still use it"
        )
    async with pool.acquire() as conn, conn.transaction():
        await conn.execute(
            "DELETE FROM relation_link WHERE tenant_id = $1 AND relation_urn = $2",
            tenant_id,
            urn,
        )
        await conn.execute(
            "DELETE FROM relation_link_overlay WHERE tenant_id = $1 AND relation_urn = $2",
            tenant_id,
            urn,
        )
        await conn.execute(
            "DELETE FROM relation_link_sync WHERE tenant_id = $1 AND relation_urn = $2",
            tenant_id,
            urn,
        )
        await conn.execute("DELETE FROM relation_type WHERE urn = $1", urn)
