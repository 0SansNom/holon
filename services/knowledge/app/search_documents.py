"""Search document construction and field/marking helpers."""
from __future__ import annotations

from typing import Any

from .search_constants import POLICY_VERSION
from .serving_store import instance_key
from .struct_values import assemble_struct_value


def _shared_property_view(rule: dict, shared_property_types: dict | None) -> dict | None:
    """The shared property as pinned at publish, filled out with the live
    row only for fields the pin does not carry."""
    live = (shared_property_types or {}).get(rule.get("shared_property_type") or "")
    pin = rule.get("shared_property_pin")
    if not isinstance(pin, dict):
        return live if isinstance(live, dict) else None
    merged = dict(live) if isinstance(live, dict) else {}
    merged.update({key: value for key, value in pin.items() if value is not None})
    return merged


def _is_property_searchable(
    prop_name: str,
    property_types: dict | None,
    shared_property_types: dict | None = None,
) -> bool:
    rule = (property_types or {}).get(prop_name) or {}
    hints = rule.get("render_hints")
    if hints is None and rule.get("kind") == "shared_property_type":
        spt = _shared_property_view(rule, shared_property_types)
        if isinstance(spt, dict):
            hints = spt.get("render_hints")
    return hints is None or "searchable" in hints

def _searchable_columns(
    property_mapping: dict,
    property_types: dict | None,
    shared_property_types: dict | None = None,
) -> list[str]:
    """Columns included in the unified `text` bag. Default searchable=True
    when render_hints is absent (local or inherited from SPT); omit a column
    only when resolved hints exist and do not include ``searchable``.
    """
    columns: list[str] = []
    for prop_name, column in property_mapping.items():
        if _is_property_searchable(prop_name, property_types, shared_property_types):
            columns.append(column)
    return columns

def _struct_container_from_row(row: dict, column: str, rule: dict) -> dict | None:
    """JSON column + optional per-field ``column`` overlays (field mapping)."""
    assembled = assemble_struct_value(rule, row, column)
    return assembled if isinstance(assembled, dict) else None

def _struct_field_text_fragments(
    row: dict,
    property_mapping: dict,
    property_types: dict | None,
    shared_property_types: dict | None = None,
) -> list[str]:
    """Leaf values from searchable struct properties (search by struct values)."""
    return [
        fragment
        for prop_name, column in property_mapping.items()
        for fragment in _struct_fragments_for_property(row, prop_name, column, property_types, shared_property_types)
    ]

def _ontology_alias_terms(
    property_mapping: dict,
    property_types: dict | None,
    shared_property_types: dict | None = None,
) -> list[str]:
    """Alternate search terms for SPT-backed properties —
    display_name, api_name, and aliases are appended to every indexed row
    so Object Explorer / unified search finds instances by property alias.
    """
    terms: list[str] = []
    seen: set[str] = set()
    for prop_name, rule in (property_types or {}).items():
        if prop_name not in property_mapping:
            continue
        if not isinstance(rule, dict) or rule.get("kind") != "shared_property_type":
            continue
        spt = _shared_property_view(rule, shared_property_types)
        if not isinstance(spt, dict):
            continue
        candidates = [prop_name, spt.get("api_name"), spt.get("display_name"), *(spt.get("aliases") or [])]
        for raw in candidates:
            if not isinstance(raw, str):
                continue
            term = raw.strip()
            if not term:
                continue
            key = term.casefold()
            if key in seen:
                continue
            seen.add(key)
            terms.append(term)
    return terms

def _keyword_prop_values(row: dict, property_mapping: dict, property_types: dict | None) -> dict[str, Any]:
    """Flatten facetable scalars and struct leaves under ``props``.

    Scalars with sortable/selectable/low_cardinality go to ``props.<apiName>``.
    Struct leaves always go to nested ``props.<struct>.<field>`` so unified
    search can filter with ``prop.address.city=Paris`` (OpenSearch path).
    """
    out: dict[str, Any] = {}
    facet_hints = {"sortable", "selectable", "low_cardinality"}
    for prop_name, column in property_mapping.items():
        rule = (property_types or {}).get(prop_name) or {}
        if rule.get("kind") == "struct":
            container = _struct_container_from_row(row, column, rule)
            if not container:
                continue
            nested: dict[str, str] = {}
            for field_name in (rule.get("properties") or {}):
                value = container.get(field_name)
                if value is None:
                    continue
                nested[field_name] = str(value)
            if nested:
                out[prop_name] = nested
            continue
        hints = rule.get("render_hints") or []
        if not facet_hints.intersection(hints):
            continue
        value = row.get(column)
        if value is None:
            continue
        out[prop_name] = str(value)
    return out


_sortable_prop_values = _keyword_prop_values


PROTECTED_LEVELS = ("confidential", "restricted")


def _protected_level(prop_name: str, column: str, classifications: dict[str, str]) -> str | None:
    """Classifications are keyed by source column (catalog) or API name."""
    for level in ("restricted", "confidential"):
        if classifications.get(column) == level or classifications.get(prop_name) == level:
            return level
    return None


def protected_property_levels(
    property_mapping: dict,
    classifications: dict[str, str] | None,
    *,
    object_classification: str | None = None,
) -> dict[str, str]:
    """`{property name: level}` for every property whose stored value is
    protected. A property with no classification row inherits a protected
    object rollup; an explicit public or internal one stays public."""
    classified = classifications or {}
    levels: dict[str, str] = {}
    for prop, column in property_mapping.items():
        level = _protected_level(prop, column, classified)
        if level is None and object_classification in PROTECTED_LEVELS:
            if prop not in classified and column not in classified:
                level = object_classification
        if level is not None:
            levels[prop] = level
    return levels


def confidential_property_names(
    property_mapping: dict,
    classifications: dict[str, str] | None,
    *,
    object_classification: str | None = None,
) -> set[str]:
    """Ontology property names whose stored value is protected (any level)."""
    return set(protected_property_levels(property_mapping, classifications, object_classification=object_classification))


def _struct_fragments_for_property(
    row: dict,
    prop_name: str,
    column: str,
    property_types: dict | None,
    shared_property_types: dict | None,
) -> list[str]:
    rule = (property_types or {}).get(prop_name) or {}
    if rule.get("kind") != "struct":
        return []
    if not _is_property_searchable(prop_name, property_types, shared_property_types):
        return []
    container = _struct_container_from_row(row, column, rule)
    if not container:
        return []
    fragments: list[str] = []
    for field_name, field_rule in (rule.get("properties") or {}).items():
        if not isinstance(field_rule, dict):
            continue
        value = container.get(field_name)
        if value is None:
            continue
        fragments.append(str(value))
    return fragments

def build_search_document(
    *,
    object_type_name: str,
    tenant_id: str,
    classification: str,
    property_mapping: dict,
    row: dict,
    property_types: dict | None = None,
    shared_property_types: dict | None = None,
    property_classifications: dict[str, str] | None = None,
    instance_markings: list[str] | None = None,
    marking_groups: list[dict] | None = None,
) -> dict[str, Any]:
    """One OpenSearch document. Protected values never enter ``text`` or
    ``props``: each level has its own ``{level}_text`` / ``{level}_props``."""
    classifications = property_classifications or {}
    levels = protected_property_levels(
        property_mapping, classifications, object_classification=classification
    )
    public_parts: list[str] = []
    secret_parts: dict[str, list[str]] = {level: [] for level in PROTECTED_LEVELS}
    overlay_field_levels: dict[str, str] = {}
    for prop_name, column in property_mapping.items():
        bucket = secret_parts[levels[prop_name]] if prop_name in levels else public_parts
        if _is_property_searchable(prop_name, property_types, shared_property_types):
            raw = row.get(column, "")
            if raw not in (None, ""):
                bucket.append(str(raw))
        bucket.extend(_struct_fragments_for_property(
            row, prop_name, column, property_types, shared_property_types
        ))
        rule = (property_types or {}).get(prop_name)
        if isinstance(rule, dict) and rule.get("kind") == "struct" and prop_name not in levels:
            for field_name, field_rule in (rule.get("properties") or {}).items():
                if not isinstance(field_rule, dict):
                    continue
                overlay_col = field_rule.get("column")
                overlay_level = levels.get(overlay_col) or classifications.get(overlay_col) if overlay_col else None
                if overlay_col and overlay_level in PROTECTED_LEVELS:
                    overlay_field_levels[f"{prop_name}.{field_name}"] = overlay_level
                    overlay_val = row.get(overlay_col)
                    if overlay_val not in (None, ""):
                        target_bucket = secret_parts[overlay_level]
                        text_val = str(overlay_val)
                        target_bucket.append(text_val)
                        public_parts = [p for p in public_parts if p != text_val]

    alias_terms = _ontology_alias_terms(property_mapping, property_types, shared_property_types)
    alias_suffix = (" " + " ".join(alias_terms)) if alias_terms else ""
    text = " ".join(part for part in public_parts if part) + alias_suffix

    instance_id = instance_key(row)
    document: dict[str, Any] = {
        "urn": f"{object_type_name}:{tenant_id}:{instance_id}",
        "object_type": object_type_name,
        "tenant_id": tenant_id,
        "classification": classification,
        "policy_version": POLICY_VERSION,
        "text": text,
    }
    for level, parts in secret_parts.items():
        joined = " ".join(part for part in parts if part)
        if joined:
            document[f"{level}_text"] = joined
    required = _required_marking_tokens(instance_markings)
    if required:
        document["required_markings"] = required
        document["required_marking_count"] = len(required)
    if required and not marking_groups:
        marking_groups = groups_from_meta(list(instance_markings or []), [])
    if marking_groups:
        conjunctive = [
            name
            for group in marking_groups
            if group.get("category_type") != "DISJUNCTIVE"
            for name in group.get("names") or []
        ]
        disjunctive = [group for group in marking_groups if group.get("category_type") == "DISJUNCTIVE"]
        document["conj_markings"] = [f"mark:{name}" for name in conjunctive]
        document["conj_count"] = len(conjunctive)
        document["disj_categories"] = [group["category_id"] for group in disjunctive]
        document["disj_count"] = len(disjunctive)
        document["disj_tokens"] = [
            _disjunctive_token(group["category_id"], name)
            for group in disjunctive
            for name in group.get("names") or []
        ]
    props = _keyword_prop_values(row, property_mapping, property_types)
    public_props: dict[str, Any] = {}
    secret_props_by_level: dict[str, dict[str, Any]] = {level: {} for level in PROTECTED_LEVELS}
    for key, value in props.items():
        prop_level = levels.get(key) or overlay_field_levels.get(key)
        if prop_level in PROTECTED_LEVELS:
            secret_props_by_level[prop_level][key] = value
            continue
        if isinstance(value, dict):
            pub_nested: dict[str, Any] = {}
            for field_name, field_val in value.items():
                field_level = overlay_field_levels.get(f"{key}.{field_name}")
                if field_level in PROTECTED_LEVELS:
                    secret_props_by_level[field_level].setdefault(key, {})[field_name] = field_val
                else:
                    pub_nested[field_name] = field_val
            if pub_nested:
                public_props[key] = pub_nested
            continue
        public_props[key] = value
    if public_props:
        document["props"] = public_props
    for level in PROTECTED_LEVELS:
        secret_props = secret_props_by_level[level]
        if secret_props:
            document[f"{level}_props"] = secret_props
    return document

def groups_from_meta(names: list[str], meta: list[dict]) -> list[dict]:
    """Group applied marking names by category for the search document.

    A name missing from the registry is its own conjunctive group, so a
    principal who does not hold it cannot see the document.
    """
    by_name = {item["name"]: item for item in meta}
    grouped: dict[str, dict] = {}
    for name in names:
        item = by_name.get(name) or {
            "name": name,
            "category_id": f"unknown:{name}",
            "category_type": "CONJUNCTIVE",
        }
        category_id = item["category_id"]
        bucket = grouped.setdefault(
            category_id,
            {"category_id": category_id, "category_type": item["category_type"], "names": []},
        )
        bucket["names"].append(name)
    return list(grouped.values())


def _disjunctive_token(category_id: str, name: str) -> str:
    return f"{category_id}|{name}"


def disjunctive_holdings(meta: list[dict]) -> dict[str, list[str]]:
    """Held markings of disjunctive categories, by category id."""
    held: dict[str, list[str]] = {}
    for item in meta:
        if item["category_type"] == "DISJUNCTIVE":
            held.setdefault(item["category_id"], []).append(item["name"])
    return held


def _required_marking_tokens(markings: list[str] | None) -> list[str]:
    return [f"mark:{name}" for name in (markings or []) if name]

def _principal_marking_tokens(held_markings: list[str] | None) -> list[str]:
    tokens = _required_marking_tokens(held_markings)
    return tokens or ["mark:__none__"]

def _rebac_object_type_filter(allowed_object_types: list[str]) -> dict[str, Any]:
    return {"terms": {"object_type": list(allowed_object_types)}}

def _marking_filter(held_marking_tokens: list[str], disjunctive_held: dict[str, list[str]] | None = None) -> dict[str, Any]:
    """Same category rules as object reads, evaluated by OpenSearch.

    Unmarked documents stay visible. A marked document needs every
    conjunctive marking, and for each disjunctive category it carries, one
    held marking of that category: its categories must all be ones the
    principal holds something in, and none of them may be one where the
    document's markings and the principal's are disjoint.
    """
    held = disjunctive_held or {}
    conjunctive = {
        "bool": {
            "should": [
                {"term": {"conj_count": 0}},
                {
                    "terms_set": {
                        "conj_markings": {
                            "terms": held_marking_tokens,
                            "minimum_should_match_field": "conj_count",
                        }
                    }
                },
            ],
            "minimum_should_match": 1,
        }
    }
    disjunctive = {
        "bool": {
            "should": [
                {"term": {"disj_count": 0}},
                {
                    "bool": {
                        "must": [
                            {
                                "terms_set": {
                                    "disj_categories": {
                                        "terms": sorted(held) or ["__none__"],
                                        "minimum_should_match_field": "disj_count",
                                    }
                                }
                            }
                        ],
                        "must_not": [
                            {
                                "bool": {
                                    "must": [{"term": {"disj_categories": category}}],
                                    "must_not": [
                                        {"terms": {"disj_tokens": [_disjunctive_token(category, name) for name in names]}}
                                    ],
                                }
                            }
                            for category, names in sorted(held.items())
                        ],
                    }
                },
            ],
            "minimum_should_match": 1,
        }
    }
    return {
        "bool": {
            "should": [
                {"bool": {"must_not": {"exists": {"field": "required_markings"}}}},
                {"bool": {"must": [{"exists": {"field": "disj_count"}}, conjunctive, disjunctive]}},
            ],
            "minimum_should_match": 1,
        }
    }



def bulk_failures(bulk_response: dict) -> list[dict]:
    """The item results of a `_bulk` response that OpenSearch refused
    (the response itself is a 200 either way)."""
    if not bulk_response.get("errors"):
        return []
    return [
        result
        for item in bulk_response.get("items") or []
        for result in item.values()
        if isinstance(result, dict) and result.get("error")
    ]
