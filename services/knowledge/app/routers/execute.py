"""Execution/analytics, search, and lineage — `/execute`,
`/execute/{plan_hash}/replay`, `/search`, `/lineage/{urn}`. Grouped
together because all four are read surfaces spanning the ontology
rather than a single ObjectType's CRUD, and `_mask_execution_rows`/
`_mask_group_by_aggregate` (R8.7 masking for a *shared*, cross-principal
execution-plan cache) are only ever called from `/execute`/`/replay`.
"""

from __future__ import annotations

import json
import os
from typing import Optional

from fastapi import APIRouter, Depends, Query, Request
from pydantic import BaseModel

from holon_common import HolonError, Principal, require_urn_tenant_match
from holon_common.urn import InvalidURNError

from .. import execution, lineage, ontology, query_log, search
from .. import core

router = APIRouter()

OPENSEARCH_URL = os.environ["HOLON_OPENSEARCH_URL"]
OPENSEARCH_PASSWORD = os.environ["HOLON_OPENSEARCH_PASSWORD"]


async def _mask_execution_rows(
    operation: str,
    object_type_urn: str,
    target_object_type_urn: Optional[str],
    principal: Principal,
    rows: list[dict],
) -> list[dict]:
    """Applies R8.7 property masking to `/execute` and `/execute/{plan_hash}/replay`
    results. Masking is applied per request for the specific calling principal
    rather than inside `execution.py`, ensuring cached plan results remain caller-agnostic
    while enforcing ABAC policy on outgoing responses. `join` rows carry two
    ObjectTypes' columns prefixed `s_`/`t_` (to keep same-named columns,
    `id` included, from colliding) — masked once per side, each against
    its own ObjectType's classifications.
    """
    if operation == "join":
        rows = await core._mask_confidential_properties(object_type_urn, principal, rows, key_prefix="s_")
        if target_object_type_urn is not None:
            rows = await core._mask_confidential_properties(target_object_type_urn, principal, rows, key_prefix="t_")
        return rows
    return await core._mask_confidential_properties(object_type_urn, principal, rows)


async def _mask_group_by_aggregate(
    object_type_urn: str,
    property_mapping: dict,
    principal: Principal,
    aggregate_property: Optional[str],
    aggregate_function: str,
    rows: list[dict],
    *,
    source_column_override: Optional[str] = None,
) -> list[dict]:
    """A `group_by` aggregate over a property the caller may not read
    (`sum`/`avg`/`min`/`max` — never `count`, which reads no value) still
    leaks it in aggregate form: masked the same way a raw field is.
    """
    if aggregate_function == "count" or (not aggregate_property and not source_column_override):
        return rows
    source_column = source_column_override or property_mapping.get(aggregate_property)
    if source_column is None or not await _hidden_column(principal, object_type_urn, source_column):
        return rows
    return [{**row, "aggregate": None, "_maskedFields": ["aggregate"]} for row in rows]


async def _hidden_column(principal: Principal, object_type_urn: str, column: str) -> bool:
    from .. import policy

    hidden = await policy.hidden_levels(principal)
    if not hidden:
        return False
    classifications = await ontology.get_property_classifications(core.pool, object_type_urn)
    return classifications.get(column) in hidden


async def _require_readable(principal: Principal, object_type_urn: str, mapping: dict, prop: Optional[str], role: str) -> None:
    """Filtering, grouping or joining on a property the caller may not read
    would reveal its values through which rows come back."""
    column = mapping.get(prop) if prop else None
    if column and await _hidden_column(principal, object_type_urn, column):
        raise HolonError.forbidden(
            "PropertyNotReadable",
            f"cannot {role} on {prop!r}: its values are masked for you",
            property=prop,
        )


class ExecutionRequest(BaseModel):
    object_type: str
    operation: str = "filter"  # "filter" | "count" | "group_by" | "join" — see execution.py's module docstring
    filter_property: Optional[str] = None
    filter_value: Optional[str] = None
    # group_by
    group_by_property: Optional[str] = None
    aggregate_property: Optional[str] = None
    aggregate_function: str = "count"
    # join
    relation_name: Optional[str] = None


async def _readable_definition(principal: Principal, urn: str) -> dict:
    await core._authorize_object_type(principal, urn, "read")
    definition = await ontology.get_object_type(core.pool, urn)
    if definition is None:
        raise HolonError.internal("ObjectTypeNotCatalogued", f"ObjectType {urn} is not catalogued")
    return definition


@router.post("/execute")
async def execute_plan(request: ExecutionRequest, principal: Principal = Depends(core.current_principal)) -> dict:
    """ExecutionPlan/Adapter abstraction — four operators, one built-in
    adapter (see `execution.py`). Goes through the same PDP path as every
    other read, and sees the data reads see. Repeat requests for the same
    plan, against the same DatasetVersion(s) and the same overlay, are
    served from cache — `cached` in the response makes that observable.
    """
    try:
        object_type_urn = await core._object_type_urn_for(request.object_type, tenant_id=principal.tenant_id)
    except KeyError as exc:
        raise HolonError.not_found('ObjectTypeNotFound', f"unknown ObjectType: {request.object_type}") from exc
    object_type = await _readable_definition(principal, object_type_urn)
    property_mapping = object_type["property_mapping"]
    read_properties = None
    if request.operation == "count":
        read_properties = [request.filter_property]
    elif request.operation == "group_by":
        read_properties = [request.group_by_property, request.aggregate_property]
    overlays = {
        "source": await execution.build_overlay(core.pool, principal, object_type, properties=read_properties)
    }

    if request.operation in ("filter", "count"):
        await _require_readable(principal, object_type_urn, property_mapping, request.filter_property, "filter")
    elif request.operation == "group_by":
        await _require_readable(principal, object_type_urn, property_mapping, request.group_by_property, "group")

    target_object_type_name = target_property_mapping = join_source_property = target_object_type_urn = None
    storage_kind = "foreign_key"
    bridge_dataset_urn = bridge_source_column = bridge_target_column = source_id_column = None
    if request.operation == "join":
        if not request.relation_name:
            raise HolonError.invalid_argument('InvalidJoin', "join requires relation_name")
        relation_type = await ontology.get_relation_type_by_name(core.pool, principal.tenant_id, request.relation_name)
        if relation_type is None:
            raise HolonError.not_found('RelationTypeNotFound', f"unknown RelationType: {request.relation_name}")
        if relation_type["source_object_type_urn"] != object_type_urn:
            raise HolonError.invalid_argument('RelationTypeMismatch', f"RelationType {request.relation_name!r} does not originate from {request.object_type}",)
        storage_kind = relation_type.get("storage_kind") or "foreign_key"
        target_object_type_urn = relation_type["target_object_type_urn"]
        target_object_type_name = target_object_type_urn.rsplit(":", 1)[-1]
        target_object_type = await _readable_definition(principal, target_object_type_urn)
        target_property_mapping = target_object_type["property_mapping"]
        overlays["target"] = await execution.build_overlay(core.pool, principal, target_object_type)
        source_id_column = ontology.primary_key_column(object_type)

        if storage_kind == "foreign_key":
            join_source_property = relation_type["source_property"]
            await _require_readable(principal, object_type_urn, property_mapping, join_source_property, "join")
            source_id_column = None
        elif storage_kind == "join_dataset":
            bridge_dataset_urn = relation_type.get("join_dataset_urn")
            bridge_source_column = relation_type.get("join_source_column")
            bridge_target_column = relation_type.get("join_target_column")
            if not bridge_dataset_urn or not bridge_source_column or not bridge_target_column:
                raise HolonError.invalid_argument('DatasetNotFound', "join_dataset RelationType is missing join_dataset_urn / join columns",)
            overlays["links"] = await execution.build_link_overlay(
                core.pool, principal.tenant_id, relation_type["urn"], bridge_source_column, bridge_target_column
            )
        elif storage_kind == "object_backed":
            mid_urn = relation_type.get("mid_object_type_urn")
            mid_src_prop = relation_type.get("mid_source_property")
            mid_tgt_prop = relation_type.get("mid_target_property")
            if not mid_urn or not mid_src_prop or not mid_tgt_prop:
                raise HolonError.invalid_argument('IncompleteObjectBackedRelation', "object_backed RelationType is missing mid ObjectType / properties")
            mid_object_type = await _readable_definition(principal, mid_urn)
            mid_mapping = mid_object_type["property_mapping"]
            if mid_src_prop not in mid_mapping or mid_tgt_prop not in mid_mapping:
                raise HolonError.invalid_argument('IncompleteMidObjectType', f"mid ObjectType is missing mapped properties {mid_src_prop!r}/{mid_tgt_prop!r}",)
            await _require_readable(principal, mid_urn, mid_mapping, mid_src_prop, "join")
            await _require_readable(principal, mid_urn, mid_mapping, mid_tgt_prop, "join")
            if not mid_object_type.get("source_dataset_urn"):
                raise HolonError.invalid_argument('DatasetNotFound', f"mid ObjectType {mid_urn!r} has no dataset mapping for analytics join",)
            bridge_source_column = mid_mapping[mid_src_prop]
            bridge_target_column = mid_mapping[mid_tgt_prop]
            bridge_dataset_urn = mid_object_type["source_dataset_urn"]
            overlays["bridge"] = await execution.build_overlay(core.pool, principal, mid_object_type)
            overlays["links"] = await execution.build_link_overlay(
                core.pool, principal.tenant_id, relation_type["urn"], bridge_source_column, bridge_target_column
            )
        else:
            raise HolonError.invalid_argument('UnsupportedStorageKind', f"unsupported RelationType storage_kind: {storage_kind!r}")

    try:
        result = await execution.get_or_execute(
            core.pool,
            core.ICEBERG_CONFIG,
            tenant_id=principal.tenant_id,
            object_type_name=request.object_type,
            object_type_urn=object_type_urn,
            property_mapping=property_mapping,
            overlays=overlays,
            operation=request.operation,
            filter_property=request.filter_property,
            filter_value=request.filter_value,
            group_by_property=request.group_by_property,
            aggregate_property=request.aggregate_property,
            aggregate_function=request.aggregate_function,
            relation_name=request.relation_name,
            join_source_property=join_source_property,
            target_object_type_name=target_object_type_name,
            target_property_mapping=target_property_mapping,
            storage_kind=storage_kind,
            bridge_dataset_urn=bridge_dataset_urn,
            bridge_source_column=bridge_source_column,
            bridge_target_column=bridge_target_column,
            source_id_column=source_id_column,
        )
    except ValueError as exc:
        raise HolonError.invalid_argument('ExecutionPlanInvalid', str(exc)) from exc

    if request.operation in ("filter", "join"):
        result["results"] = await _mask_execution_rows(
            request.operation, object_type_urn, target_object_type_urn, principal, result["results"]
        )
    elif request.operation == "group_by":
        result["results"] = await _mask_group_by_aggregate(
            object_type_urn, property_mapping, principal, request.aggregate_property, request.aggregate_function,
            result["results"],
        )
    return result


async def _require_replay_visibility(principal: Principal, plan: dict) -> None:
    """A frozen plan's result was computed for whoever ran it. Replaying it
    is allowed only when nothing in it is hidden from this caller: every
    instance they may not see was also left out of the plan."""
    overlays = plan.get("overlays")
    if overlays is None:
        raise HolonError.forbidden("ReplayNotPermitted", "this plan predates per-caller overlays and cannot be replayed")
    for role, overlay in overlays.items():
        if role == "links" or not overlay:
            continue
        try:
            urn = await core._object_type_urn_for(overlay["object_type"], tenant_id=principal.tenant_id)
        except KeyError as exc:
            raise HolonError.not_found("ObjectTypeNotFound", f"unknown ObjectType: {overlay['object_type']}") from exc
        definition = await _readable_definition(principal, urn)
        current = await execution.build_overlay(core.pool, principal, definition, properties=())
        if not set(current["blocked"]) <= set(overlay["exclude"]):
            raise HolonError.forbidden(
                "ReplayNotPermitted", "this plan's result includes instances you are not cleared to see"
            )


@router.post("/execute/{plan_hash}/replay")
async def replay_plan(plan_hash: str, principal: Principal = Depends(core.current_principal)) -> dict:
    """Replay a previously-run plan against its pinned historical snapshot and
    overlay, and report whether it reproduced bit-for-bit. Gated like
    `/execute` on every ObjectType the plan reads, and on the caller being
    cleared for everything the original result contains.
    """
    row = await core.pool.fetchrow(
        "SELECT plan, tenant_id FROM execution_run WHERE plan_hash = $1", plan_hash
    )
    if row is None or row["tenant_id"] != principal.tenant_id:
        raise HolonError.not_found('ExecutionRunNotFound', f"no execution_run found for plan_hash {plan_hash!r}")
    plan = json.loads(row["plan"])
    operation = plan.get("operation", "filter")
    object_type_name = plan["object_type"]
    try:
        object_type_urn = await core._object_type_urn_for(object_type_name, tenant_id=principal.tenant_id)
    except KeyError as exc:
        raise HolonError.not_found('ObjectTypeNotFound', f"unknown ObjectType: {object_type_name}") from exc
    await core._authorize_object_type(principal, object_type_urn, "read")
    target_object_type_urn = None
    if operation == "join" and plan.get("target_object_type"):
        try:
            target_object_type_urn = await core._object_type_urn_for(
                plan["target_object_type"], tenant_id=principal.tenant_id
            )
        except KeyError as exc:
            raise HolonError.not_found('ObjectTypeNotFound', f"unknown ObjectType: {plan['target_object_type']}") from exc
        await core._authorize_object_type(principal, target_object_type_urn, "read")
    await _require_replay_visibility(principal, plan)

    frozen_source_column = plan.get("source_column")
    if frozen_source_column and (
        operation in ("filter", "count", "group_by")
        or (operation == "join" and (plan.get("storage_kind") or "foreign_key") == "foreign_key")
    ):
        if await _hidden_column(principal, object_type_urn, frozen_source_column):
            raise HolonError.forbidden(
                "PropertyNotReadable",
                f"caller is not cleared to query property column {frozen_source_column!r} in this plan",
            )

    try:
        result = await execution.replay(
            core.pool, core.ICEBERG_CONFIG, plan_hash=plan_hash, tenant_id=principal.tenant_id
        )
    except ValueError as exc:
        raise HolonError.invalid_argument('ExecutionPlanInvalid', str(exc)) from exc

    # Same masking `/execute` applies; `reproducible` was already compared
    # on the raw results, so masking here cannot affect it.
    if operation in ("filter", "join"):
        result["result"] = await _mask_execution_rows(operation, object_type_urn, target_object_type_urn, principal, result["result"])
        result["originalResult"] = await _mask_execution_rows(
            operation, object_type_urn, target_object_type_urn, principal, result["originalResult"]
        )
    elif operation == "group_by":
        current_object_type = await ontology.get_object_type(core.pool, object_type_urn)
        property_mapping = current_object_type["property_mapping"] if current_object_type else {}
        aggregate_property = plan.get("aggregate_property")
        aggregate_function = plan.get("aggregate_function") or "count"
        agg_source_col = plan.get("aggregate_source_column")
        result["result"] = await _mask_group_by_aggregate(
            object_type_urn, property_mapping, principal, aggregate_property, aggregate_function, result["result"],
            source_column_override=agg_source_col,
        )
        result["originalResult"] = await _mask_group_by_aggregate(
            object_type_urn, property_mapping, principal, aggregate_property, aggregate_function, result["originalResult"],
            source_column_override=agg_source_col,
        )
    return result


@router.get("/search")
async def unified_search(
    request: Request,
    q: str,
    object_type: Optional[str] = None,
    interface: Optional[str] = None,
    from_: int = Query(0, alias="from", ge=0),
    size: int = Query(20, ge=1, le=100),
    principal: Principal = Depends(core.current_principal),
) -> dict:
    """Entitlement-token-filtered search, no post-filtering.

    ReBAC is the allowed ObjectType set (LookupResources + markings),
    not a single workspace `read` — a project-only principal can search
    the types they can actually read. ABAC country tokens and instance
    markings filter inside OpenSearch (R8.6).

    Optional ``interface`` resolves to ObjectTypes whose published
    ``implements`` expand to that interface (including via parent
    interfaces), then narrows hits with an OpenSearch ``terms``
    post_filter — same pattern as ``object_type``, without indexing
    ``implements`` on documents.
    """
    allowed_object_types = await core.readable_object_type_names(principal)
    if not allowed_object_types:
        raise HolonError.forbidden(
            "PermissionDenied",
            f"rebac_denied: {principal.urn} has no 'read' on any object_type",
        )
    held_markings = await core.held_marking_names(principal)
    disjunctive_held = search.disjunctive_holdings(
        await ontology.marking_authz_meta(core.pool, principal.tenant_id, held_markings)
    )

    selectable_props: list[str] = []
    search_caps = {"allow_leading_wildcards": False, "allow_regex_queries": False}
    property_filters: dict[str, str] = {}
    for key, value in request.query_params.multi_items():
        if key.startswith("prop.") and value:
            property_filters[key[5:]] = value

    interface_object_types: Optional[list[str]] = None
    if interface:
        if await ontology.get_interface_type(core.pool, principal.tenant_id, interface) is None:
            raise HolonError.not_found('InterfaceNotFound', f"unknown interface: {interface}")
        interface_object_types = [
            name
            for name in await ontology.object_type_names_for_interface(
                core.pool, principal.tenant_id, interface,
            )
            if name in allowed_object_types
        ]
        if object_type and object_type not in interface_object_types:
            return {"total": 0, "results": [], "facets": {}, "property_facets": {}}
        if not interface_object_types:
            return {"total": 0, "results": [], "facets": {}, "property_facets": {}}

    if object_type and object_type not in allowed_object_types:
        return {"total": 0, "results": [], "facets": {}, "property_facets": {}}

    if object_type:
        try:
            ot_urn = await core._object_type_urn_for(
                object_type, tenant_id=principal.tenant_id, workspace_id=core.WORKSPACE_ID
            )
            ot = await ontology.get_object_type(core.pool, ot_urn)
            if ot:
                selectable_props = search.selectable_property_names(ot.get("property_types"))
                from ..ontology.render_hints import search_capability_hints

                search_caps = search_capability_hints(ot.get("property_types"))
        except KeyError:
            selectable_props = []

    result = await search.search(
        OPENSEARCH_URL,
        OPENSEARCH_PASSWORD,
        principal=principal,
        query_text=q,
        object_type=object_type,
        object_types=None if object_type else interface_object_types,
        from_=from_,
        size=size,
        selectable_props=selectable_props or None,
        property_filters=property_filters or None,
        allow_leading_wildcards=search_caps["allow_leading_wildcards"],
        allow_regex=search_caps["allow_regex_queries"],
        allowed_object_types=allowed_object_types,
        held_markings=held_markings,
        disjunctive_held=disjunctive_held,
    )
    # Anonymized query log: tenant + query text + result count only,
    # never the principal who asked. See query_log.py's module docstring.
    await query_log.record_query(core.pool, principal.tenant_id, q, result["total"])
    return result


@router.get("/lineage/{urn:path}")
async def get_lineage(
    urn: str,
    principal: Principal = Depends(core.current_principal),
    view: str = Query(default="edges"),
    depth: int = Query(default=lineage.DEFAULT_GRAPH_DEPTH, ge=1, le=lineage.MAX_GRAPH_DEPTH),
    direction: str = Query(default="both"),
) -> list[dict] | dict:
    """`urn` can be a dataset-version or an ObjectType, on either side of a
    `maps_to`/`derived_from` edge. Needs `read` on the workspace that URN
    belongs to.

    `view=edges` is the one-hop list. `view=graph` walks ancestors and
    descendants, collapsed to one node per dataset, with schema, producer,
    and staleness.
    """
    try:
        require_urn_tenant_match(principal, urn)
        home = ontology.workspace_of(urn)
    except (InvalidURNError, ValueError) as exc:
        raise HolonError.invalid_argument("InvalidUrn", f"not a Holon URN: {urn!r}") from exc
    decision = await core.authz.authorize(
        principal,
        resource_type="workspace",
        resource_urn=ontology.workspace_urn(principal.tenant_id, home),
        permission="read",
    )
    if not decision.allowed:
        raise HolonError.forbidden("PermissionDenied", decision.reason)
    if view == "graph":
        return await lineage.graph(core.pool, principal.tenant_id, urn, depth=depth, direction=direction)
    return await lineage.edges_touching(core.pool, principal.tenant_id, urn)
