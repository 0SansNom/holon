"""Serving Store — materialized instance caching and bi-temporal history."""

from __future__ import annotations

import json
import logging
import math
import re
from datetime import datetime, timezone
from typing import Optional

import asyncpg

logger = logging.getLogger("knowledge.serving_store")

PK_KEY = "__primaryKey"
ACTION_CREATED_SNAPSHOT = -1


def instance_key(row: dict) -> str:
    """The instance id: the ObjectType's primary-key value, stamped on every
    serving-store row at materialization."""
    value = row.get(PK_KEY)
    if value is None:
        raise KeyError(PK_KEY)
    return str(value)


def stamp_primary_keys(rows: list[dict], pk_column: str) -> tuple[list[dict], int]:
    """Rows with their primary-key value under `PK_KEY`; rows without one are
    dropped (an instance needs an id) and counted."""
    stamped: list[dict] = []
    for row in rows:
        value = row.get(pk_column)
        if value is None or value == "":
            continue
        stamped.append({**row, PK_KEY: value})
    return stamped, len(rows) - len(stamped)


def overlay_edits(row: dict, edits: dict, property_mapping: dict) -> dict:
    """Action edits are stored by property name; rows are keyed by source
    column. An edit lands on its property's column (or on the property name
    when it has no column)."""
    if not edits:
        return row
    merged = dict(row)
    for property_name, value in edits.items():
        merged[property_mapping.get(property_name) or property_name] = value
    return merged


async def load_edits(conn, object_type: str, tenant_id: str, instance_ids: list[str]) -> dict[str, dict]:
    """`{instance_id: {property_name: value}}` of pending Action edits."""
    if not instance_ids:
        return {}
    rows = await conn.fetch(
        "SELECT instance_id, property_name, property_value FROM object_instance_edit "
        "WHERE tenant_id = $1 AND object_type = $2 AND instance_id = ANY($3::text[])",
        tenant_id, object_type, [str(i) for i in instance_ids],
    )
    out: dict[str, dict] = {}
    for row in rows:
        value = row["property_value"]
        if isinstance(value, str):
            value = json.loads(value)
        out.setdefault(row["instance_id"], {})[row["property_name"]] = value
    return out

async def is_tombstoned(
    pool: asyncpg.Pool, object_type: str, tenant_id: str, instance_id
) -> bool:
    return bool(
        await pool.fetchval(
            "SELECT 1 FROM object_instance_tombstone WHERE tenant_id = $1 AND object_type = $2 AND instance_id = $3",
            tenant_id,
            object_type,
            str(instance_id),
        )
    )


async def list_tombstoned_ids(pool: asyncpg.Pool, object_type: str, tenant_id: str) -> set[str]:
    """Bulk tombstone lookup when filtering a collection that has no
    serving-store row to join through `NOT EXISTS` the way `list_instances`
    does — one query per collection instead of one per row.
    """
    rows = await pool.fetch(
        "SELECT instance_id FROM object_instance_tombstone WHERE tenant_id = $1 AND object_type = $2",
        tenant_id, object_type,
    )
    return {row["instance_id"] for row in rows}


MATERIALIZE_BATCH_SIZE = 1000


def _materialize_records(
    *, object_type: str, tenant_id: str, snapshot_id: int, rows: list[dict]
) -> list[tuple[str, str, str, str, int]]:
    """One tuple per instance: (object_type, tenant_id, instance_id, json, snapshot_id).

    Duplicate `id`s keep the last row: Postgres rejects two proposed rows
    for the same `ON CONFLICT` key in one `unnest` INSERT.
    """
    by_id: dict[str, tuple[str, str, str, str, int]] = {}
    for row in rows:
        instance_id = instance_key(row)
        by_id[instance_id] = (
            object_type,
            tenant_id,
            instance_id,
            json.dumps(row, default=str),
            snapshot_id,
        )
    if len(by_id) != len(rows):
        logger.warning(
            "object_type %s snapshot %s: collapsed %d duplicate id(s) (last row wins)",
            object_type,
            snapshot_id,
            len(rows) - len(by_id),
        )
    return list(by_id.values())


async def _upsert_records(conn: asyncpg.Connection, records: list[tuple[str, str, str, str, int]]) -> None:
    for offset in range(0, len(records), MATERIALIZE_BATCH_SIZE):
        chunk = records[offset : offset + MATERIALIZE_BATCH_SIZE]
        columns = [list(col) for col in zip(*chunk)]
        await conn.execute(
            """
            INSERT INTO object_instance_history (object_type, tenant_id, instance_id, data, source_snapshot_id)
            SELECT x.object_type, x.tenant_id, x.instance_id, x.data::jsonb, x.snapshot_id
            FROM unnest($1::text[], $2::text[], $3::text[], $4::text[], $5::bigint[])
                AS x(object_type, tenant_id, instance_id, data, snapshot_id)
            LEFT JOIN object_instance oi
              ON oi.object_type = x.object_type
             AND oi.tenant_id = x.tenant_id
             AND oi.instance_id = x.instance_id
            WHERE oi.instance_id IS NULL OR oi.data IS DISTINCT FROM x.data::jsonb
            """,
            *columns,
        )
        await conn.execute(
            """
            INSERT INTO object_instance (object_type, tenant_id, instance_id, data, source_snapshot_id, materialized_at)
            SELECT x.object_type, x.tenant_id, x.instance_id, x.data::jsonb, x.snapshot_id, now()
            FROM unnest($1::text[], $2::text[], $3::text[], $4::text[], $5::bigint[])
                AS x(object_type, tenant_id, instance_id, data, snapshot_id)
            ON CONFLICT (object_type, tenant_id, instance_id) DO UPDATE SET
                data = EXCLUDED.data,
                source_snapshot_id = EXCLUDED.source_snapshot_id,
                materialized_at = EXCLUDED.materialized_at
            """,
            *columns,
        )


async def materialize(
    conn: asyncpg.Connection, *, object_type: str, tenant_id: str, snapshot_id: int, rows: list[dict]
) -> None:
    """One whole snapshot in one call; see `materialize_batches`."""

    async def _once():
        yield rows

    await materialize_batches(
        conn, object_type=object_type, tenant_id=tenant_id, snapshot_id=snapshot_id, batches=_once()
    )


async def materialize_batches(
    conn: asyncpg.Connection, *, object_type: str, tenant_id: str, snapshot_id: int, batches
) -> int:
    """Upsert `object_instance` batch by batch, appending history only when a
    payload changed. Rows carry `PK_KEY` (see `stamp_primary_keys`).

    Every row this snapshot contains ends up stamped with `snapshot_id`; rows
    left on an older snapshot are then gone from the source and deleted —
    except instances an Action created that the source has not caught up
    with yet. Returns the number of rows written.
    """
    await _record_materialization(conn, object_type=object_type, tenant_id=tenant_id, snapshot_id=snapshot_id)
    written = 0
    async for rows in batches:
        records = _materialize_records(
            object_type=object_type, tenant_id=tenant_id, snapshot_id=snapshot_id, rows=rows
        )
        await _upsert_records(conn, records)
        written += len(records)
    await conn.execute(
        """
        INSERT INTO object_instance_history (object_type, tenant_id, instance_id, data, source_snapshot_id, deleted)
        SELECT oi.object_type, oi.tenant_id, oi.instance_id, '{}'::jsonb, $3, true
        FROM object_instance oi
        WHERE oi.object_type = $1 AND oi.tenant_id = $2
          AND oi.source_snapshot_id NOT IN ($3, $4)
        """,
        object_type, tenant_id, snapshot_id, ACTION_CREATED_SNAPSHOT,
    )
    await conn.execute(
        """
        DELETE FROM object_instance
        WHERE object_type = $1 AND tenant_id = $2 AND source_snapshot_id NOT IN ($3, $4)
        """,
        object_type, tenant_id, snapshot_id, ACTION_CREATED_SNAPSHOT,
    )
    return written


async def _record_materialization(
    conn: asyncpg.Connection, *, object_type: str, tenant_id: str, snapshot_id: int
) -> None:
    await conn.execute(
        """
        INSERT INTO object_type_materialization (object_type, tenant_id, source_snapshot_id, materialized_at)
        VALUES ($1, $2, $3, now())
        ON CONFLICT (object_type, tenant_id) DO UPDATE SET
            source_snapshot_id = EXCLUDED.source_snapshot_id,
            materialized_at = EXCLUDED.materialized_at
        """,
        object_type,
        tenant_id,
        snapshot_id,
    )


async def materialized_snapshot(pool, object_type: str, tenant_id: str) -> Optional[int]:
    return await pool.fetchval(
        "SELECT source_snapshot_id FROM object_type_materialization WHERE object_type = $1 AND tenant_id = $2",
        object_type,
        tenant_id,
    )


async def is_materialized(pool: asyncpg.Pool, object_type: str, tenant_id: str) -> bool:
    """Whether any snapshot of this ObjectType has reached the serving store."""
    return bool(
        await pool.fetchval(
            "SELECT 1 FROM object_type_materialization WHERE object_type = $1 AND tenant_id = $2",
            object_type,
            tenant_id,
        )
    )


def _with_freshness(data: dict, materialized_at: datetime) -> dict:
    data = dict(data)
    data["materializedAt"] = materialized_at.isoformat()
    data["sourceLagSeconds"] = max(0, int((datetime.now(timezone.utc) - materialized_at).total_seconds()))
    data["degraded"] = False
    return data


async def get_instance_as_of(
    pool: asyncpg.Pool, object_type: str, tenant_id: str, instance_id, as_of: datetime
) -> Optional[dict]:
    """The latest historical row recorded at or before `as_of`. No
    federated fallback here: a historical read either has history to
    answer from or it doesn't (degrading to "current" would silently
    answer a different question than the one asked).
    """
    row = await pool.fetchrow(
        """
        SELECT data, recorded_at, deleted FROM object_instance_history
        WHERE object_type = $1 AND tenant_id = $2 AND instance_id = $3 AND recorded_at <= $4
        ORDER BY recorded_at DESC LIMIT 1
        """,
        object_type, tenant_id, str(instance_id), as_of,
    )
    if row is None or row["deleted"]:
        return None
    data = dict(json.loads(row["data"]))
    data["materializedAt"] = row["recorded_at"].isoformat()
    data["sourceLagSeconds"] = max(0, int((datetime.now(timezone.utc) - row["recorded_at"]).total_seconds()))
    data["degraded"] = False
    data["asOf"] = as_of.isoformat()
    return data


async def get_instance(pool: asyncpg.Pool, object_type: str, tenant_id: str, instance_id) -> Optional[dict]:
    if await is_tombstoned(pool, object_type, tenant_id, instance_id):
        return None
    row = await pool.fetchrow(
        "SELECT data, materialized_at FROM object_instance WHERE object_type = $1 AND tenant_id = $2 AND instance_id = $3",
        object_type, tenant_id, str(instance_id),
    )
    if row is None:
        return None
    return _with_freshness(json.loads(row["data"]), row["materialized_at"])


async def get_instances(
    pool: asyncpg.Pool, object_type: str, tenant_id: str, instance_ids: list
) -> list[dict]:
    """Serving-store rows for many ids, in `instance_ids` order. Tombstones omitted."""
    wanted = [str(i) for i in instance_ids]
    if not wanted:
        return []
    rows = await pool.fetch(
        """
        SELECT instance_id, data, materialized_at FROM object_instance oi
        WHERE object_type = $1 AND tenant_id = $2 AND instance_id = ANY($3::text[])
          AND NOT EXISTS (
            SELECT 1 FROM object_instance_tombstone t
            WHERE t.tenant_id = oi.tenant_id AND t.object_type = oi.object_type AND t.instance_id = oi.instance_id
          )
        """,
        object_type,
        tenant_id,
        wanted,
    )
    by_id = {row["instance_id"]: _with_freshness(json.loads(row["data"]), row["materialized_at"]) for row in rows}
    return [by_id[i] for i in wanted if i in by_id]


_SORT_KEY_SQL = "instance_sort_key(oi.instance_id)"


def _sort_key(instance_id: str) -> str:
    """Mirrors SQL `instance_sort_key` (migration 0025): numeric ids
    zero-padded to 40 digits so they order numerically, longer ones and
    others as they are. Never truncated, unlike the old `sort_key` column."""
    text = str(instance_id)
    return text.rjust(40, "0") if re.fullmatch(r"[0-9]+", text) else text


def json_candidates(value) -> list[str]:
    """JSON encodings a scalar filter value may be stored as, for an indexed
    `data @> {column: value}` match (a number may arrive as text)."""
    if value is None:
        return ["null"]
    out: list = [value]
    if isinstance(value, str):
        if value in ("true", "false"):
            out.append(value == "true")
        for convert in (int, float):
            try:
                number = convert(value)
            except ValueError:
                continue
            if math.isfinite(number):
                out.append(number)
            break
    elif not isinstance(value, bool) and isinstance(value, (int, float)):
        out.append(str(value))
    return [json.dumps(c) for c in out]


def _filter_clause(params: list, column: str, value, edit_property: Optional[str]) -> str:
    """`column = value` against the stored row (GIN-indexed containment), or —
    when an Action edit overrides `edit_property` — against the edit."""
    raw = []
    for candidate in json_candidates(value):
        params.append(json.dumps({column: json.loads(candidate)}))
        raw.append(f"oi.data @> ${len(params)}::jsonb")
    raw_sql = "(" + " OR ".join(raw) + ")"
    if edit_property is None:
        return f"AND {raw_sql}"
    params.append(edit_property)
    prop = len(params)
    params.append(json_candidates(value))
    values = len(params)
    edit = (
        "SELECT e.property_value FROM object_instance_edit e WHERE e.tenant_id = oi.tenant_id "
        f"AND e.object_type = oi.object_type AND e.instance_id = oi.instance_id AND e.property_name = ${prop}"
    )
    return (
        f"AND CASE WHEN EXISTS ({edit}) THEN ({edit}) = ANY(${values}::jsonb[]) ELSE {raw_sql} END"
    )


async def list_instances(
    pool: asyncpg.Pool,
    object_type: str,
    tenant_id: str,
    *,
    filter_column: Optional[str] = None,
    filter_value=None,
    filter_property: Optional[str] = None,
    after_id: Optional[str] = None,
    limit: Optional[int] = None,
) -> list[dict]:
    """List materialized instances, keyset-paged on `(instance_sort_key, instance_id)`:
    ids such as "1" and "01" share a sort_key.

    `after_id` is exclusive. `filter_property` is the ontology property the
    filtered column backs: an Action edit of it is matched instead of the
    stored value. `limit` caps SQL rows; callers that post-filter (markings)
    over-fetch.
    """
    params: list = [object_type, tenant_id]
    filter_sql = ""
    if filter_column is not None:
        filter_sql = _filter_clause(params, filter_column, filter_value, filter_property)

    after_sql = ""
    if after_id is not None:
        params.append(_sort_key(after_id))
        params.append(str(after_id))
        after_sql = f"AND ({_SORT_KEY_SQL}, oi.instance_id) > (${len(params) - 1}, ${len(params)})"

    limit_sql = ""
    if limit is not None:
        params.append(int(limit))
        limit_sql = f"LIMIT ${len(params)}"

    rows = await pool.fetch(
        f"""
        SELECT data, materialized_at FROM object_instance oi
        WHERE object_type = $1 AND tenant_id = $2
          {filter_sql}
          AND NOT EXISTS (
            SELECT 1 FROM object_instance_tombstone t
            WHERE t.tenant_id = oi.tenant_id AND t.object_type = oi.object_type AND t.instance_id = oi.instance_id
          )
          {after_sql}
        ORDER BY {_SORT_KEY_SQL}, oi.instance_id
        {limit_sql}
        """,
        *params,
    )
    return [_with_freshness(json.loads(row["data"]), row["materialized_at"]) for row in rows]


async def list_instances_by_values(
    pool: asyncpg.Pool,
    object_type: str,
    tenant_id: str,
    *,
    column: str,
    values: list,
    edit_property: Optional[str] = None,
) -> list[dict]:
    """Instances whose `column` is one of `values`, compared as text, with an
    Action edit of `edit_property` taking the stored value's place: one query
    for the children of a whole page of parents."""
    wanted = sorted({str(v) for v in values if v is not None})
    if not wanted:
        return []
    rows = await pool.fetch(
        f"""
        SELECT oi.data, oi.materialized_at FROM object_instance oi
        LEFT JOIN object_instance_edit fe
          ON fe.tenant_id = oi.tenant_id AND fe.object_type = oi.object_type
         AND fe.instance_id = oi.instance_id AND fe.property_name = $5
        WHERE oi.object_type = $1 AND oi.tenant_id = $2
          AND CASE WHEN fe.instance_id IS NOT NULL THEN fe.property_value #>> '{{}}' ELSE oi.data->>$3 END = ANY($4::text[])
          AND NOT EXISTS (
            SELECT 1 FROM object_instance_tombstone t
            WHERE t.tenant_id = oi.tenant_id AND t.object_type = oi.object_type AND t.instance_id = oi.instance_id
          )
        ORDER BY {_SORT_KEY_SQL}, oi.instance_id
        """,
        object_type, tenant_id, column, wanted, edit_property,
    )
    return [_with_freshness(json.loads(row["data"]), row["materialized_at"]) for row in rows]


_NUMERIC_TEXT = r"^-?[0-9]+(\.[0-9]+)?$"


_EFFECTIVE_CHILDREN = """
    WITH eff AS (
        SELECT oi.instance_id,
               CASE WHEN fe.instance_id IS NOT NULL THEN fe.property_value #>> '{}' ELSE oi.data->>$3 END AS parent_id,
               CASE WHEN ve.instance_id IS NOT NULL THEN ve.property_value #>> '{}' ELSE oi.data->>$4 END AS value,
               m.markings
        FROM object_instance oi
        LEFT JOIN object_instance_edit fe
          ON fe.tenant_id = oi.tenant_id AND fe.object_type = oi.object_type
         AND fe.instance_id = oi.instance_id AND fe.property_name = $7
        LEFT JOIN object_instance_edit ve
          ON ve.tenant_id = oi.tenant_id AND ve.object_type = oi.object_type
         AND ve.instance_id = oi.instance_id AND ve.property_name = $8
        LEFT JOIN instance_marking m
          ON m.object_type_urn = $6 AND m.tenant_id = oi.tenant_id AND m.instance_id = oi.instance_id
        WHERE oi.object_type = $1 AND oi.tenant_id = $2
          AND NOT EXISTS (
            SELECT 1 FROM object_instance_tombstone t
            WHERE t.tenant_id = oi.tenant_id AND t.object_type = oi.object_type AND t.instance_id = oi.instance_id
          )
    )
"""


async def aggregate_fk_children(
    pool: asyncpg.Pool,
    *,
    child_object_type: str,
    tenant_id: str,
    child_object_type_urn: str,
    fk_column: str,
    fk_property: str,
    parent_ids: list[str],
    value_column: Optional[str],
    value_property: Optional[str],
) -> tuple[list, list]:
    """One grouped aggregate of unmarked children, plus the marked children to filter.

    Children are seen as reads see them: Action edits of the FK or the value
    property override the stored columns. Marked rows stay out of the
    aggregate: a marking the caller does not hold must not change the count.
    The caller adds back the ones they may see.
    """
    if not parent_ids:
        return [], []
    args = (
        child_object_type, tenant_id, fk_column, value_column, parent_ids,
        child_object_type_urn, fk_property, value_property,
    )
    grouped = await pool.fetch(
        _EFFECTIVE_CHILDREN
        + """
        SELECT parent_id,
               count(*)::int AS n,
               sum(CASE WHEN value ~ $9 THEN value::numeric END) AS total,
               min(CASE WHEN value ~ $9 THEN value::numeric END) AS min_v,
               max(CASE WHEN value ~ $9 THEN value::numeric END) AS max_v,
               count(CASE WHEN value ~ $9 THEN 1 END)::int AS numeric_n,
               count(CASE WHEN $4::text IS NOT NULL AND value IS NOT NULL AND value !~ $9 THEN 1 END)::int AS bad
        FROM eff
        WHERE parent_id = ANY($5::text[]) AND (markings IS NULL OR markings = '[]'::jsonb)
        GROUP BY 1
        """,
        *args,
        _NUMERIC_TEXT,
    )
    marked = await pool.fetch(
        _EFFECTIVE_CHILDREN
        + """
        SELECT instance_id, parent_id, value, markings
        FROM eff
        WHERE parent_id = ANY($5::text[]) AND markings <> '[]'::jsonb
        """,
        *args,
    )
    return list(grouped), list(marked)
