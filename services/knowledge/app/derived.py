"""Read-time derived properties: functions, link aggregates, and struct reducers."""

from __future__ import annotations

import json
import logging
from decimal import Decimal, InvalidOperation
from typing import Any, Optional

from holon_common import Principal

from . import core, function_registry, ontology, serving_store

logger = logging.getLogger("knowledge")


_ALLOWED_AGGREGATES = {"sum", "count", "avg", "min", "max", "collect_list", "collect_set"}
_MAX_LINK_AGGREGATE_HOPS = 3
_DEFAULT_COLLECT_LIMIT = 10


def _link_aggregate_path(rule: dict) -> list[str]:
    path = rule.get("path")
    return path if isinstance(path, list) else []


async def _compute_link_aggregate(
    rule: dict, object_type_name: str, rows: list[dict], principal: Principal,
    *, relation_types: list[dict], authorized_types: set[str], property_mapping_cache: dict[str, dict],
    neighbor_property_mapping_cache: dict[str, dict],
) -> dict[str, Any]:
    """A reducer over a 1–3 hop RelationType path for a whole page:
    `count`/`sum`/`avg`/`min`/`max`/`collect_list`/`collect_set`, by row id.

    Each hop resolves the neighbors of every instance on the frontier in one
    read (`_resolve_relation_neighbors_many`). A row is left out (property
    skipped) when the path, neighbor type, or aggregated property can't be
    resolved.
    """
    path = _link_aggregate_path(rule)
    roots = [row for row in rows if serving_store.PK_KEY in row]
    if not path or len(path) > _MAX_LINK_AGGREGATE_HOPS or not roots:
        return {}

    frontier: list[tuple[str, str, dict]] = [
        (serving_store.instance_key(row), object_type_name, row) for row in roots
    ]
    for link_name in path:
        by_type: dict[str, list[tuple[str, dict]]] = {}
        for root, current_type, current_row in frontier:
            if serving_store.PK_KEY in current_row:
                by_type.setdefault(current_type, []).append((root, current_row))
        next_frontier: list[tuple[str, str, dict]] = []
        for current_type, entries in by_type.items():
            relation = core._find_relation_by_link_name(relation_types, current_type, link_name)
            if relation is None:
                # A declared hop that no longer exists is a missing value,
                # not a count of zero.
                return {}
            distinct = {serving_store.instance_key(row): row for _root, row in entries}
            result = await core._resolve_relation_neighbors_many(
                relation, current_type, list(distinct.values()), principal,
                authorized_types=authorized_types, property_mapping_cache=property_mapping_cache,
            )
            if result is None:
                continue
            neighbor_type, neighbors = result
            for root, current_row in entries:
                for neighbor_row in neighbors.get(serving_store.instance_key(current_row), []):
                    next_frontier.append((root, neighbor_type, neighbor_row))
        frontier = next_frontier

    reached: dict[str, list[tuple[str, dict]]] = {serving_store.instance_key(row): [] for row in roots}
    for root, neighbor_type, neighbor_row in frontier:
        reached[root].append((neighbor_type, neighbor_row))
    out: dict[str, Any] = {}
    for root, neighbors in reached.items():
        try:
            value = await _aggregate_neighbors(
                rule, neighbors, principal, neighbor_property_mapping_cache=neighbor_property_mapping_cache,
            )
        except (InvalidOperation, TypeError, ValueError) as exc:
            _skip_derived_property(rule.get("property") or "link_aggregate", exc)
            value = _AGGREGATE_FAILED
        if value is not None:
            out[root] = value
    return out


async def _aggregate_neighbors(
    rule: dict, frontier: list[tuple[str, dict]], principal: Principal,
    *, neighbor_property_mapping_cache: dict[str, dict],
) -> Optional[Any]:
    neighbor_rows = [neighbor_row for _type, neighbor_row in frontier]
    aggregate = rule.get("aggregate")
    if aggregate == "count":
        return len(neighbor_rows)
    if not frontier:
        return None

    neighbor_type = frontier[0][0]
    neighbor_property = rule.get("property")
    neighbor_mapping = neighbor_property_mapping_cache.get(neighbor_type)
    if neighbor_mapping is None:
        neighbor_handle = await core._type_handle(neighbor_type, principal.tenant_id)
        if neighbor_handle is None:
            return None
        neighbor_definition = await ontology.get_object_type(core.pool, neighbor_handle["urn"])
        if neighbor_definition is None:
            return None
        neighbor_mapping = neighbor_definition["property_mapping"]
        neighbor_property_mapping_cache[neighbor_type] = neighbor_mapping
    neighbor_column = neighbor_mapping.get(neighbor_property)
    if neighbor_column is None:
        return None

    raw_values = [neighbor_row.get(neighbor_column) for neighbor_row in neighbor_rows]
    values = [v for v in raw_values if v is not None]

    if aggregate in ("collect_list", "collect_set"):
        limit = rule.get("collect_limit", _DEFAULT_COLLECT_LIMIT)
        if not isinstance(limit, int) or isinstance(limit, bool) or limit < 1:
            limit = _DEFAULT_COLLECT_LIMIT
        if aggregate == "collect_set":
            seen: set[str] = set()
            unique: list[Any] = []
            for v in values:
                key = json.dumps(v, sort_keys=True, default=str)
                if key in seen:
                    continue
                seen.add(key)
                unique.append(v)
                if len(unique) >= limit:
                    break
            return unique
        return values[:limit]

    return _reduce_numeric(values, aggregate)


def _decimal(value: Any) -> Decimal:
    if isinstance(value, Decimal):
        return value
    if isinstance(value, bool):
        raise InvalidOperation
    return Decimal(str(value))


def _reduce_numeric(values: list, aggregate: str) -> Optional[Decimal]:
    numeric = [_decimal(v) for v in values]
    if not numeric:
        return None
    if aggregate == "sum":
        return sum(numeric, Decimal(0))
    if aggregate == "avg":
        return sum(numeric, Decimal(0)) / Decimal(len(numeric))
    if aggregate == "min":
        return min(numeric)
    if aggregate == "max":
        return max(numeric)
    return None


def _reduce_array(values: list, reducer: str, by: Optional[str]) -> Optional[Any]:
    """The struct-reducer's actual reduction — `first`/`last` are
    positional; `latest`/`max` and `earliest`/`min` compare either the
    raw element (`by` is `None`, a scalar array) or one of its fields
    (`by` set, a struct array). A `TypeError` from comparing
    incompatible/missing values propagates to the caller, which already
    treats a failure here as "skip this property for this row", not a
    crash — same contract every other derived-property path already has.
    """
    if reducer == "first":
        return values[0]
    if reducer == "last":
        return values[-1]
    key = (lambda v: v.get(by)) if by else (lambda v: v)
    if reducer in ("latest", "max"):
        return max(values, key=key)
    if reducer in ("earliest", "min"):
        return min(values, key=key)
    return None


def _compute_struct_reducer(rule: dict, object_type: dict, row: dict) -> Optional[Any]:
    """Derived property reducer — this one over
    one of *this* ObjectType's own array properties (struct array or
    scalar array), rather than a linked type's. The array value is
    already a parsed Python list by the time this runs: `_mask_and_derive`
    always runs `_coerce_property_types` before `_apply_derived_properties`,
    so a `struct`/`array`-kind property's JSON text is already real
    nested data here, not a string to re-parse.
    """
    array_property = rule.get("property")
    column = (object_type.get("property_mapping") or {}).get(array_property)
    if column is None:
        return None
    array_value = row.get(column)
    if not isinstance(array_value, list) or not array_value:
        return None
    return _reduce_array(array_value, rule.get("reducer"), rule.get("by"))


def _skip_derived_property(property_name: str, exc: BaseException) -> None:
    """One derived property failed. It stays off the row; the read stays 200.

    Function plugins do external I/O and can fail on a downstream outage.
    Link aggregates and struct reducers are isolated the same way.
    """
    logger.exception(
        "derived property %r failed, skipping it for this row",
        property_name,
        exc_info=exc,
    )


_AGGREGATE_FAILED = object()


def _combine_fk_aggregate(aggregate: str, parent_ids: list[str], grouped: list, marked_rows: list, allowed_ids: set[str]) -> dict:
    by_parent: dict[str, dict] = {}
    for row in grouped:
        by_parent[str(row["parent_id"])] = {
            "n": row["n"],
            "total": row["total"],
            "min_v": row["min_v"],
            "max_v": row["max_v"],
            "numeric_n": row["numeric_n"],
            "bad": row["bad"],
        }
    for row in marked_rows:
        if str(row["instance_id"]) not in allowed_ids:
            continue
        slot = by_parent.setdefault(
            str(row["parent_id"]),
            {"n": 0, "total": None, "min_v": None, "max_v": None, "numeric_n": 0, "bad": 0},
        )
        slot["n"] += 1
        if aggregate == "count" or row["value"] is None:
            continue
        try:
            number = _decimal(row["value"])
        except (InvalidOperation, ValueError):
            slot["bad"] += 1
            continue
        slot["numeric_n"] += 1
        slot["total"] = (slot["total"] or Decimal(0)) + number
        slot["min_v"] = number if slot["min_v"] is None else min(slot["min_v"], number)
        slot["max_v"] = number if slot["max_v"] is None else max(slot["max_v"], number)

    result: dict[str, Any] = {}
    for parent_id in parent_ids:
        slot = by_parent.get(parent_id)
        if aggregate == "count":
            result[parent_id] = 0 if slot is None else slot["n"]
            continue
        if slot is None:
            continue
        if slot["bad"]:
            result[parent_id] = _AGGREGATE_FAILED
            continue
        if not slot["numeric_n"]:
            continue
        if aggregate == "sum":
            result[parent_id] = slot["total"]
        elif aggregate == "avg":
            result[parent_id] = slot["total"] / Decimal(slot["numeric_n"])
        elif aggregate == "min":
            result[parent_id] = slot["min_v"]
        elif aggregate == "max":
            result[parent_id] = slot["max_v"]
    return result


async def _masked_for(principal: Principal, object_type_urn: str, column: str) -> bool:
    from . import policy

    classifications = await ontology.get_property_classifications(core.pool, object_type_urn)
    level = classifications.get(column)
    return level in policy.PROTECTED_LEVELS and not await policy.level_visible(principal, level)


async def _precompute_fk_aggregates(
    entries: dict, object_type_name: str, rows: list[dict], principal: Principal, *,
    relation_types: list[dict], property_mapping_cache: dict[str, dict],
) -> dict[str, dict]:
    """Single-hop foreign-key aggregates for the whole page, one query per property."""
    parent_ids = [str(row[serving_store.PK_KEY]) for row in rows if row.get(serving_store.PK_KEY) is not None]
    if not parent_ids:
        return {}
    out: dict[str, dict] = {}
    for property_name, rule in entries.items():
        aggregate = rule.get("aggregate")
        if aggregate not in {"count", "sum", "avg", "min", "max"}:
            continue
        path = _link_aggregate_path(rule)
        if len(path) != 1:
            continue
        relation = core._find_relation_by_link_name(relation_types, object_type_name, path[0])
        if relation is None or (relation.get("storage_kind") or "foreign_key") != "foreign_key":
            continue
        source_name = relation["source_object_type_urn"].rsplit(":", 1)[-1]
        target_name = relation["target_object_type_urn"].rsplit(":", 1)[-1]
        if object_type_name != target_name or source_name == object_type_name:
            continue
        source_urn = relation["source_object_type_urn"]
        mapping = property_mapping_cache.get(source_urn)
        if mapping is None:
            definition = await ontology.get_object_type(core.pool, source_urn)
            if definition is None:
                continue
            mapping = definition["property_mapping"]
            property_mapping_cache[source_urn] = mapping
        fk_column = mapping.get(relation.get("source_property"))
        if not fk_column:
            continue
        # Unreadable children, or a value the caller would see masked, go
        # through the per-row path, which applies both.
        if not await core._is_authorized_read(principal, source_urn):
            continue
        value_column = None
        if aggregate != "count":
            value_column = mapping.get(rule.get("property"))
            if not value_column:
                continue
            if await _masked_for(principal, source_urn, value_column):
                continue
        grouped, marked = await serving_store.aggregate_fk_children(
            core.pool,
            child_object_type=source_name,
            tenant_id=principal.tenant_id,
            child_object_type_urn=source_urn,
            fk_column=fk_column,
            fk_property=relation["source_property"],
            parent_ids=parent_ids,
            value_column=value_column,
            value_property=rule.get("property") if value_column else None,
        )
        allowed: set[str] = set()
        for row in marked:
            markings = row["markings"]
            if isinstance(markings, str):
                markings = json.loads(markings)
            if markings and await core._authorize_markings(principal, markings):
                allowed.add(str(row["instance_id"]))
        out[property_name] = _combine_fk_aggregate(aggregate, parent_ids, grouped, marked, allowed)
    return out


async def _call_functions(
    resolved: dict[str, dict], rows: list[dict], property_mapping: dict, *, tenant_id: str
) -> dict[str, dict[int, dict]]:
    """`{property: {row index: {"ok": output} | {"error": msg}}}` — one sandboxed
    call per Function for the whole page. A row missing a required input is
    left out (not computed, not a failure)."""
    translated = [{prop: row.get(col) for prop, col in property_mapping.items()} for row in rows]
    out: dict[str, dict[int, dict]] = {}
    for property_name, registration in resolved.items():
        required = (registration["manifest"].get("input_schema") or {}).get("required", [])
        indexes = [i for i, inputs in enumerate(translated) if all(inputs.get(f) is not None for f in required)]
        try:
            outcomes = await function_registry.call_many(
                registration, [translated[i] for i in indexes], tenant_id=tenant_id
            )
        except Exception as exc:
            outcomes = [{"error": f"{type(exc).__name__}: {exc}"} for _ in indexes]
        out[property_name] = dict(zip(indexes, outcomes))
    return out


async def _apply_derived_properties(object_type_urn: str, rows: list[dict], principal: Principal) -> list[dict]:
    """Read-time computation of every `derived_properties` entry — a
    plain string is a Function plugin invocation (the original,
    unchanged shape); a `{"kind": "link_aggregate", ...}` dict is a
    reducer over a RelationType (`_compute_link_aggregate`); a
    `{"kind": "struct_reducer", ...}` dict is a reducer over one of this
    ObjectType's own array properties (`_compute_struct_reducer`) —
    The other two real "derived property" mechanisms. All three
    translate their inputs to *ontology* property names via `property_mapping`
    (not the raw source-column keys `resolver.py`/`serving_store.py`
    return — an ontology-level concept shouldn't need to know storage
    column names, except `struct_reducer`, which reads its own array
    property's already-parsed value directly off the row).
    If a Function's required input was masked to `None` by
    `_mask_confidential_properties`, that derived property is skipped
    entirely rather than computed from a missing value — never a
    misleading default silently leaking a shape of the masked data.
    A derived property that fails to compute (plugin error, missing or
    inactive Function) is left absent and named in `_failedDerivedFields`,
    so callers can tell a failure from an empty value.
    Plugin lookups happen once per declared derived property, not once
    per row; a `link_aggregate`'s RelationType registry is likewise
    fetched at most once per call, not once per row.
    """
    if not rows:
        return rows
    object_type = await ontology.get_object_type(core.pool, object_type_urn)
    derived = (object_type.get("derived_properties") or {}) if object_type else {}
    if not derived:
        return rows
    property_mapping = object_type["property_mapping"]
    object_type_name = object_type_urn.rsplit(":", 1)[-1]

    function_entries = {name: value for name, value in derived.items() if isinstance(value, str)}
    link_aggregate_entries = {
        name: value for name, value in derived.items() if isinstance(value, dict) and value.get("kind") == "link_aggregate"
    }
    struct_reducer_entries = {
        name: value for name, value in derived.items() if isinstance(value, dict) and value.get("kind") == "struct_reducer"
    }

    resolved: dict[str, dict] = {}
    unresolved: list[str] = []
    for property_name, function_name in function_entries.items():
        registration = await function_registry.find_active_function_by_name(
            core.pool, ontology.tenant_of(object_type_urn), function_name
        )
        if registration is not None:
            resolved[property_name] = registration
        else:
            logger.warning(
                "derived property %r: no active function %r for %s, skipping it",
                property_name, function_name, object_type_urn,
            )
            unresolved.append(property_name)

    relation_types = await ontology.list_relation_types(core.pool, principal.tenant_id) if link_aggregate_entries else []
    authorized_types = {object_type_name}
    property_mapping_cache: dict[str, dict] = {}
    neighbor_property_mapping_cache: dict[str, dict] = {}
    precomputed = await _precompute_fk_aggregates(
        link_aggregate_entries, object_type_name, rows, principal, relation_types=relation_types,
        property_mapping_cache=property_mapping_cache,
    )

    # Through core: replacing core._compute_link_aggregate replaces what
    # runs for the page.
    link_values: dict[str, Any] = {}
    for property_name, rule in link_aggregate_entries.items():
        if property_name in precomputed:
            link_values[property_name] = precomputed[property_name]
            continue
        try:
            link_values[property_name] = await core._compute_link_aggregate(
                rule, object_type_name, rows, principal,
                relation_types=relation_types, authorized_types=authorized_types,
                property_mapping_cache=property_mapping_cache,
                neighbor_property_mapping_cache=neighbor_property_mapping_cache,
            )
        except Exception as exc:
            _skip_derived_property(property_name, exc)
            link_values[property_name] = _AGGREGATE_FAILED

    function_outcomes = await _call_functions(
        resolved, rows, property_mapping, tenant_id=ontology.tenant_of(object_type_urn)
    )

    result_rows = []
    for index, row in enumerate(rows):
        row = dict(row)
        failed = list(unresolved)
        for property_name, outcomes in function_outcomes.items():
            outcome = outcomes.get(index)
            if outcome is None:
                continue
            if "error" in outcome:
                _skip_derived_property(property_name, RuntimeError(outcome["error"]))
                failed.append(property_name)
                continue
            output = outcome["ok"]
            if isinstance(output, dict) and property_name in output:
                row[property_name] = output[property_name]
        for property_name in link_aggregate_entries:
            values = link_values.get(property_name)
            if values is _AGGREGATE_FAILED:
                failed.append(property_name)
                continue
            value = values.get(str(row.get(serving_store.PK_KEY)))
            if value is _AGGREGATE_FAILED:
                failed.append(property_name)
            elif value is not None:
                row[property_name] = value
        for property_name, rule in struct_reducer_entries.items():
            try:
                value = core._compute_struct_reducer(rule, object_type, row)
            except Exception as exc:
                _skip_derived_property(property_name, exc)
                failed.append(property_name)
                continue
            if value is not None:
                row[property_name] = value
        if failed:
            row["_failedDerivedFields"] = failed
        result_rows.append(row)
    return result_rows
