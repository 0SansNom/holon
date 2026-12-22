"""OpenSearch query construction and hit presentation."""
from __future__ import annotations

from typing import Any, Optional

from holon_common import Principal

from .search_constants import POLICY_VERSION
from .search_documents import (
    _marking_filter,
    _principal_marking_tokens,
    _rebac_object_type_filter,
)


def selectable_property_names(property_types: dict | None) -> list[str]:
    """API names (and ``struct.field`` paths) used for Search property facets."""
    from .ontology.render_hints import facet_render_hints

    return facet_render_hints(property_types)

PROTECTED_LEVELS = ("confidential", "restricted")


def _text_fields(*, visible_levels: tuple[str, ...]) -> list[str]:
    return ["text", *(f"{level}_text" for level in visible_levels)]

_QUERY_STRING_RESERVED = frozenset('+-=&|!(){}[]^"~:\\/')


def _escape_query_string(text: str) -> str:
    """Caller text as `query_string` terms: only `*` and `?` keep their
    wildcard meaning. Every other operator is escaped, so `field:value`,
    ranges and groups cannot reach a field outside `fields`. `<` and `>`
    cannot be escaped in this syntax and are dropped."""
    out: list[str] = []
    for char in text:
        if char in "<>":
            continue
        if char in _QUERY_STRING_RESERVED:
            out.append("\\")
        out.append(char)
    return "".join(out)

def _text_query_clause(
    query_text: str,
    *,
    fields: list[str] | None = None,
    allow_leading_wildcards: bool = False,
    allow_regex: bool = False,
) -> dict[str, Any]:
    """Build the primary text clause for unified search."""
    fields = fields or ["text"]
    stripped = query_text.strip()
    if allow_regex and stripped.startswith("/") and stripped.endswith("/") and len(stripped) > 2:
        pattern = stripped[1:-1]
        clauses = [{"regexp": {field: {"value": pattern, "flags": "ALL"}}} for field in fields]
        if len(clauses) == 1:
            return clauses[0]
        return {"bool": {"should": clauses, "minimum_should_match": 1}}
    if allow_leading_wildcards:
        return {
            "query_string": {
                "query": _escape_query_string(query_text),
                "fields": fields,
                "allow_leading_wildcard": True,
                "analyze_wildcard": True,
            }
        }
    return {"simple_query_string": {"query": query_text, "fields": fields}}

def _property_filter_clause(prop: str, value: str, *, visible_levels: tuple[str, ...]) -> dict[str, Any]:
    """Public facets live under ``props``; a protected level's under
    ``{level}_props``, queried only when the caller may see that level.
    """
    public = {"term": {f"props.{prop}": value}}
    if not visible_levels:
        return public
    return {
        "bool": {
            "should": [public, *({"term": {f"{level}_props.{prop}": value}} for level in visible_levels)],
            "minimum_should_match": 1,
        }
    }

def _build_post_filter(
    *,
    object_type: Optional[str] = None,
    object_types: Optional[list[str]] = None,
    property_filters: Optional[dict[str, str]] = None,
    visible_levels: tuple[str, ...] = (),
) -> Optional[dict[str, Any]]:
    clauses: list[dict[str, Any]] = []
    if object_type:
        clauses.append({"term": {"object_type": object_type}})
    elif object_types is not None:
        clauses.append({"terms": {"object_type": list(object_types)}})
    for prop, value in (property_filters or {}).items():
        if not prop or value is None:
            continue
        # `props.*` is mapped directly to `keyword` — no `.keyword`
        # sub-field to fall back to, same as the aggregations above.
        clauses.append(_property_filter_clause(prop, value, visible_levels=visible_levels))
    if not clauses:
        return None
    if len(clauses) == 1:
        return clauses[0]
    return {"bool": {"filter": clauses}}

def build_search_query(
    *,
    principal: Principal,
    query_text: str,
    visible_levels: tuple[str, ...] = (),
    object_type: Optional[str] = None,
    object_types: Optional[list[str]] = None,
    from_: int = 0,
    size: int = 20,
    selectable_props: Optional[list[str]] = None,
    property_filters: Optional[dict[str, str]] = None,
    allow_leading_wildcards: bool = False,
    allow_regex: bool = False,
    allowed_object_types: Optional[list[str]] = None,
    held_markings: Optional[list[str]] = None,
    disjunctive_held: Optional[dict[str, list[str]]] = None,
) -> dict[str, Any]:
    """OpenSearch body. Documents on an older ``policy_version`` do not match.

    Country clearance is not baked into the document. A protected level's
    text and facets are queried only when it is in ``visible_levels``.
    """
    fields = _text_fields(visible_levels=visible_levels)
    aggs: dict[str, Any] = {"object_types": {"terms": {"field": "object_type", "size": 50}}}
    for prop in selectable_props or []:
        aggs[f"prop_{prop}"] = {"terms": {"field": f"props.{prop}", "size": 20}}
        for level in visible_levels:
            aggs[f"{level}_prop_{prop}"] = {"terms": {"field": f"{level}_props.{prop}", "size": 20}}

    text_clause = _text_query_clause(
        query_text,
        fields=fields,
        allow_leading_wildcards=allow_leading_wildcards,
        allow_regex=allow_regex,
    )
    security_filters: list[dict[str, Any]] = [
        {"term": {"tenant_id": principal.tenant_id}},
        {"term": {"policy_version": POLICY_VERSION}},
        _marking_filter(_principal_marking_tokens(held_markings), disjunctive_held),
    ]
    if allowed_object_types is not None:
        security_filters.append(_rebac_object_type_filter(allowed_object_types))
    query: dict[str, Any] = {
        "query": {
            "bool": {
                "must": [text_clause],
                "filter": security_filters,
            }
        },
        "aggs": aggs,
        "from": from_,
        "size": size,
    }
    post_filter = _build_post_filter(
        object_type=object_type,
        object_types=object_types,
        property_filters=property_filters,
        visible_levels=visible_levels,
    )
    if post_filter:
        query["post_filter"] = post_filter
    return query

def present_search_hit(source: dict[str, Any], *, visible_levels: tuple[str, ...] = ()) -> dict[str, Any]:
    """Response document. Protected fields stay out of the payload unless
    this principal may see their level, in which case they are folded into
    ``text`` and ``props`` for the existing search UI.
    """
    document = dict(source)
    for internal in ("marking_groups", "conj_markings", "conj_count", "disj_categories", "disj_count", "disj_tokens"):
        document.pop(internal, None)
    for level in PROTECTED_LEVELS:
        extra = document.pop(f"{level}_text", None) or ""
        secret_props = document.pop(f"{level}_props", None) or {}
        if level not in visible_levels:
            continue
        if extra:
            public = document.get("text") or ""
            document["text"] = f"{public} {extra}".strip() if public else extra
        if secret_props:
            props = dict(document.get("props") or {})
            props.update(secret_props)
            document["props"] = props
    document.pop("index_generation", None)
    document.pop("indexed_at", None)
    return document

def _merge_property_facets(
    aggregations: dict[str, Any],
    selectable_props: list[str],
    *,
    visible_levels: tuple[str, ...] = (),
) -> dict[str, dict[str, int]]:
    property_facets: dict[str, dict[str, int]] = {}
    for prop in selectable_props:
        counts: dict[str, int] = {}
        for agg_name in (f"prop_{prop}", *(f"{level}_prop_{prop}" for level in visible_levels)):
            for bucket in (aggregations.get(agg_name) or {}).get("buckets") or []:
                counts[bucket["key"]] = counts.get(bucket["key"], 0) + bucket["doc_count"]
        if counts:
            property_facets[prop] = counts
    return property_facets

