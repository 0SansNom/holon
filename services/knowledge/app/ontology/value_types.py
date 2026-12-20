"""Value Type registry — reusable primitive and constrained semantic data types."""
from __future__ import annotations

import json
import re

import regex
from typing import Any, Optional

import asyncpg
from holon_common import build_urn

from .errors import InvalidDefinition, StateConflict, UnknownReference
from .lifecycle import normalize_deprecation_metadata
from .urns import validate_definition_name
from .events import emits
from .governance import governed
from .value_type_validate import (  # noqa: F401
    BASE_TYPES,
    FORMAT_REGEX_MATCH_MODES,
    LIFECYCLE_STATUSES,
    _ALLOWED_CONSTRAINT_KINDS,
    _FLOAT_LIKE,
    _GEOPOINT_RE,
    _GEOJSON_TYPES,
    _INT_LIKE,
    _NUMERIC,
    _RANGE_APPLICABLE,
    _check_base_type,
    _check_constraint,
    _validate_constraints,
    validate_value,
)


def value_type_urn(tenant_id: str, name: str) -> str:
    """Stable Holon RID — `hl:{tenant}:global:value-type:{name}`."""
    return build_urn(tenant_id, "global", "value-type", name)

def _normalize_api_name(api_name: Optional[str], name: str) -> str:
    cleaned = (api_name or "").strip() or name
    if not re.fullmatch(r"[A-Za-z][A-Za-z0-9_]*", cleaned):
        raise InvalidDefinition(
            f"api_name {cleaned!r} must start with a letter and contain only letters, digits, underscores"
        )
    return cleaned

def _constraints_equal(a: Optional[list], b: Optional[list]) -> bool:
    return json.dumps(a or [], sort_keys=True) == json.dumps(b or [], sort_keys=True)

async def archive_value_type_revision(conn: asyncpg.Connection, row: dict) -> None:
    await conn.execute(
        """
        INSERT INTO value_type_revision (
            tenant_id, name, version, base_type, format_regex, constraints,
            description, api_name, display_name, example_value, lifecycle_status,
            format_regex_match
        ) VALUES ($1, $2, $3, $4, $5, $6::jsonb, $7, $8, $9, $10, $11, $12)
        ON CONFLICT (tenant_id, name, version) DO NOTHING
        """,
        row["tenant_id"],
        row["name"],
        row["version"],
        row["base_type"],
        row.get("format_regex"),
        json.dumps(row.get("constraints") or []),
        row.get("description") or "",
        row.get("api_name") or row["name"],
        row.get("display_name") or "",
        row.get("example_value"),
        row.get("lifecycle_status") or "experimental",
        row.get("format_regex_match") or "full",
    )

async def _fetch_value_type(conn: asyncpg.Connection, tenant_id: str, name: str) -> Optional[dict]:
    row = await conn.fetchrow("SELECT * FROM value_type WHERE tenant_id = $1 AND name = $2", tenant_id, name)
    return _parse_row(row) if row else None

async def _previous_value_type(arguments: dict) -> Optional[dict]:
    return await get_value_type(arguments["pool"], arguments["tenant_id"], arguments["name"])


@governed
@emits("value_types", "created")
async def create_value_type(
    pool: asyncpg.Pool,
    *,
    tenant_id: str,
    name: str,
    base_type: str,
    format_regex: Optional[str] = None,
    constraints: Optional[list[dict]] = None,
    description: str = "",
    api_name: Optional[str] = None,
    display_name: str = "",
    example_value: Optional[str] = None,
    lifecycle_status: str = "experimental",
    format_regex_match: str = "full",
    project_urn: Optional[str] = None,
    deprecation_reason: Optional[str] = None,
    deprecation_deadline=None,
    replacement_urn: Optional[str] = None,
) -> dict:
    validate_definition_name(name, kind="ValueType")
    if base_type not in BASE_TYPES:
        raise UnknownReference(f"unknown base_type: {base_type!r} (expected one of {sorted(BASE_TYPES)})")
    dep = normalize_deprecation_metadata(
        lifecycle_status,
        deprecation_reason=deprecation_reason,
        deprecation_deadline=deprecation_deadline,
        replacement_urn=replacement_urn,
    )
    if format_regex_match not in FORMAT_REGEX_MATCH_MODES:
        raise UnknownReference(f"unknown format_regex_match: {format_regex_match!r} (expected full|substring)")
    if format_regex is not None and base_type != "string":
        raise InvalidDefinition(f"format_regex is only meaningful for base_type='string', not {base_type!r}")
    if format_regex is not None:
        try:
            regex.compile(format_regex)
        except regex.error as exc:
            raise InvalidDefinition(f"format_regex is not a valid regular expression: {exc}") from exc
    constraints = constraints or []
    _validate_constraints(base_type, constraints)
    resolved_api_name = _normalize_api_name(api_name, name)
    scoped_project = project_urn.strip() if isinstance(project_urn, str) and project_urn.strip() else None

    async with pool.acquire() as conn:
        async with conn.transaction():
            await conn.execute(
                """
                INSERT INTO value_type (
                    tenant_id, name, base_type, format_regex, constraints, description,
                    api_name, display_name, example_value, version, lifecycle_status,
                    format_regex_match, project_urn,
                    deprecation_reason, deprecation_deadline, replacement_urn
                ) VALUES ($1, $2, $3, $4, $5::jsonb, $6, $7, $8, $9, 1, $10, $11, $12, $13, $14, $15)
                """,
                tenant_id,
                name,
                base_type,
                format_regex,
                json.dumps(constraints),
                description,
                resolved_api_name,
                display_name or name,
                example_value,
                dep["lifecycle_status"],
                format_regex_match,
                scoped_project,
                dep["deprecation_reason"],
                dep["deprecation_deadline"],
                dep["replacement_urn"],
            )
            created = await _fetch_value_type(conn, tenant_id, name)
            assert created is not None
            await archive_value_type_revision(conn, created)
    return created

@governed
@emits("value_types", "updated", previous=_previous_value_type)
async def update_value_type(
    pool: asyncpg.Pool,
    *,
    tenant_id: str,
    name: str,
    format_regex: Optional[str] = None,
    constraints: Optional[list[dict]] = None,
    description: Optional[str] = None,
    api_name: Optional[str] = None,
    display_name: Optional[str] = None,
    example_value: Optional[str] = None,
    lifecycle_status: Optional[str] = None,
    clear_example_value: bool = False,
    format_regex_match: Optional[str] = None,
    project_urn: Optional[str] = None,
    clear_project_urn: bool = False,
    deprecation_reason: Optional[str] = None,
    deprecation_deadline=None,
    replacement_urn: Optional[str] = None,
) -> dict:
    """Partial update — `base_type` and `name` are deliberately not
    accepted params at all: changing the base type would invalidate
    every value already validated against this Value Type. `None` means
    "leave unchanged".

    Changing constraints/format creates a new version; metadata
    edits do not. Holon bumps `version` and archives the prior snapshot
    when constraint payload, format_regex, or format_regex_match changes.
    """
    current = await get_value_type(pool, tenant_id, name)
    if current is None:
        raise UnknownReference(f"unknown value type: {name!r}")

    # None = leave unchanged; "" = clear (UI/API send empty string to drop a regex).
    if format_regex is None:
        new_format_regex = current["format_regex"]
    elif format_regex == "":
        new_format_regex = None
    else:
        new_format_regex = format_regex
    new_constraints = current["constraints"] if constraints is None else constraints
    new_description = current["description"] if description is None else description
    new_api_name = (
        current.get("api_name") or current["name"]
        if api_name is None
        else _normalize_api_name(api_name, name)
    )
    new_display_name = current.get("display_name") or current["name"] if display_name is None else display_name
    if clear_example_value:
        new_example = None
    elif example_value is None:
        new_example = current.get("example_value")
    else:
        new_example = example_value
    new_lifecycle = current.get("lifecycle_status") or "experimental"
    if lifecycle_status is not None:
        new_lifecycle = lifecycle_status
    new_dep_reason = (
        current.get("deprecation_reason") if deprecation_reason is None else deprecation_reason
    )
    new_dep_deadline = (
        current.get("deprecation_deadline") if deprecation_deadline is None else deprecation_deadline
    )
    new_replacement = current.get("replacement_urn") if replacement_urn is None else replacement_urn
    dep = normalize_deprecation_metadata(
        new_lifecycle,
        deprecation_reason=new_dep_reason,
        deprecation_deadline=new_dep_deadline,
        replacement_urn=new_replacement,
    )
    new_match = current.get("format_regex_match") or "full"
    if format_regex_match is not None:
        if format_regex_match not in FORMAT_REGEX_MATCH_MODES:
            raise UnknownReference(f"unknown format_regex_match: {format_regex_match!r} (expected full|substring)")
        new_match = format_regex_match
    if clear_project_urn:
        new_project_urn: Optional[str] = None
    elif project_urn is not None:
        new_project_urn = project_urn.strip() or None
    else:
        new_project_urn = current.get("project_urn")

    if new_format_regex is not None and current["base_type"] != "string":
        raise InvalidDefinition(f"format_regex is only meaningful for base_type='string', not {current['base_type']!r}")
    if new_format_regex is not None:
        try:
            regex.compile(new_format_regex)
        except regex.error as exc:
            raise InvalidDefinition(f"format_regex is not a valid regular expression: {exc}") from exc
    _validate_constraints(current["base_type"], new_constraints)

    constraint_changed = (
        (new_format_regex != current.get("format_regex"))
        or (new_match != (current.get("format_regex_match") or "full"))
        or not _constraints_equal(new_constraints, current.get("constraints"))
    )
    new_version = int(current.get("version") or 1) + (1 if constraint_changed else 0)

    async with pool.acquire() as conn:
        async with conn.transaction():
            # Ensure the live row's current version is archived before bumping.
            if constraint_changed:
                await archive_value_type_revision(conn, current)
            await conn.execute(
                """
                UPDATE value_type SET
                    format_regex = $1,
                    constraints = $2::jsonb,
                    description = $3,
                    api_name = $4,
                    display_name = $5,
                    example_value = $6,
                    version = $7,
                    lifecycle_status = $8,
                    format_regex_match = $9,
                    project_urn = $10,
                    deprecation_reason = $11,
                    deprecation_deadline = $12,
                    replacement_urn = $13
                WHERE tenant_id = $14 AND name = $15
                """,
                new_format_regex,
                json.dumps(new_constraints),
                new_description,
                new_api_name,
                new_display_name,
                new_example,
                new_version,
                dep["lifecycle_status"],
                new_match,
                new_project_urn,
                dep["deprecation_reason"],
                dep["deprecation_deadline"],
                dep["replacement_urn"],
                tenant_id,
                name,
            )
            updated = await _fetch_value_type(conn, tenant_id, name)
            assert updated is not None
            if constraint_changed:
                await archive_value_type_revision(conn, updated)
    return updated

def _parse_row(row: asyncpg.Record) -> dict:
    result = dict(row)
    if isinstance(result.get("constraints"), str):
        result["constraints"] = json.loads(result["constraints"])
    if not result.get("api_name"):
        result["api_name"] = result["name"]
    if not result.get("display_name"):
        result["display_name"] = result["name"]
    result.setdefault("version", 1)
    result.setdefault("lifecycle_status", "experimental")
    result.setdefault("format_regex_match", "full")
    result["urn"] = value_type_urn(result["tenant_id"], result["name"])
    return result

async def get_value_type(pool: asyncpg.Pool, tenant_id: str, name: str) -> Optional[dict]:
    row = await pool.fetchrow("SELECT * FROM value_type WHERE tenant_id = $1 AND name = $2", tenant_id, name)
    return _parse_row(row) if row else None

async def list_value_types(
    pool: asyncpg.Pool, tenant_id: str, *, include_deprecated: bool = True
) -> list[dict]:
    if include_deprecated:
        rows = await pool.fetch("SELECT * FROM value_type WHERE tenant_id = $1 ORDER BY name", tenant_id)
    else:
        rows = await pool.fetch(
            "SELECT * FROM value_type WHERE tenant_id = $1 AND lifecycle_status <> 'deprecated' ORDER BY name",
            tenant_id,
        )
    return [_parse_row(row) for row in rows]

async def list_value_type_revisions(pool: asyncpg.Pool, tenant_id: str, name: str) -> list[dict]:
    rows = await pool.fetch(
        """
        SELECT * FROM value_type_revision
        WHERE tenant_id = $1 AND name = $2
        ORDER BY version DESC
        """,
        tenant_id,
        name,
    )
    return [_parse_row(row) for row in rows]

async def deprecate_value_type(
    pool: asyncpg.Pool,
    *,
    tenant_id: str,
    name: str,
    deprecation_reason: str,
    deprecation_deadline,
    replacement_urn: Optional[str] = None,
) -> dict:
    return await update_value_type(
        pool,
        tenant_id=tenant_id,
        name=name,
        lifecycle_status="deprecated",
        deprecation_reason=deprecation_reason,
        deprecation_deadline=deprecation_deadline,
        replacement_urn=replacement_urn,
    )

async def get_value_type_revision(
    pool: asyncpg.Pool, tenant_id: str, name: str, version: int
) -> Optional[dict]:
    row = await pool.fetchrow(
        "SELECT * FROM value_type_revision WHERE tenant_id = $1 AND name = $2 AND version = $3",
        tenant_id, name, version,
    )
    return _parse_row(row) if row else None


def _iter_leaves(rule):
    """Yield every value_type / shared_property_type leaf of a property rule."""
    if not isinstance(rule, dict):
        return
    kind = rule.get("kind")
    if kind in ("value_type", "shared_property_type"):
        yield rule
    elif kind == "struct":
        for nested in (rule.get("properties") or {}).values():
            yield from _iter_leaves(nested)
    elif kind == "array":
        yield from _iter_leaves(rule.get("element"))


async def pin_value_type_versions(conn, tenant_id: str, property_types: dict) -> dict:
    """Copy of `property_types` with every leaf pinned (`value_type_version`)
    to the current revision of the Value Type it resolves to.

    A shared-property leaf also stores `shared_property_pin`, the body of
    that Shared Property Type at publish. Later edits of the shared
    property reach this ObjectType only through its next publish.
    """
    def _field(value: Any) -> Any:
        return json.loads(value) if isinstance(value, str) else value

    pinned = json.loads(json.dumps(property_types or {}, default=str))
    versions: dict[str, Optional[int]] = {}

    async def _version_of(value_type_name: Optional[str]) -> Optional[int]:
        if not value_type_name:
            return None
        if value_type_name not in versions:
            versions[value_type_name] = await conn.fetchval(
                "SELECT version FROM value_type WHERE tenant_id = $1 AND name = $2", tenant_id, value_type_name
            )
        return versions[value_type_name]

    async def _pin(rules: dict, within: frozenset) -> None:
        for rule in rules.values():
            for leaf in _iter_leaves(rule):
                await _pin_leaf(leaf, within)

    async def _pin_leaf(leaf: dict, within: frozenset) -> None:
        if leaf["kind"] == "value_type":
            value_type_name = leaf.get("value_type")
        else:
            api_name = leaf.get("shared_property_type")
            row = await conn.fetchrow(
                "SELECT api_name, display_name, value_type, struct_properties, render_hints, "
                "aliases, property_format, visibility FROM shared_property_type "
                "WHERE tenant_id = $1 AND api_name = $2",
                tenant_id, api_name,
            )
            value_type_name = None if row is None else row["value_type"]
            if row is not None:
                pin = {
                    "api_name": row["api_name"],
                    "display_name": row["display_name"],
                    "value_type": row["value_type"],
                    "struct_properties": _field(row["struct_properties"]),
                    "render_hints": _field(row["render_hints"]),
                    "aliases": _field(row["aliases"]),
                    "property_format": _field(row["property_format"]),
                    "visibility": row["visibility"],
                }
                if isinstance(pin["struct_properties"], dict) and api_name not in within:
                    await _pin(pin["struct_properties"], within | {api_name})
                leaf["shared_property_pin"] = pin
        version = await _version_of(value_type_name)
        if version is None:
            leaf.pop("value_type_version", None)
        else:
            leaf["value_type_version"] = version

    await _pin(pinned, frozenset())
    return pinned


async def value_type_usage(pool: asyncpg.Pool, tenant_id: str, name: str) -> list[str]:
    usage: list[str] = []
    for row in await pool.fetch("SELECT name, property_types FROM object_type WHERE tenant_id = $1", tenant_id):
        types = row["property_types"]
        types = json.loads(types) if isinstance(types, str) else (types or {})
        for rule in types.values():
            if any(leaf.get("value_type") == name for leaf in _iter_leaves(rule)):
                usage.append(f"ObjectType {row['name']}")
                break
    for row in await pool.fetch(
        "SELECT api_name FROM shared_property_type WHERE tenant_id = $1 AND value_type = $2", tenant_id, name
    ):
        usage.append(f"SharedPropertyType {row['api_name']}")
    for row in await pool.fetch("SELECT name, property_types FROM interface_type WHERE tenant_id = $1", tenant_id):
        types = row["property_types"]
        types = json.loads(types) if isinstance(types, str) else (types or {})
        if any(isinstance(r, dict) and r.get("value_type") == name for r in types.values()):
            usage.append(f"Interface {row['name']}")
    for row in await pool.fetch("SELECT name, parameters FROM action_type WHERE tenant_id = $1", tenant_id):
        params = row["parameters"]
        params = json.loads(params) if isinstance(params, str) else (params or [])
        if any(isinstance(p, dict) and p.get("value_type") == name for p in params):
            usage.append(f"ActionType {row['name']}")
    return usage


@governed
@emits("value_types", "deleted", previous=_previous_value_type)
async def delete_value_type(pool: asyncpg.Pool, *, tenant_id: str, name: str) -> bool:
    """Hard delete — used for SpiceDB seed compensation; prefer deprecate otherwise."""
    usage = await value_type_usage(pool, tenant_id, name)
    if usage:
        raise StateConflict(f"cannot delete value type {name!r}: still used by {', '.join(usage)}")
    async with pool.acquire() as conn:
        async with conn.transaction():
            await conn.execute(
                "DELETE FROM value_type_revision WHERE tenant_id = $1 AND name = $2",
                tenant_id,
                name,
            )
            result = await conn.execute(
                "DELETE FROM value_type WHERE tenant_id = $1 AND name = $2",
                tenant_id,
                name,
            )
    return result.endswith("1")

