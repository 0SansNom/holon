"""How a link name on an ObjectType resolves to a RelationType.

The one place the accessor rules live: link reads, derived-property paths at
publish and at read time, and the health check all go through it.
"""

from __future__ import annotations

from typing import NamedTuple, Optional


def _type_name(urn: str) -> str:
    return urn.rsplit(":", 1)[-1]


def find_relation_by_link_name(relation_types: list[dict], object_type: str, link_name: object) -> Optional[dict]:
    """`link_name` matches a relation's forward or reverse accessor.

    Forward (this type is the source): `source_api_name` when set, else the
    local part of `name` (`Order.customer` → `customer`). Reverse (this type
    is the target): `target_api_name` when set, else `target_property`.
    """
    for relation in relation_types:
        source_name = _type_name(relation["source_object_type_urn"])
        target_name = _type_name(relation["target_object_type_urn"])
        relation_local = relation["name"].split(".", 1)[-1]
        forward = (relation.get("source_api_name") or "").strip() or relation_local
        reverse = (relation.get("target_api_name") or "").strip() or relation.get("target_property")
        if source_name == object_type and forward == link_name:
            return relation
        if target_name == object_type and reverse == link_name:
            return relation
        if source_name == object_type and relation_local == link_name:
            return relation
        if target_name == object_type and relation.get("target_property") == link_name:
            return relation
    return None


def far_end_urn(relation: dict, object_type: str) -> str:
    """The URN of the ObjectType at the other end of `relation` from `object_type`."""
    if _type_name(relation["source_object_type_urn"]) == object_type:
        return relation["target_object_type_urn"]
    return relation["source_object_type_urn"]


class PathEnd(NamedTuple):
    end_urn: Optional[str]
    broken_hop: Optional[str]
    broken_at: Optional[str]


def walk_link_path(relation_types: list[dict], start: str, path: list) -> PathEnd:
    """Follows `path` from the ObjectType `start`. `end_urn` is where it lands;
    on the first hop that does not resolve, `broken_hop`/`broken_at` say which
    and from where."""
    current, end = start, None
    for hop in path:
        relation = find_relation_by_link_name(relation_types, current, hop)
        if relation is None:
            return PathEnd(None, hop, current)
        end = far_end_urn(relation, current)
        current = _type_name(end)
    return PathEnd(end, None, None)
