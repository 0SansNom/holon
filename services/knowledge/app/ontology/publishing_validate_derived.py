"""Derived-property structural checks at ObjectType publish time."""
from __future__ import annotations

from typing import Optional

import asyncpg

from .errors import InvalidDefinition, UnknownReference
from .links import walk_link_path
from .object_types import get_object_type


_ALLOWED_AGGREGATES = {"sum", "count", "avg", "min", "max", "collect_list", "collect_set"}
_ALLOWED_STRUCT_REDUCERS = {"first", "last", "latest", "earliest", "max", "min"}
_FIELD_BASED_STRUCT_REDUCERS = {"latest", "earliest", "max", "min"}
_MAX_LINK_AGGREGATE_HOPS = 3

def link_aggregate_path(rule: dict) -> list[str]:
    """Return list of link names along multi-hop path."""
    path = rule.get("path")
    return path if isinstance(path, list) else []

async def _validate_derived_properties(
    pool: asyncpg.Pool, *, derived_properties: dict[str, object], object_type_name: str, tenant_id: str,
    property_types: Optional[dict[str, dict]] = None,
) -> None:
    """Validate derived property definitions, aggregations, and reducers."""
    from .. import function_registry
    from .relation_types import list_relation_types

    property_types = property_types or {}
    relation_types: Optional[list[dict]] = None
    for property_name, value in derived_properties.items():
        if isinstance(value, str):
            plugin = await function_registry.find_active_function_by_name(pool, tenant_id, value)
            if plugin is None:
                raise UnknownReference(
                    f"derived property {property_name!r} names {value!r}, "
                    f"which is not a registered, active Function plugin"
                )
        elif not isinstance(value, dict) or value.get("kind") not in ("link_aggregate", "struct_reducer"):
            raise InvalidDefinition(
                f"derived property {property_name!r} must be either a Function plugin name (string), "
                f"a {{'kind': 'link_aggregate', ...}} object, or a {{'kind': 'struct_reducer', ...}} object"
            )
        elif value["kind"] == "struct_reducer":
            array_property = value.get("property")
            array_rule = property_types.get(array_property) if array_property else None
            if array_rule is None or array_rule.get("kind") != "array":
                raise InvalidDefinition(
                    f"derived property {property_name!r} names {array_property!r}, which isn't an 'array'-kind "
                    f"property_types entry on this ObjectType"
                )
            reducer = value.get("reducer")
            if reducer not in _ALLOWED_STRUCT_REDUCERS:
                raise UnknownReference(
                    f"derived property {property_name!r}: unknown reducer {reducer!r} "
                    f"(expected one of {sorted(_ALLOWED_STRUCT_REDUCERS)})"
                )
            element_rule = array_rule.get("element") or {}
            by = value.get("by")
            if reducer in _FIELD_BASED_STRUCT_REDUCERS:
                if element_rule.get("kind") == "struct":
                    if not by or by not in (element_rule.get("properties") or {}):
                        raise InvalidDefinition(
                            f"derived property {property_name!r}: reducer {reducer!r} on a struct array requires "
                            f"'by' to name one of the struct's own fields"
                        )
                elif by is not None:
                    raise InvalidDefinition(
                        f"derived property {property_name!r}: reducer {reducer!r} on a scalar array must not set "
                        f"'by' — there's nothing to key by, the values are compared directly"
                    )
        else:
            aggregate = value.get("aggregate")
            if aggregate not in _ALLOWED_AGGREGATES:
                raise UnknownReference(
                    f"derived property {property_name!r}: unknown aggregate {aggregate!r} "
                    f"(expected one of {sorted(_ALLOWED_AGGREGATES)})"
                )
            if "collect_limit" in value:
                limit = value["collect_limit"]
                if not isinstance(limit, int) or isinstance(limit, bool) or limit < 1:
                    raise InvalidDefinition(
                        f"derived property {property_name!r}: collect_limit must be a positive integer"
                    )
            path = link_aggregate_path(value)
            if (
                not path
                or len(path) > _MAX_LINK_AGGREGATE_HOPS
                or not all(isinstance(hop, str) and hop for hop in path)
            ):
                raise InvalidDefinition(
                    f"derived property {property_name!r}: link_aggregate requires 'path' "
                    f"(1–{_MAX_LINK_AGGREGATE_HOPS} link names)"
                )
            if relation_types is None:
                relation_types = await list_relation_types(pool, tenant_id)
            walked = walk_link_path(relation_types, object_type_name, path)
            if walked.broken_hop is not None:
                raise UnknownReference(
                    f"derived property {property_name!r} names unknown relation {walked.broken_hop!r} "
                    f"from ObjectType {walked.broken_at!r}"
                )
            related_urn = walked.end_urn
            if aggregate != "count":
                related_property = value.get("property")
                if not related_property:
                    raise InvalidDefinition(f"derived property {property_name!r}: aggregate {aggregate!r} requires a 'property'")
                if related_urn is None:
                    raise UnknownReference(
                        f"derived property {property_name!r}: the link path does not reach an ObjectType"
                    )
                related_definition = await get_object_type(pool, related_urn)
                if related_definition is None or related_property not in related_definition["property_mapping"]:
                    raise UnknownReference(
                        f"derived property {property_name!r}: {related_property!r} is not a mapped property "
                        f"on the related ObjectType"
                    )

