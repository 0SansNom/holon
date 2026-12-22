"""Unified Search — OpenSearch integration."""
from __future__ import annotations

import json
import logging
import time
from typing import Any, Optional

import httpx

from holon_common import Principal

from .serving_store import instance_key

from .search_constants import INDEX_NAME, POLICY_VERSION, _INDEX_MAPPING  # noqa: F401
from .search_documents import (  # noqa: F401
    _is_property_searchable,
    _keyword_prop_values,
    _marking_filter,
    _ontology_alias_terms,
    _principal_marking_tokens,
    _rebac_object_type_filter,
    _required_marking_tokens,
    groups_from_meta,
    disjunctive_holdings,
    _searchable_columns,
    _sortable_prop_values,
    _struct_field_text_fragments,
    build_search_document,
    bulk_failures,
    confidential_property_names,
)
from .search_query import (  # noqa: F401
    _build_post_filter,
    _merge_property_facets,
    _property_filter_clause,
    _text_fields,
    _text_query_clause,
    build_search_query,
    present_search_hit,
    selectable_property_names,
)

logger = logging.getLogger("knowledge.search")


class SearchIndexError(RuntimeError):
    """OpenSearch refused some documents of a bulk write."""


async def delete_instance_documents(
    base_url: str, password: str, *, object_type_name: str, tenant_id: str, instance_ids: list[str]
) -> None:
    """Remove the documents of specific instances (missing ones are ignored)."""
    if not instance_ids:
        return
    lines = [
        json.dumps({"delete": {"_index": INDEX_NAME, "_id": f"{object_type_name}:{tenant_id}:{instance_id}"}})
        for instance_id in instance_ids
    ]
    async with httpx.AsyncClient(auth=("admin", password), timeout=10.0) as client:
        response = await client.post(
            f"{base_url}/_bulk", content="\n".join(lines) + "\n", headers={"Content-Type": "application/x-ndjson"}
        )
        response.raise_for_status()
        await client.post(f"{base_url}/{INDEX_NAME}/_refresh", json={})


async def delete_object_type_documents(
    base_url: str,
    password: str,
    *,
    object_type_name: str,
    tenant_id: str,
    keep_generation: int | None = None,
    indexed_before: float | None = None,
) -> None:
    """Remove indexed documents for one ObjectType.

    With ``keep_generation``, only documents from before this rebuild are
    removed: the rows just written stay, and a document indexed after
    ``indexed_before`` (a concurrent ingest) stays too.
    """
    filters: list[dict[str, Any]] = [
        {"term": {"object_type": object_type_name}},
        {"term": {"tenant_id": tenant_id}},
    ]
    if keep_generation is not None and indexed_before is not None:
        filters.append(
            {
                "bool": {
                    "should": [
                        {"range": {"indexed_at": {"lt": indexed_before}}},
                        {"bool": {"must_not": [{"exists": {"field": "indexed_at"}}]}},
                    ],
                    "minimum_should_match": 1,
                }
            }
        )
    query: dict[str, Any] = {"bool": {"filter": filters}}
    if keep_generation is not None:
        query["bool"]["must_not"] = [{"term": {"index_generation": keep_generation}}]
    body = {"query": query, "conflicts": "proceed"}
    async with httpx.AsyncClient(auth=("admin", password), timeout=30.0) as client:
        response = await client.post(f"{base_url}/{INDEX_NAME}/_delete_by_query", json=body)
        if response.status_code not in (200, 404):
            response.raise_for_status()
        await client.post(f"{base_url}/{INDEX_NAME}/_refresh", json={})

_MAPPING_ADDITIONS = {
    "dynamic_templates": [
        {
            "props_as_keyword": {
                "path_match": "props.*",
                "mapping": {"type": "keyword"},
            }
        },
        {
            "confidential_props_as_keyword": {
                "path_match": "confidential_props.*",
                "mapping": {"type": "keyword"},
            }
        },
        {
            "restricted_props_as_keyword": {
                "path_match": "restricted_props.*",
                "mapping": {"type": "keyword"},
            }
        },
    ],
    "properties": {
        "required_markings": {"type": "keyword"},
        "required_marking_count": {"type": "integer"},
        "policy_version": {"type": "integer"},
        "confidential_text": {"type": "text"},
        "confidential_props": {"type": "object", "dynamic": True},
        "restricted_text": {"type": "text"},
        "restricted_props": {"type": "object", "dynamic": True},
        "index_generation": {"type": "long"},
        "indexed_at": {"type": "double"},
        "conj_markings": {"type": "keyword"},
        "conj_count": {"type": "integer"},
        "marking_groups": {"type": "object", "enabled": False},
        "disj_categories": {"type": "keyword"},
        "disj_count": {"type": "integer"},
        "disj_tokens": {"type": "keyword"},
    },
}

async def ensure_index(base_url: str, password: str) -> None:
    async with httpx.AsyncClient(auth=("admin", password), timeout=10.0) as client:
        response = await client.put(f"{base_url}/{INDEX_NAME}", json=_INDEX_MAPPING)
        if response.status_code not in (200, 400):  # 400 covers "already exists"
            response.raise_for_status()
        mapping_response = await client.put(f"{base_url}/{INDEX_NAME}/_mapping", json=_MAPPING_ADDITIONS)
        if mapping_response.status_code not in (200, 400):
            mapping_response.raise_for_status()

async def count_outside_policy(base_url: str, password: str) -> int:
    """Documents a query will not see because they lack the current policy version."""
    body = {"query": {"bool": {"must_not": [{"term": {"policy_version": POLICY_VERSION}}]}}}
    async with httpx.AsyncClient(auth=("admin", password), timeout=10.0) as client:
        response = await client.post(f"{base_url}/{INDEX_NAME}/_count", json=body)
        if response.status_code == 404:
            return 0
        response.raise_for_status()
        return int(response.json().get("count", 0))

async def marking_groups_by_instance(pool, tenant_id: str, instance_markings: dict[str, list[str]]) -> dict[str, list[dict]]:
    """Category groups for each instance, used to index disjunctive markings."""
    from .ontology.markings import marking_authz_meta

    names = sorted({name for markings in instance_markings.values() for name in markings})
    meta = await marking_authz_meta(pool, tenant_id, names) if names else []
    return {
        instance_id: groups_from_meta(markings, meta)
        for instance_id, markings in instance_markings.items()
    }


async def index_rows(
    base_url: str,
    password: str,
    *,
    object_type_name: str,
    tenant_id: str,
    classification: str,
    property_mapping: dict,
    rows: list[dict],
    property_types: dict | None = None,
    shared_property_types: dict | None = None,
    property_classifications: dict[str, str] | None = None,
    instance_markings: dict[str, list[str]] | None = None,
    instance_marking_groups: dict[str, list[dict]] | None = None,
    index_generation: int | None = None,
    indexed_at: float | None = None,
    raise_on_rejected: bool = True,
) -> None:
    """Bulk-index `rows`. Documents OpenSearch refuses are counted and, with
    `raise_on_rejected`, raised as `SearchIndexError`: a rebuild must not
    then purge the previous generation."""
    if not rows:
        return
    generation = time.time_ns() if index_generation is None else index_generation
    stamped_at = time.time() if indexed_at is None else indexed_at
    lines: list[str] = []
    for row in rows:
        document = build_search_document(
            object_type_name=object_type_name,
            tenant_id=tenant_id,
            classification=classification,
            property_mapping=property_mapping,
            row=row,
            property_types=property_types,
            shared_property_types=shared_property_types,
            property_classifications=property_classifications,
            instance_markings=(instance_markings or {}).get(instance_key(row)),
            marking_groups=(instance_marking_groups or {}).get(instance_key(row)),
        )
        document["index_generation"] = generation
        document["indexed_at"] = stamped_at
        lines.append(json.dumps({"index": {"_index": INDEX_NAME, "_id": document["urn"]}}))
        lines.append(json.dumps(document, default=str))

    body = "\n".join(lines) + "\n"
    async with httpx.AsyncClient(auth=("admin", password), timeout=10.0) as client:
        response = await client.post(
            f"{base_url}/_bulk", content=body, headers={"Content-Type": "application/x-ndjson"}
        )
        response.raise_for_status()
    failures = bulk_failures(response.json())
    if not failures:
        return
    from .search_metrics import SEARCH_DOCUMENTS_REJECTED

    SEARCH_DOCUMENTS_REJECTED.labels(tenant=tenant_id, object_type=object_type_name).inc(len(failures))
    message = (
        f"{len(failures)} {object_type_name} search document(s) rejected; "
        f"first {failures[0].get('_id')}: {failures[0]['error']}"
    )
    if raise_on_rejected:
        raise SearchIndexError(message)
    logger.error("%s", message)

async def search(
    base_url: str,
    password: str,
    *,
    principal: Principal,
    query_text: str,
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
    """Unified search with stable facet aggregations via ``post_filter``.

    Security filters: tenant, ``policy_version``, ReBAC object types, and
    instance markings. A protected level's text is included only when
    the principal may read that level (``policy.hidden_levels``).
    """
    from . import policy

    hidden = await policy.hidden_levels(principal)
    visible_levels = tuple(level for level in policy.PROTECTED_LEVELS if level not in hidden)
    query = build_search_query(
        principal=principal,
        query_text=query_text,
        visible_levels=visible_levels,
        object_type=object_type,
        object_types=object_types,
        from_=from_,
        size=size,
        selectable_props=selectable_props,
        property_filters=property_filters,
        allow_leading_wildcards=allow_leading_wildcards,
        allow_regex=allow_regex,
        allowed_object_types=allowed_object_types,
        held_markings=held_markings,
        disjunctive_held=disjunctive_held,
    )
    async with httpx.AsyncClient(auth=("admin", password), timeout=10.0) as client:
        response = await client.post(f"{base_url}/{INDEX_NAME}/_search", json=query)
        response.raise_for_status()
        body = response.json()

    aggregations = body.get("aggregations") or {}
    facet_buckets = aggregations.get("object_types", {}).get("buckets", [])
    return {
        "total": body["hits"]["total"]["value"],
        "results": [
            present_search_hit(hit["_source"], visible_levels=visible_levels) for hit in body["hits"]["hits"]
        ],
        "facets": {bucket["key"]: bucket["doc_count"] for bucket in facet_buckets},
        "property_facets": _merge_property_facets(
            aggregations, list(selectable_props or []), visible_levels=visible_levels
        ),
    }

