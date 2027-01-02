"""Execution engine — ExecutionPlan execution via DuckDB and execution adapters.

Handles point filtering, counting, group-by aggregation, and joins with plan-hash caching.

A plan reads a pinned Iceberg snapshot of each dataset, seen as reads see
it: Knowledge's own state is laid over the snapshot first — deleted
instances and instances whose markings the caller does not hold are
removed, pending Action edits replace stored values, instances an Action
created are added, and link writes are applied to bridge tables. That
overlay is part of the plan (and of its hash), so a cached result is only
ever served to a caller who sees the same overlay, and a replay re-applies
the same one.
"""

from __future__ import annotations

import ast
import asyncio
import functools
import hashlib
import json
from pathlib import Path
from typing import Iterable, Optional

import asyncpg
import duckdb
import pyarrow as pa
import pyarrow.compute as pc

from holon_common.sql_ident import quote_identifier

from . import catalog, execution_adapter_registry, ontology, resolver, serving_store

_VALID_OPERATIONS = ("filter", "count", "group_by", "join")
_VALID_AGGREGATE_FUNCTIONS = ("count", "sum", "avg", "min", "max")


# The functions whose code decides what a plan returns. Their syntax tree
# (not comments, docstrings or layout) and the DuckDB/pyarrow versions make
# up the engine version in every plan hash, so a change to how a result is
# computed never serves a result cached by the previous engine.
_RESULT_FUNCTIONS = {
    "execution.py": (
        "build_overlay", "build_link_overlay", "_with_rows", "_apply_overlay", "_cast_like",
        "_apply_link_overlay", "_scan", "_execute_duckdb_operation", "_execute_duckdb_join",
        "_execute_duckdb_bridged_join", "_overlay_adapter_rows",
    ),
    "resolver.py": ("scan_at",),
}


def _without_docstring(node: ast.AST) -> ast.AST:
    body = getattr(node, "body", None)
    if body and isinstance(body[0], ast.Expr) and isinstance(getattr(body[0], "value", None), ast.Constant) \
            and isinstance(body[0].value.value, str):
        node.body = body[1:] or [ast.Pass()]
    return node


@functools.lru_cache(maxsize=1)
def engine_version() -> str:
    digest = hashlib.sha256(f"duckdb={duckdb.__version__};pyarrow={pa.__version__}".encode())
    here = Path(__file__).resolve().parent
    for filename, names in sorted(_RESULT_FUNCTIONS.items()):
        tree = ast.parse((here / filename).read_text())
        found = {
            node.name: node for node in tree.body
            if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef)) and node.name in names
        }
        missing = set(names) - set(found)
        if missing:
            raise RuntimeError(f"engine version: {filename} no longer defines {sorted(missing)}")
        for name in names:
            digest.update(ast.dump(_without_docstring(found[name])).encode())
    return digest.hexdigest()[:16]


def _compute_plan_hash(*, object_type_urn: str, operation: str, **operation_fields) -> str:
    canonical = json.dumps(
        {"engine": engine_version(), "object_type_urn": object_type_urn, "operation": operation, **operation_fields},
        sort_keys=True, default=str,
    )
    return hashlib.sha256(canonical.encode()).hexdigest()


def _json_default(o: object) -> str:
    """ISO 8601 for temporal values (matches FastAPI's own serialization of
    the fresh path), str() for everything else (Decimal & co)."""
    isoformat = getattr(o, "isoformat", None)
    return isoformat() if callable(isoformat) else str(o)


async def build_overlay(
    pool: asyncpg.Pool, principal, definition: dict, *, properties: Optional[Iterable[str]] = None
) -> dict:
    """Knowledge's state for one ObjectType, as `principal` may see it.

    `properties` limits the edits to those properties, for an operation
    that reads no other column: other edits cannot change its result, and
    would only grow the plan and invalidate its cache. None loads them all.
    """
    from . import core

    tenant_id = principal.tenant_id
    name = definition["name"]
    mapping = definition.get("property_mapping") or {}
    tombstoned = await serving_store.list_tombstoned_ids(pool, name, tenant_id)

    blocked: set[str] = set()
    decisions: dict[str, bool] = {}
    for row in await pool.fetch(
        "SELECT instance_id, markings FROM instance_marking "
        "WHERE object_type_urn = $1 AND tenant_id = $2 AND markings <> '[]'::jsonb",
        definition["urn"], tenant_id,
    ):
        markings = row["markings"]
        if isinstance(markings, str):
            markings = json.loads(markings)
        key = json.dumps(sorted(markings))
        if key not in decisions:
            decisions[key] = await core._authorize_markings(principal, markings)
        if not decisions[key]:
            blocked.add(row["instance_id"])

    exclude = tombstoned | blocked
    edits: dict[str, dict] = {}
    edit_query = (
        "SELECT instance_id, property_name, property_value FROM object_instance_edit "
        "WHERE tenant_id = $1 AND object_type = $2"
    )
    edit_args: list = [tenant_id, name]
    if properties is not None:
        edit_query += " AND property_name = ANY($3::text[])"
        edit_args.append(sorted({p for p in properties if p}))
    for row in await pool.fetch(edit_query, *edit_args):
        if row["instance_id"] in exclude:
            continue
        value = row["property_value"]
        if isinstance(value, str):
            value = json.loads(value)
        edits.setdefault(row["instance_id"], {})[mapping.get(row["property_name"]) or row["property_name"]] = value

    extra = []
    for row in await pool.fetch(
        "SELECT instance_id, data FROM object_instance WHERE tenant_id = $1 AND object_type = $2 "
        "AND source_snapshot_id = $3 ORDER BY instance_id",
        tenant_id, name, serving_store.ACTION_CREATED_SNAPSHOT,
    ):
        if row["instance_id"] in exclude:
            continue
        data = row["data"]
        if isinstance(data, str):
            data = json.loads(data)
        extra.append({**data, **edits.pop(row["instance_id"], {})})

    return {
        "object_type": name,
        "pk": ontology.primary_key_column(definition),
        "exclude": sorted(exclude),
        "blocked": sorted(blocked),
        "edits": {key: edits[key] for key in sorted(edits)},
        "extra": extra,
    }


async def build_link_overlay(pool: asyncpg.Pool, tenant_id: str, relation_urn: str, src_col: str, tgt_col: str) -> dict:
    """Link writes on a join_dataset or object_backed relation."""
    from . import link_overlays

    overlays = await link_overlays.list_overlays(pool, tenant_id=tenant_id, relation_urn=relation_urn)
    return {
        "src": src_col,
        "tgt": tgt_col,
        "remove": sorted([str(o["source_id"]), str(o["target_id"])] for o in overlays if o["op"] == "delete"),
        "add": sorted([str(o["source_id"]), str(o["target_id"])] for o in overlays if o["op"] == "add"),
    }


def _with_rows(arrow: pa.Table, rows: list[dict]) -> pa.Table:
    if not rows:
        return arrow
    columns = arrow.schema.names
    try:
        added = pa.Table.from_pylist([{c: r.get(c) for c in columns} for r in rows], schema=arrow.schema)
    except (pa.ArrowInvalid, pa.ArrowTypeError) as exc:
        raise ValueError(f"an edited or Action-created value does not fit the dataset schema: {exc}") from exc
    return pa.concat_tables([arrow, added])


def _apply_overlay(arrow: pa.Table, overlay: Optional[dict]) -> pa.Table:
    if not overlay:
        return arrow
    pk = overlay["pk"]
    if pk not in arrow.column_names:
        raise ValueError(f"primary key column {pk!r} is not in the dataset")
    exclude = set(overlay["exclude"])
    edits = overlay["edits"]
    extra = [row for row in overlay["extra"] if str(row.get(serving_store.PK_KEY)) not in exclude]
    replaced = exclude | set(edits) | {str(row.get(serving_store.PK_KEY)) for row in extra}
    ids = pc.cast(arrow[pk], pa.string())
    keep = pc.is_valid(ids)
    edited_rows: list[dict] = []
    if replaced:
        is_replaced = pc.fill_null(pc.is_in(ids, value_set=pa.array(sorted(replaced), pa.string())), False)
        keep = pc.and_(keep, pc.invert(is_replaced))
        edited_ids = sorted(set(edits) - exclude)
        if edited_ids:
            is_edited = pc.fill_null(pc.is_in(ids, value_set=pa.array(edited_ids, pa.string())), False)
            for row in arrow.filter(is_edited).to_pylist():
                row.update(edits.get(str(row[pk]), {}))
                edited_rows.append(row)
    return _with_rows(arrow.filter(keep), edited_rows + extra)


def _cast_like(arrow_type: pa.DataType, value: str):
    if pa.types.is_integer(arrow_type):
        return int(value)
    if pa.types.is_floating(arrow_type):
        return float(value)
    return value


def _apply_link_overlay(arrow: pa.Table, links: Optional[dict]) -> pa.Table:
    if not links:
        return arrow
    src, tgt = links["src"], links["tgt"]
    if links["remove"]:
        pairs = pc.binary_join_element_wise(
            pc.cast(arrow[src], pa.string()), pc.cast(arrow[tgt], pa.string()), "\x1f"
        )
        removed = pa.array(["\x1f".join(pair) for pair in links["remove"]], pa.string())
        arrow = arrow.filter(pc.invert(pc.fill_null(pc.is_in(pairs, value_set=removed), False)))
    added = []
    for source_id, target_id in links["add"]:
        row = {src: source_id, tgt: target_id}
        added.append({c: _cast_like(arrow.schema.field(c).type, row[c]) for c in row})
    return _with_rows(arrow, added)


def _scan(dataset_name: str, snapshot_id: Optional[int], iceberg_config: dict, overlay=None, links=None) -> pa.Table:
    arrow = resolver.scan_at(dataset_name, snapshot_id=snapshot_id, **iceberg_config).to_arrow()
    return _apply_link_overlay(_apply_overlay(arrow, overlay), links)


def _execute_duckdb_operation(
    dataset_name: str,
    source_column: str,
    filter_value: str,
    operation: str,
    iceberg_config: dict,
    *,
    snapshot_id: Optional[int] = None,
    aggregate_source_column: Optional[str] = None,
    aggregate_function: str = "count",
    overlay: Optional[dict] = None,
):
    """The synchronous half of the DuckDB adapter, run through
    `asyncio.to_thread` by its callers below, over the snapshot with the
    overlay applied. `operation="count"` returns a single `{"count": N}`;
    `operation="group_by"` reuses `source_column` as the group-by column and
    returns one `{"group": ..., "aggregate": ...}` row per group.
    """
    arrow_table = _scan(dataset_name, snapshot_id, iceberg_config, overlay)
    con = duckdb.connect()
    con.register("t", arrow_table)
    src = quote_identifier(source_column)
    if operation == "count":
        (count,) = con.execute(f"SELECT COUNT(*) FROM t WHERE {src} = ?", [filter_value]).fetchone()
        return {"count": count}
    if operation == "group_by":
        agg_expr = "COUNT(*)" if aggregate_function == "count" else f"{aggregate_function.upper()}({quote_identifier(aggregate_source_column)})"
        query = f"SELECT {src} AS group_value, {agg_expr} AS aggregate_value FROM t GROUP BY {src} ORDER BY {src}"
        rows = con.execute(query).to_arrow_table().to_pylist()
        return [{"group": row["group_value"], "aggregate": row["aggregate_value"]} for row in rows]
    return con.execute(f"SELECT * FROM t WHERE {src} = ? ORDER BY ALL", [filter_value]).to_arrow_table().to_pylist()


def _execute_duckdb_join(
    source_dataset_name: str,
    source_join_column: str,
    source_columns: list[str],
    target_dataset_name: str,
    target_id_column: str,
    target_columns: list[str],
    iceberg_config: dict,
    *,
    source_snapshot_id: Optional[int] = None,
    target_snapshot_id: Optional[int] = None,
    source_overlay: Optional[dict] = None,
    target_overlay: Optional[dict] = None,
):
    """Foreign-key join: `s.fk = t.pk`, every column prefixed `s_`/`t_` so
    same-named columns on both sides cannot collide."""
    source_arrow = _scan(source_dataset_name, source_snapshot_id, iceberg_config, source_overlay)
    target_arrow = _scan(target_dataset_name, target_snapshot_id, iceberg_config, target_overlay)
    con = duckdb.connect()
    con.register("s", source_arrow)
    con.register("t", target_arrow)
    source_select = ", ".join(f's.{quote_identifier(col)} AS "s_{col}"' for col in source_columns)
    target_select = ", ".join(f't.{quote_identifier(col)} AS "t_{col}"' for col in target_columns)
    query = (
        f"SELECT {source_select}, {target_select} FROM s "
        f"JOIN t ON s.{quote_identifier(source_join_column)} = t.{quote_identifier(target_id_column)} "
        "ORDER BY ALL"
    )
    return con.execute(query).to_arrow_table().to_pylist()


def _execute_duckdb_bridged_join(
    source_dataset_name: str,
    source_id_column: str,
    source_columns: list[str],
    bridge_dataset_name: str,
    bridge_source_column: str,
    bridge_target_column: str,
    target_dataset_name: str,
    target_id_column: str,
    target_columns: list[str],
    iceberg_config: dict,
    *,
    source_snapshot_id: Optional[int] = None,
    bridge_snapshot_id: Optional[int] = None,
    target_snapshot_id: Optional[int] = None,
    source_overlay: Optional[dict] = None,
    bridge_overlay: Optional[dict] = None,
    bridge_links: Optional[dict] = None,
    target_overlay: Optional[dict] = None,
):
    """M:N join via a bridge table (join_dataset) or mid ObjectType
    dataset (object_backed): ``s.pk = bridge.src AND bridge.tgt = t.pk``.
    Result shape matches FK join (`s_` / `t_` prefixes) so masking stays
    identical.
    """
    source_arrow = _scan(source_dataset_name, source_snapshot_id, iceberg_config, source_overlay)
    bridge_arrow = _scan(bridge_dataset_name, bridge_snapshot_id, iceberg_config, bridge_overlay, bridge_links)
    target_arrow = _scan(target_dataset_name, target_snapshot_id, iceberg_config, target_overlay)
    con = duckdb.connect()
    con.register("s", source_arrow)
    con.register("j", bridge_arrow)
    con.register("t", target_arrow)
    source_select = ", ".join(f's.{quote_identifier(col)} AS "s_{col}"' for col in source_columns)
    target_select = ", ".join(f't.{quote_identifier(col)} AS "t_{col}"' for col in target_columns)
    query = (
        f"SELECT {source_select}, {target_select} FROM s "
        f"JOIN j ON s.{quote_identifier(source_id_column)} = j.{quote_identifier(bridge_source_column)} "
        f"JOIN t ON j.{quote_identifier(bridge_target_column)} = t.{quote_identifier(target_id_column)} "
        "ORDER BY ALL"
    )
    return con.execute(query).to_arrow_table().to_pylist()


def _dataset_name(dataset_urn: str) -> str:
    return dataset_urn.rsplit(":", 1)[-1]


async def _latest_version(
    pool: asyncpg.Pool, dataset_urn: str, what: str, *, tenant_id: str | None = None
) -> tuple[str, Optional[int]]:
    """The latest catalogued version and its snapshot: a plan reads that
    snapshot, not whatever the table holds now, so its hash and replay agree."""
    version_urn = await catalog.latest_dataset_version_urn(pool, dataset_urn, tenant_id=tenant_id)
    if version_urn is None:
        raise ValueError(f"{what} has never been synced — nothing to execute against")
    version = await catalog.get_dataset_version_by_urn(pool, version_urn)
    if version is None:
        raise ValueError(f"{what} has never been synced — nothing to execute against")
    return version_urn, version["snapshot_id"]


_FRESHNESS_KEYS = ("materializedAt", "sourceLagSeconds", "degraded")


async def _overlay_adapter_rows(
    pool: asyncpg.Pool, tenant_id: str, object_type: str, overlay: dict, column: str, value, rows: list[dict]
) -> list[dict]:
    """An adapter's `column = value` rows, seen through the overlay: hidden
    and replaced instances go, and edited or Action-created ones that match
    after the overlay come back."""
    pk = overlay["pk"]
    exclude = set(overlay["exclude"])
    edits = overlay["edits"]
    extra = [row for row in overlay["extra"] if str(row.get(serving_store.PK_KEY)) not in exclude]

    def key(row: dict):
        found = row.get(pk, row.get(serving_store.PK_KEY))
        return None if found is None else str(found)

    replaced = exclude | set(edits) | {str(row.get(serving_store.PK_KEY)) for row in extra}
    kept = [row for row in rows if key(row) is not None and key(row) not in replaced]
    edited = await serving_store.get_instances(pool, object_type, tenant_id, sorted(set(edits) - exclude))
    candidates = [
        {**{k: v for k, v in row.items() if k not in _FRESHNESS_KEYS}, **edits[serving_store.instance_key(row)]}
        for row in edited
    ] + extra
    return kept + [row for row in candidates if str(row.get(column)) == str(value)]


async def get_or_execute(
    pool: asyncpg.Pool,
    iceberg_config: dict,
    *,
    tenant_id: str,
    object_type_name: str,
    object_type_urn: str,
    property_mapping: dict,
    overlays: dict,
    operation: str = "filter",
    filter_property: Optional[str] = None,
    filter_value: Optional[str] = None,
    group_by_property: Optional[str] = None,
    aggregate_property: Optional[str] = None,
    aggregate_function: str = "count",
    relation_name: Optional[str] = None,
    join_source_property: Optional[str] = None,
    target_object_type_name: Optional[str] = None,
    target_property_mapping: Optional[dict] = None,
    storage_kind: str = "foreign_key",
    bridge_dataset_urn: Optional[str] = None,
    bridge_source_column: Optional[str] = None,
    bridge_target_column: Optional[str] = None,
    source_id_column: Optional[str] = None,
) -> dict:
    """`overlays` holds `source` (always), `target` for a join, and for a
    bridged join `bridge` (mid ObjectType overlay, object_backed only) and
    `links` (link writes) — see `build_overlay` / `build_link_overlay`."""
    if operation not in _VALID_OPERATIONS:
        raise ValueError(f"unknown operation {operation!r} (must be one of {_VALID_OPERATIONS})")
    iceberg_config = {**iceberg_config, "tenant_id": tenant_id}

    object_type_row = await ontology.get_object_type(pool, object_type_urn)
    if object_type_row is None:
        raise ValueError(f"unknown ObjectType: {object_type_name}")
    dataset_name = _dataset_name(object_type_row["source_dataset_urn"])
    dataset_version_urn, snapshot_id = await _latest_version(
        pool, object_type_row["source_dataset_urn"], object_type_name, tenant_id=tenant_id
    )

    target_dataset_name = target_dataset_version_urn = target_id_column = None
    bridge_dataset_name = bridge_dataset_version_urn = None
    target_snapshot_id = bridge_snapshot_id = None
    aggregate_source_column = None
    source_column = None

    if operation in ("filter", "count"):
        if filter_property not in property_mapping:
            raise ValueError(f"unknown property {filter_property!r} on {object_type_name} (known: {sorted(property_mapping)})")
        source_column = property_mapping[filter_property]
        hash_fields = {"dataset_version_urn": dataset_version_urn, "filter_property": filter_property, "filter_value": filter_value}

    elif operation == "group_by":
        if group_by_property not in property_mapping:
            raise ValueError(f"unknown property {group_by_property!r} on {object_type_name} (known: {sorted(property_mapping)})")
        if aggregate_function not in _VALID_AGGREGATE_FUNCTIONS:
            raise ValueError(f"unknown aggregate_function {aggregate_function!r} (must be one of {_VALID_AGGREGATE_FUNCTIONS})")
        source_column = property_mapping[group_by_property]
        if aggregate_function != "count":
            if not aggregate_property or aggregate_property not in property_mapping:
                raise ValueError(
                    f"aggregate_function {aggregate_function!r} requires a known aggregate_property on {object_type_name}"
                )
            aggregate_source_column = property_mapping[aggregate_property]
        hash_fields = {
            "dataset_version_urn": dataset_version_urn,
            "group_by_property": group_by_property,
            "aggregate_property": aggregate_property,
            "aggregate_function": aggregate_function,
        }

    else:  # join
        if not relation_name or not target_object_type_name or not target_property_mapping:
            raise ValueError(
                "join requires relation_name, target_object_type_name, and target_property_mapping"
            )
        target_object_type_row = await ontology.get_object_type_by_name(
            pool, tenant_id, target_object_type_name
        )
        if target_object_type_row is None:
            raise ValueError(f"unknown ObjectType: {target_object_type_name}")
        target_dataset_name = _dataset_name(target_object_type_row["source_dataset_urn"])
        target_dataset_version_urn, target_snapshot_id = await _latest_version(
            pool, target_object_type_row["source_dataset_urn"], target_object_type_name, tenant_id=tenant_id
        )
        target_id_column = ontology.primary_key_column(target_object_type_row)

        kind = storage_kind or "foreign_key"
        if kind == "foreign_key":
            if not join_source_property:
                raise ValueError("foreign_key join requires join_source_property")
            if join_source_property not in property_mapping:
                raise ValueError(
                    f"unknown property {join_source_property!r} on {object_type_name} (known: {sorted(property_mapping)})"
                )
            source_column = property_mapping[join_source_property]
            hash_fields = {
                "dataset_version_urn": dataset_version_urn,
                "relation_name": relation_name,
                "storage_kind": kind,
                "join_source_property": join_source_property,
                "target_object_type": target_object_type_name,
                "target_dataset_version_urn": target_dataset_version_urn,
            }
        elif kind in ("join_dataset", "object_backed"):
            if not bridge_dataset_urn or not bridge_source_column or not bridge_target_column or not source_id_column:
                raise ValueError(
                    f"{kind} join requires a bridge dataset, bridge_source_column, "
                    "bridge_target_column, and source_id_column"
                )
            bridge_dataset_name = _dataset_name(bridge_dataset_urn)
            bridge_dataset_version_urn, bridge_snapshot_id = await _latest_version(
                pool, bridge_dataset_urn, f"bridge dataset {bridge_dataset_name!r}", tenant_id=tenant_id
            )
            source_column = source_id_column
            hash_fields = {
                "dataset_version_urn": dataset_version_urn,
                "relation_name": relation_name,
                "storage_kind": kind,
                "bridge_dataset_name": bridge_dataset_name,
                "bridge_source_column": bridge_source_column,
                "bridge_target_column": bridge_target_column,
                "source_id_column": source_id_column,
                "bridge_dataset_version_urn": bridge_dataset_version_urn,
                "target_object_type": target_object_type_name,
                "target_dataset_version_urn": target_dataset_version_urn,
            }
        else:
            raise ValueError(f"unsupported join storage_kind: {kind!r}")

    hash_fields["overlays"] = overlays
    plan_hash = _compute_plan_hash(object_type_urn=object_type_urn, operation=operation, **hash_fields)

    cached = await pool.fetchrow("SELECT plan, result, row_count FROM execution_run WHERE plan_hash = $1", plan_hash)
    if cached is not None:
        await pool.execute("UPDATE execution_run SET cache_hits = cache_hits + 1 WHERE plan_hash = $1", plan_hash)
        plan = json.loads(cached["plan"])
        result = json.loads(cached["result"])
        if operation == "count":
            return {"planId": plan["plan_id"], "planHash": plan_hash, "cached": True, "count": result["count"]}
        return {
            "planId": plan["plan_id"],
            "planHash": plan_hash,
            "cached": True,
            "rowCount": cached["row_count"],
            "results": result,
        }

    # An active execution adapter plugin replaces the built-in DuckDB adapter
    # for `filter`/`count`; its rows then get the same overlay. A count is
    # computed from the overlaid rows, so the adapter is asked to filter.
    source_overlay = overlays["source"]
    adapter_entry_point = (
        await execution_adapter_registry.find_active_adapter_for_object_type(pool, tenant_id, object_type_name)
        if operation in ("filter", "count")
        else None
    )
    if adapter_entry_point is not None:
        from . import plugin_sandbox

        checksum = await execution_adapter_registry.find_active_adapter_checksum(pool, tenant_id, object_type_name)
        adapter_rows = await plugin_sandbox.execute(
            adapter_entry_point,
            tenant_id=tenant_id,
            checksum=checksum,
            object_type=object_type_name,
            filter_property=filter_property,
            filter_value=filter_value,
            operation="filter",
        )
        rows = await _overlay_adapter_rows(
            pool, tenant_id, object_type_name, source_overlay, source_column, filter_value, list(adapter_rows or [])
        )
        raw_result = {"count": len(rows)} if operation == "count" else rows
    elif operation == "join":
        kind = storage_kind or "foreign_key"
        if kind == "foreign_key":
            raw_result = await asyncio.to_thread(
                _execute_duckdb_join,
                dataset_name, source_column, list(property_mapping.values()),
                target_dataset_name, target_id_column, list(target_property_mapping.values()),
                iceberg_config,
                source_snapshot_id=snapshot_id, target_snapshot_id=target_snapshot_id,
                source_overlay=source_overlay, target_overlay=overlays["target"],
            )
        else:
            raw_result = await asyncio.to_thread(
                _execute_duckdb_bridged_join,
                dataset_name, source_id_column, list(property_mapping.values()),
                bridge_dataset_name, bridge_source_column, bridge_target_column,
                target_dataset_name, target_id_column, list(target_property_mapping.values()),
                iceberg_config,
                source_snapshot_id=snapshot_id, bridge_snapshot_id=bridge_snapshot_id,
                target_snapshot_id=target_snapshot_id,
                source_overlay=source_overlay, bridge_overlay=overlays.get("bridge"),
                bridge_links=overlays.get("links"), target_overlay=overlays["target"],
            )
    else:
        raw_result = await asyncio.to_thread(
            _execute_duckdb_operation, dataset_name, source_column, filter_value, operation, iceberg_config,
            snapshot_id=snapshot_id, aggregate_source_column=aggregate_source_column, aggregate_function=aggregate_function,
            overlay=source_overlay,
        )

    # Normalize through JSON *once* and serve that exact form on both the
    # fresh and the cached path: a cache hit must be indistinguishable from
    # a fresh run.
    normalized = json.loads(json.dumps(raw_result, default=_json_default))

    plan_id = plan_hash[:16]
    plan = {
        "plan_id": plan_id,
        "object_type": object_type_name,
        "dataset_version_urn": dataset_version_urn,
        "source_column": source_column,
        "dataset_name": dataset_name,
        "operation": operation,
        # Everything `replay()` needs, frozen: it must not re-derive any of
        # this from the ontology's or Knowledge's *current* state.
        "filter_property": filter_property,
        "filter_value": filter_value,
        "group_by_property": group_by_property,
        "aggregate_property": aggregate_property,
        "aggregate_function": aggregate_function,
        "aggregate_source_column": aggregate_source_column,
        "relation_name": relation_name,
        "storage_kind": storage_kind if operation == "join" else None,
        "bridge_dataset_name": bridge_dataset_name,
        "bridge_source_column": bridge_source_column,
        "bridge_target_column": bridge_target_column,
        "bridge_dataset_version_urn": bridge_dataset_version_urn,
        "source_id_column": source_id_column,
        "target_object_type": target_object_type_name,
        "target_dataset_name": target_dataset_name,
        "target_dataset_version_urn": target_dataset_version_urn,
        "target_id_column": target_id_column,
        "source_columns": list(property_mapping.values()) if operation == "join" else None,
        "target_columns": list(target_property_mapping.values()) if operation == "join" else None,
        "overlays": overlays,
    }
    row_count = normalized["count"] if operation == "count" else len(normalized)
    await pool.execute(
        """
        INSERT INTO execution_run (plan_hash, tenant_id, plan, result, row_count)
        VALUES ($1, $2, $3::jsonb, $4::jsonb, $5)
        ON CONFLICT (plan_hash) DO NOTHING
        """,
        plan_hash,
        tenant_id,
        json.dumps(plan, default=_json_default),
        json.dumps(normalized),
        row_count,
    )

    if operation == "count":
        return {"planId": plan_id, "planHash": plan_hash, "cached": False, "count": normalized["count"]}
    return {"planId": plan_id, "planHash": plan_hash, "cached": False, "rowCount": len(normalized), "results": normalized}


def _same_result(left, right) -> bool:
    """Row order is not part of a result: plans stored before results were
    ordered must still replay as reproducible."""
    if isinstance(left, list) and isinstance(right, list):
        def key(row):
            return json.dumps(row, sort_keys=True, default=str)

        return sorted(map(key, left)) == sorted(map(key, right))
    return left == right


async def replay(pool: asyncpg.Pool, iceberg_config: dict, *, plan_hash: str, tenant_id: str) -> dict:
    """Re-executes a previously-run, frozen plan against the exact
    historical Iceberg snapshot(s) it pinned, with the overlay it froze —
    proving reproducibility rather than trivially matching because nothing
    changed since.
    """
    row = await pool.fetchrow("SELECT plan, result, tenant_id FROM execution_run WHERE plan_hash = $1", plan_hash)
    if row is None or row["tenant_id"] != tenant_id:
        raise ValueError(f"no execution_run found for plan_hash {plan_hash!r}")
    iceberg_config = {**iceberg_config, "tenant_id": tenant_id}

    plan = json.loads(row["plan"])
    original_result = json.loads(row["result"])
    operation = plan.get("operation", "filter")
    overlays = plan.get("overlays") or {}

    dataset_version = await catalog.get_dataset_version_by_urn(pool, plan["dataset_version_urn"])
    if dataset_version is None:
        raise ValueError(f"pinned dataset_version {plan['dataset_version_urn']!r} no longer exists")

    if operation == "join":
        target_dataset_version = await catalog.get_dataset_version_by_urn(pool, plan["target_dataset_version_urn"])
        if target_dataset_version is None:
            raise ValueError(f"pinned target dataset_version {plan['target_dataset_version_urn']!r} no longer exists")
        kind = plan.get("storage_kind") or "foreign_key"
        if kind in ("join_dataset", "object_backed"):
            bridge_version_urn = plan.get("bridge_dataset_version_urn")
            if not bridge_version_urn:
                raise ValueError("bridged join plan is missing bridge_dataset_version_urn")
            bridge_dataset_version = await catalog.get_dataset_version_by_urn(pool, bridge_version_urn)
            if bridge_dataset_version is None:
                raise ValueError(f"pinned bridge dataset_version {bridge_version_urn!r} no longer exists")
            raw_result = await asyncio.to_thread(
                _execute_duckdb_bridged_join,
                plan["dataset_name"],
                plan["source_id_column"] or plan["source_column"],
                plan["source_columns"],
                plan["bridge_dataset_name"],
                plan["bridge_source_column"],
                plan["bridge_target_column"],
                plan["target_dataset_name"],
                plan["target_id_column"],
                plan["target_columns"],
                iceberg_config,
                source_snapshot_id=dataset_version["snapshot_id"],
                bridge_snapshot_id=bridge_dataset_version["snapshot_id"],
                target_snapshot_id=target_dataset_version["snapshot_id"],
                source_overlay=overlays.get("source"),
                bridge_overlay=overlays.get("bridge"),
                bridge_links=overlays.get("links"),
                target_overlay=overlays.get("target"),
            )
        else:
            raw_result = await asyncio.to_thread(
                _execute_duckdb_join,
                plan["dataset_name"], plan["source_column"], plan["source_columns"],
                plan["target_dataset_name"], plan["target_id_column"], plan["target_columns"],
                iceberg_config,
                source_snapshot_id=dataset_version["snapshot_id"],
                target_snapshot_id=target_dataset_version["snapshot_id"],
                source_overlay=overlays.get("source"),
                target_overlay=overlays.get("target"),
            )
    else:
        raw_result = await asyncio.to_thread(
            _execute_duckdb_operation,
            plan["dataset_name"],
            plan["source_column"],
            plan["filter_value"],
            operation,
            iceberg_config,
            snapshot_id=dataset_version["snapshot_id"],
            aggregate_source_column=plan.get("aggregate_source_column"),
            aggregate_function=plan.get("aggregate_function") or "count",
            overlay=overlays.get("source"),
        )
    replayed_result = json.loads(json.dumps(raw_result, default=_json_default))

    return {
        "planHash": plan_hash,
        "reproducible": _same_result(replayed_result, original_result),
        "result": replayed_result,
        "originalResult": original_result,
    }
