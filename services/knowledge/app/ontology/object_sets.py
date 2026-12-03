"""Object Sets — filtered collections of object instances (Object Sets).

Knowledge-owned ontology artefact (not Experience Collections). Evaluation
always goes through `_resolve_many` + PDP so markings/classification apply.
"""

from __future__ import annotations

import json
from typing import Any, Optional

import asyncpg

from .errors import AlreadyExists, InvalidDefinition, NotFound, UnknownReference
from .lifecycle import REGISTRY_LIFECYCLE_STATUSES
from .object_types import get_object_type, resolve_object_type_urn
from .properties import resolve_property_value
from .urns import validate_definition_name
from .governance import governed

VALID_OPS = frozenset({"eq", "neq", "in", "gt", "gte", "lt", "lte", "contains"})
VALID_LIFECYCLE = REGISTRY_LIFECYCLE_STATUSES
VALID_VISIBILITY = frozenset({"prominent", "normal", "hidden"})


def object_set_urn(tenant_id: str, workspace_id: str, name: str) -> str:
    from holon_common import build_urn

    return build_urn(tenant_id, workspace_id, "object-set", name)


def _parse_row(row: asyncpg.Record) -> dict:
    result = dict(row)
    if isinstance(result.get("definition"), str):
        result["definition"] = json.loads(result["definition"])
    return result


def _split_struct_path(prop: str) -> tuple[str, str] | None:
    """Return (top, field) for one-level ``address.city`` paths; else None."""
    if "." not in prop:
        return None
    top, field = prop.split(".", 1)
    if not top or not field or "." in field:
        raise InvalidDefinition(
            f"predicate property {prop!r} must be a top-level property or one-level struct path (property.field)"
        )
    return top, field


def _resolve_predicate_value(instance: dict, prop: str, property_mapping: dict) -> Any:
    path = _split_struct_path(prop) if "." in prop else None
    if path is not None:
        top, field = path
        container = resolve_property_value(instance, top, property_mapping)
        if isinstance(container, dict):
            return container.get(field)
        return None
    return resolve_property_value(instance, prop, property_mapping)


def _predicate_group(definition: dict) -> tuple[str, list]:
    if not isinstance(definition, dict):
        raise InvalidDefinition("definition must be an object")
    has_all = "all" in definition
    has_any = "any" in definition
    if has_all == has_any:
        raise InvalidDefinition("definition must have exactly one of 'all' or 'any'")
    key = "all" if has_all else "any"
    predicates = definition[key]
    if not isinstance(predicates, list):
        raise InvalidDefinition(f"definition.{key} must be a list")
    return key, predicates


def validate_definition(
    definition: dict,
    property_mapping: dict,
    property_types: dict | None = None,
) -> None:
    _key, predicates = _predicate_group(definition)
    for pred in predicates:
        if not isinstance(pred, dict):
            raise InvalidDefinition("each predicate must be an object")
        prop = pred.get("property")
        op = pred.get("op")
        if not prop or not isinstance(prop, str):
            raise InvalidDefinition(f"predicate property {prop!r} must be a key in the ObjectType property_mapping")
        path = _split_struct_path(prop) if "." in prop else None
        if path is not None:
            top, field = path
            if top not in property_mapping:
                raise InvalidDefinition(f"predicate property {prop!r} must be a key in the ObjectType property_mapping")
            if property_types is not None:
                rule = property_types.get(top) or {}
                if rule.get("kind") != "struct":
                    raise InvalidDefinition(f"predicate property {prop!r}: {top!r} is not a struct-typed property")
                fields = rule.get("properties") or {}
                if field not in fields:
                    raise UnknownReference(f"predicate property {prop!r}: unknown struct field {field!r}")
        elif prop not in property_mapping:
            raise InvalidDefinition(f"predicate property {prop!r} must be a key in the ObjectType property_mapping")
        if op not in VALID_OPS:
            raise InvalidDefinition(f"invalid predicate op {op!r} (must be one of {sorted(VALID_OPS)})")
        if "value" not in pred:
            raise InvalidDefinition("predicate.value is required")
        if op == "in" and not isinstance(pred["value"], list):
            raise InvalidDefinition("op 'in' requires value to be a list")


def _predicate_matches(instance: dict, pred: dict, property_mapping: dict) -> bool:
    prop = pred["property"]
    op = pred["op"]
    expected = pred["value"]
    actual = _resolve_predicate_value(instance, prop, property_mapping)
    if op == "eq":
        return actual == expected
    if op == "neq":
        return actual != expected
    if op == "in":
        return actual in expected
    if op == "gt":
        return actual is not None and actual > expected
    if op == "gte":
        return actual is not None and actual >= expected
    if op == "lt":
        return actual is not None and actual < expected
    if op == "lte":
        return actual is not None and actual <= expected
    if op == "contains":
        return actual is not None and expected in str(actual)
    return False


def matches_predicates(instance: dict, definition: dict, property_mapping: dict) -> bool:
    """Evaluate ``all`` (every predicate) or ``any`` (one predicate).

    Predicate properties may be top-level (``status``) or one-level struct
    paths (``address.city``).
    """
    key = "any" if "any" in definition and "all" not in definition else "all"
    predicates = definition.get(key) or []
    if key == "any":
        return any(_predicate_matches(instance, pred, property_mapping) for pred in predicates)
    return all(_predicate_matches(instance, pred, property_mapping) for pred in predicates)


@governed
async def create_object_set(
    pool: asyncpg.Pool,
    *,
    tenant_id: str,
    workspace_id: str,
    name: str,
    object_type: str,
    definition: dict,
    display_name: str = "",
    description: str = "",
    lifecycle_status: str = "experimental",
    visibility: str = "normal",
) -> dict:
    validate_definition_name(name, kind="ObjectSet")
    if lifecycle_status not in VALID_LIFECYCLE:
        raise InvalidDefinition(f"invalid lifecycle_status: {lifecycle_status!r}")
    if visibility not in VALID_VISIBILITY:
        raise InvalidDefinition(f"invalid visibility: {visibility!r}")
    ot_urn = await resolve_object_type_urn(pool, tenant_id, object_type)
    ot = await get_object_type(pool, ot_urn) if ot_urn else None
    if ot is None:
        raise UnknownReference(f"unknown ObjectType: {object_type}")
    validate_definition(definition, ot["property_mapping"], ot.get("property_types"))
    urn = object_set_urn(tenant_id, workspace_id, name)
    try:
        await pool.execute(
            """
            INSERT INTO object_set (
                urn, tenant_id, workspace_id, name, display_name, description,
                object_type_urn, definition, lifecycle_status, visibility
            ) VALUES ($1, $2, $3, $4, $5, $6, $7, $8::jsonb, $9, $10)
            """,
            urn,
            tenant_id,
            workspace_id,
            name,
            display_name or name,
            description,
            ot_urn,
            json.dumps(definition),
            lifecycle_status,
            visibility,
        )
    except asyncpg.UniqueViolationError as exc:
        raise AlreadyExists(f"object set already exists: {name}") from exc
    return await get_object_set(pool, urn)  # type: ignore[return-value]


@governed
async def update_object_set(
    pool: asyncpg.Pool,
    *,
    tenant_id: str,
    workspace_id: str,
    name: str,
    definition: Optional[dict] = None,
    display_name: Optional[str] = None,
    description: Optional[str] = None,
    lifecycle_status: Optional[str] = None,
    visibility: Optional[str] = None,
) -> dict:
    current = await get_object_set_by_name(pool, tenant_id, name)
    if current is None:
        raise NotFound(f"unknown object set: {name}")
    urn = current["urn"]
    ot = await get_object_type(pool, current["object_type_urn"])
    if ot is None:
        raise InvalidDefinition("backing ObjectType no longer exists")
    new_def = definition if definition is not None else current["definition"]
    validate_definition(new_def, ot["property_mapping"], ot.get("property_types"))
    new_lifecycle = lifecycle_status if lifecycle_status is not None else current["lifecycle_status"]
    new_visibility = visibility if visibility is not None else current["visibility"]
    if new_lifecycle not in VALID_LIFECYCLE:
        raise InvalidDefinition(f"invalid lifecycle_status: {new_lifecycle!r}")
    if new_visibility not in VALID_VISIBILITY:
        raise InvalidDefinition(f"invalid visibility: {new_visibility!r}")
    await pool.execute(
        """
        UPDATE object_set SET
            definition = $1::jsonb,
            display_name = $2,
            description = $3,
            lifecycle_status = $4,
            visibility = $5
        WHERE urn = $6
        """,
        json.dumps(new_def),
        display_name if display_name is not None else current["display_name"],
        description if description is not None else current["description"],
        new_lifecycle,
        new_visibility,
        urn,
    )
    return await get_object_set(pool, urn)  # type: ignore[return-value]


async def get_object_set_by_name(pool, tenant_id: str, name: str) -> Optional[dict]:
    """Object set names are unique per tenant; the URN records the workspace
    the set was created in."""
    row = await pool.fetchrow("SELECT * FROM object_set WHERE tenant_id = $1 AND name = $2", tenant_id, name)
    return _parse_row(row) if row else None


async def get_object_set(pool: asyncpg.Pool, urn: str) -> Optional[dict]:
    row = await pool.fetchrow("SELECT * FROM object_set WHERE urn = $1", urn)
    return _parse_row(row) if row else None


async def list_object_sets(pool: asyncpg.Pool, tenant_id: str) -> list[dict]:
    rows = await pool.fetch(
        "SELECT * FROM object_set WHERE tenant_id = $1 ORDER BY name", tenant_id
    )
    return [_parse_row(r) for r in rows]
