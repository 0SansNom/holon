"""A property, seen whole.

An ObjectType stores its properties across several name-keyed maps
(`property_mapping`, `derived_properties`, `property_types`,
`property_formats`, `conditional_formats`, `interface_property_bindings`,
plus `primary_key`/`title_key`). This module is the one place that knows
they describe the same thing: it assembles the per-property view served
on read and re-keys every map together on rename, so they cannot drift.
"""

from __future__ import annotations

import copy
from typing import Any, Optional

from .errors import AlreadyExists, InvalidDefinition, UnknownReference
from .lifecycle import effective_lifecycle
from .urns import validate_definition_name


def property_view(object_type: dict) -> list[dict]:
    mapping = object_type.get("property_mapping") or {}
    derived = object_type.get("derived_properties") or {}
    types = object_type.get("property_types") or {}
    formats = object_type.get("property_formats") or {}
    conditional = object_type.get("conditional_formats") or {}
    column_classification = object_type.get("column_classification") or {}
    ot_status = object_type.get("lifecycle_status") or "experimental"
    view: list[dict] = []
    for name in [*mapping, *(n for n in derived if n not in mapping)]:
        rule = types.get(name) if isinstance(types.get(name), dict) else None
        own_status = (rule or {}).get("lifecycle_status") or "active"
        column = mapping.get(name)
        view.append({
            "name": name,
            "kind": "mapped" if name in mapping else "derived",
            "column": column,
            "derivation": derived.get(name),
            "type": rule,
            "format": formats.get(name),
            "conditional_formats": conditional.get(name) or [],
            "classification": column_classification.get(column) if column else None,
            "lifecycle_status": own_status,
            "effective_lifecycle_status": effective_lifecycle(own_status, ot_status),
            "is_primary_key": name == (object_type.get("primary_key") or "id"),
            "is_title_key": name == object_type.get("title_key"),
        })
    return view


def _decoded(value: Any) -> Any:
    import json

    return json.loads(value) if isinstance(value, str) else value


def resolve_property_value(instance: dict, name: str, property_mapping: Optional[dict] = None) -> Any:
    """The value of an ontology property on a serving-store row.

    Rows are stored under source columns, so the mapped column wins. The
    API name is the fallback, for derived properties and unmapped names.
    One place for titles, object-set predicates and action criteria.
    """
    if not isinstance(instance, dict):
        return None
    column = (property_mapping or {}).get(name)
    if column and column in instance:
        return instance[column]
    return instance.get(name)


def primary_key_column(definition: dict) -> str:
    """The source column instance ids come from."""
    pk = definition.get("primary_key") or "id"
    return (_decoded(definition.get("property_mapping")) or {}).get(pk, pk)


def compose_renames(existing: dict, old: str, new: str) -> dict:
    """`existing` maps live names to draft names; renaming `old` (a draft
    name) to `new` extends it. Renaming back to the live name cancels it."""
    out = dict(existing or {})
    origin = next((live for live, draft in out.items() if draft == old), old)
    if origin == new:
        out.pop(origin, None)
    else:
        out[origin] = new
    return out


def assert_unique_property_names(property_mapping: dict, derived_properties: dict) -> None:
    clash = sorted(set(property_mapping) & set(derived_properties))
    if clash:
        raise InvalidDefinition(f"properties {clash} are both mapped and derived — a name must have one definition")


def _rename_key(d: Optional[dict], old: str, new: str) -> Optional[dict]:
    if not isinstance(d, dict):
        return d
    return {(new if k == old else k): v for k, v in d.items()}


def _rename_bound_paths(bindings: Any, old: str, new: str) -> Any:
    """`interface_property_bindings[iface][required] = "prop"` or `"prop.field"`."""
    if not isinstance(bindings, dict):
        return bindings
    out: dict = {}
    for iface, per_iface in bindings.items():
        if not isinstance(per_iface, dict):
            out[iface] = per_iface
            continue
        renamed = {}
        for required, path in per_iface.items():
            if isinstance(path, str):
                head, sep, tail = path.partition(".")
                path = f"{new}{sep}{tail}" if head == old else path
            renamed[required] = path
        out[iface] = renamed
    return out


def rename_property_fields(fields: dict, old: str, new: str) -> dict:
    """Every per-property map of an ObjectType definition, re-keyed from
    `old` to `new`, including in-definition references to it."""
    validate_definition_name(new, kind="property")
    mapping = fields.get("property_mapping") or {}
    derived = fields.get("derived_properties") or {}
    if old not in mapping and old not in derived:
        raise UnknownReference(f"unknown property {old!r}")
    if new in mapping or new in derived:
        raise AlreadyExists(f"property {new!r} already exists")
    out = copy.deepcopy(fields)
    for key in ("property_mapping", "derived_properties", "property_types", "property_formats", "conditional_formats"):
        out[key] = _rename_key(out.get(key), old, new)
    for rules in (out.get("conditional_formats") or {}).values():
        for rule in rules if isinstance(rules, list) else []:
            compare_to = rule.get("compareTo") if isinstance(rule, dict) else None
            if isinstance(compare_to, dict) and compare_to.get("property") == old:
                compare_to["property"] = new
    for value in (out.get("derived_properties") or {}).values():
        # `struct_reducer.property` is on this ObjectType; `link_aggregate.property`
        # is on the related one and must not be touched.
        if isinstance(value, dict) and value.get("kind") == "struct_reducer" and value.get("property") == old:
            value["property"] = new
    out["interface_property_bindings"] = _rename_bound_paths(out.get("interface_property_bindings"), old, new)
    if (out.get("primary_key") or "id") == old:
        out["primary_key"] = new
    if out.get("title_key") == old:
        out["title_key"] = new
    return out
