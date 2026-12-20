"""Detach Shared Property Types from ObjectType property_types on delete."""
from __future__ import annotations

from .errors import InvalidDefinition

import json
from typing import Any, Optional

import asyncpg


def _property_types_reference_spt(property_types: Any, api_name: str) -> bool:
    """True if any top-level or nested leaf names this SPT."""
    if not isinstance(property_types, dict):
        return False
    for rule in property_types.values():
        if not isinstance(rule, dict):
            continue
        if rule.get("kind") == "shared_property_type" and rule.get("shared_property_type") == api_name:
            return True
        if rule.get("kind") == "struct":
            for leaf in (rule.get("properties") or {}).values():
                if isinstance(leaf, dict) and leaf.get("kind") == "shared_property_type" and leaf.get("shared_property_type") == api_name:
                    return True
        if rule.get("kind") == "array":
            element = rule.get("element") or {}
            if isinstance(element, dict):
                if element.get("kind") == "shared_property_type" and element.get("shared_property_type") == api_name:
                    return True
                if element.get("kind") == "struct":
                    for leaf in (element.get("properties") or {}).values():
                        if (
                            isinstance(leaf, dict)
                            and leaf.get("kind") == "shared_property_type"
                            and leaf.get("shared_property_type") == api_name
                        ):
                            return True
    return False

_REFERENCE_KEYS = ("kind", "shared_property_type", "shared_property_pin", "value_type_version")
_CONTROL_KEYS = ("editable", "required", "visibility", "render_hints", "type_classes", "lifecycle_status")


def _local_rule_from_spt(spt: dict, *, nested: bool = False, in_struct: bool = False) -> dict:
    """Convert SPT definition into local property type rule. A nested rule
    (array element, struct field) carries no top-level control metadata; a
    struct field cannot itself be a struct."""
    rule: dict[str, Any]
    if isinstance(spt.get("struct_properties"), dict) and spt["struct_properties"]:
        if in_struct:
            raise InvalidDefinition(
                f"shared property type {spt.get('api_name')!r} is struct-typed and cannot be inlined as a nested field"
            )
        rule = {"kind": "struct", "properties": dict(spt["struct_properties"])}
    elif spt.get("value_type"):
        rule = {"kind": "value_type", "value_type": spt["value_type"]}
    else:
        raise InvalidDefinition(f"shared property type {spt.get('api_name')!r} has no value_type or struct_properties")
    if nested:
        return rule
    if spt.get("visibility") and spt["visibility"] != "normal":
        rule["visibility"] = spt["visibility"]
    hints = spt.get("render_hints")
    if isinstance(hints, list) and hints != ["searchable"]:
        rule["render_hints"] = list(hints)
    classes = spt.get("type_classes")
    if isinstance(classes, list) and classes:
        rule["type_classes"] = list(classes)
    return rule


def _inline_reference(reference: dict, spt: dict, *, nested: bool, in_struct: bool) -> dict:
    """The local rule replacing one reference: the shared property's body as
    it was pinned at publish (else its current one), plus every setting the
    reference itself carried, with its Value Type revision kept."""
    body = reference.get("shared_property_pin") if isinstance(reference.get("shared_property_pin"), dict) else spt
    rule = _local_rule_from_spt(body, nested=nested, in_struct=in_struct)
    local = {key: value for key, value in reference.items() if key not in _REFERENCE_KEYS}
    if nested:
        local = {key: value for key, value in local.items() if key not in _CONTROL_KEYS}
    rule.update(local)
    if rule["kind"] == "value_type" and "value_type_version" in reference:
        rule["value_type_version"] = reference["value_type_version"]
    return rule


def _references(rule: Any, api_name: str) -> bool:
    return (
        isinstance(rule, dict)
        and rule.get("kind") == "shared_property_type"
        and rule.get("shared_property_type") == api_name
    )


def _detach_spt_from_rule(
    rule: dict,
    api_name: str,
    spt: dict,
    *,
    leaf_resolver: Optional[dict[str, dict]] = None,
    nested: bool = False,
    in_struct: bool = False,
) -> dict:
    """Rewrite one property_types rule, replacing references to `api_name`."""
    if not isinstance(rule, dict):
        return rule
    if _references(rule, api_name):
        return _inline_reference(rule, (leaf_resolver or {}).get(api_name) or spt, nested=nested, in_struct=in_struct)
    kind = rule.get("kind")
    if kind == "struct":
        properties = rule.get("properties") or {}
        if not isinstance(properties, dict):
            return rule
        return {
            **rule,
            "properties": {
                field_name: _detach_spt_from_rule(
                    leaf, api_name, spt, leaf_resolver=leaf_resolver, nested=True, in_struct=True
                )
                for field_name, leaf in properties.items()
            },
        }
    if kind == "array":
        element = rule.get("element")
        if isinstance(element, dict):
            return {
                **rule,
                "element": _detach_spt_from_rule(element, api_name, spt, leaf_resolver=leaf_resolver, nested=True),
            }
    return rule

def _detach_spt_from_property_types(
    property_types: dict, api_name: str, spt: dict
) -> dict:
    leaf_resolver = {api_name: spt}
    return {
        name: _detach_spt_from_rule(rule, api_name, spt, leaf_resolver=leaf_resolver)
        for name, rule in property_types.items()
    }

def _decoded(raw: Any, default: Any) -> Any:
    if isinstance(raw, str):
        raw = json.loads(raw)
    return raw if raw is not None else default


def _detached_formats(property_types: dict, property_formats: Any, api_name: str, spt: dict) -> dict:
    formats = dict(_decoded(property_formats, {}))
    fmt = spt.get("property_format")
    if isinstance(fmt, dict):
        for prop_name, rule in property_types.items():
            if (
                isinstance(rule, dict)
                and rule.get("kind") == "shared_property_type"
                and rule.get("shared_property_type") == api_name
                and prop_name not in formats
            ):
                formats[prop_name] = fmt
    return formats


async def _apply_detach_to_object_type(
    conn: asyncpg.Connection, *, object_type_urn: str, api_name: str, spt: dict
) -> bool:
    """Republish the live definition with the SPT inlined (new version and
    history row, like any publication) and rewrite every open draft.
    Returns whether the live definition changed."""
    from .object_types import snapshot_live_as_published
    from .publishing import enqueue_published_event

    for draft in await conn.fetch(
        "SELECT version, property_types, property_formats FROM object_type_version "
        "WHERE object_type_urn = $1 AND status = 'draft' FOR UPDATE",
        object_type_urn,
    ):
        draft_types = _decoded(draft["property_types"], {})
        if not _property_types_reference_spt(draft_types, api_name):
            continue
        await conn.execute(
            "UPDATE object_type_version SET property_types = $1::jsonb, property_formats = $2::jsonb "
            "WHERE object_type_urn = $3 AND version = $4",
            json.dumps(_detach_spt_from_property_types(draft_types, api_name, spt)),
            json.dumps(_detached_formats(draft_types, draft["property_formats"], api_name, spt)),
            object_type_urn,
            draft["version"],
        )

    row = await conn.fetchrow(
        "SELECT tenant_id, name, version, property_types, property_formats FROM object_type WHERE urn = $1 FOR UPDATE",
        object_type_urn,
    )
    if row is None:
        return False
    property_types = _decoded(row["property_types"], {})
    if not _property_types_reference_spt(property_types, api_name):
        return False
    version = await conn.fetchval(
        "SELECT GREATEST(COALESCE(MAX(version), 0), $2::int) + 1 FROM object_type_version WHERE object_type_urn = $1",
        object_type_urn,
        row["version"],
    )
    await conn.execute(
        "UPDATE object_type SET property_types = $1::jsonb, property_formats = $2::jsonb, version = $3 WHERE urn = $4",
        json.dumps(_detach_spt_from_property_types(property_types, api_name, spt)),
        json.dumps(_detached_formats(property_types, row["property_formats"], api_name, spt)),
        version,
        object_type_urn,
    )
    await snapshot_live_as_published(conn, object_type_urn)
    await enqueue_published_event(
        conn,
        tenant_id=row["tenant_id"],
        object_type_urn=object_type_urn,
        name=row["name"],
        version=version,
        previous_version=row["version"],
    )
    return True


async def _apply_detach_to_shared_property_type(
    conn: asyncpg.Connection, *, tenant_id: str, holder: str, api_name: str, spt: dict
) -> None:
    """A struct-typed SPT whose field is the deleted SPT keeps the field,
    as the Value Type that SPT wrapped."""
    struct_properties = _decoded(
        await conn.fetchval(
            "SELECT struct_properties FROM shared_property_type WHERE tenant_id = $1 AND api_name = $2 FOR UPDATE",
            tenant_id,
            holder,
        ),
        {},
    )
    rewritten = _detach_spt_from_rule({"kind": "struct", "properties": struct_properties}, api_name, spt, leaf_resolver={api_name: spt})
    await conn.execute(
        "UPDATE shared_property_type SET struct_properties = $1::jsonb WHERE tenant_id = $2 AND api_name = $3",
        json.dumps(rewritten["properties"]),
        tenant_id,
        holder,
    )
