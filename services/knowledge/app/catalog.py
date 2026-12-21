"""Catalog module — Dataset and DatasetVersion management and serving-store ingest."""
from __future__ import annotations

import asyncio
import json
import logging

import asyncpg

from holon_common import EventConsumer

from . import catalog_reindex as catalog_reindex
from . import catalog_state, lineage, ontology, resolver, serving_store
from .catalog_errors import TransientCatalogError  # noqa: F401
from .catalog_join_links import (  # noqa: F401
    _EVENT_ATTEMPTS,
    _EVENT_RETRY_DELAY_SECONDS,
    _fetch_dataset_rows,
    _is_transient,
    _materialize_join_links,
    backfill_join_links,
    ensure_join_links_materialized,
    refresh_join_links_for_relation,
    sync_join_links_after_relation_change,
)
from .catalog_reindex import (  # noqa: F401
    _record_skipped_invalid,
    reindex_object_type_search,
    reindex_search_from_serving_store,
)
from .search_metrics import (  # noqa: F401
    SEARCH_DOCUMENTS_OUTSIDE_POLICY,
    SEARCH_REINDEX_FAILED_OBJECT_TYPES,
    SEARCH_ROWS_SKIPPED_INVALID,
)

logger = logging.getLogger("knowledge.catalog")

_INGEST_RESTART_DELAY_SECONDS = 5.0


def __getattr__(name: str):
    """Expose mutable status from `catalog_state` (reassignment-safe)."""
    if name in {"join_link_backfill_status", "search_reindex_status", "search_skipped_invalid", "ingest_status"}:
        return getattr(catalog_state, name)
    raise AttributeError(f"module {__name__!r} has no attribute {name!r}")

async def list_datasets(pool: asyncpg.Pool, tenant_id: str) -> list[dict]:
    rows = await pool.fetch(
        """
        SELECT d.urn, d.display_name, v.urn AS latest_version_urn, v.snapshot_id,
               v.row_count, v.location, v.created_at
        FROM dataset d
        JOIN LATERAL (
            SELECT * FROM dataset_version dv
            WHERE dv.dataset_urn = d.urn ORDER BY dv.created_at DESC LIMIT 1
        ) v ON true
        WHERE d.tenant_id = $1
        ORDER BY d.urn
        """,
        tenant_id,
    )
    return [dict(row) for row in rows]

async def get_dataset_version_by_urn(pool: asyncpg.Pool, dataset_version_urn: str) -> dict | None:
    """Fetch a specific dataset version by URN."""
    row = await pool.fetchrow("SELECT * FROM dataset_version WHERE urn = $1", dataset_version_urn)
    return dict(row) if row else None

async def latest_dataset_version_urn(
    pool: asyncpg.Pool, dataset_urn: str, *, tenant_id: str | None = None
) -> str | None:
    """Fetch the URN of the latest version for a dataset."""
    if tenant_id is not None:
        row = await pool.fetchrow(
            "SELECT urn FROM dataset_version WHERE tenant_id = $1 AND dataset_urn = $2 ORDER BY created_at DESC LIMIT 1",
            tenant_id,
            dataset_urn,
        )
    else:
        row = await pool.fetchrow(
            "SELECT urn FROM dataset_version WHERE dataset_urn = $1 ORDER BY created_at DESC LIMIT 1",
            dataset_urn,
        )
    return row["urn"] if row else None

async def list_dataset_versions(pool: asyncpg.Pool, tenant_id: str, dataset_urn: str) -> list[dict]:
    """Full snapshot history for a dataset — every sync/pipeline-run
    that ever produced one, newest first. `_catalogue_sync` already
    inserts one immutable row per snapshot; this was always here, just
    never queried back out through an endpoint.
    """
    rows = await pool.fetch(
        "SELECT * FROM dataset_version WHERE tenant_id = $1 AND dataset_urn = $2 ORDER BY created_at DESC",
        tenant_id, dataset_urn,
    )
    return [dict(row) for row in rows]

def _producer_json(payload: dict) -> str | None:
    producer = payload.get("producer")
    if not isinstance(producer, dict) or not producer:
        connector_urn = payload.get("connector_urn")
        if connector_urn:
            producer = {"kind": "connector", "connector_urn": connector_urn}
        else:
            return None
    return json.dumps(producer)

async def _catalogue_sync(conn: asyncpg.Connection, tenant_id: str, workspace_id: str, payload: dict) -> None:
    dataset_name = payload["dataset_name"]

    await conn.execute(
        "INSERT INTO dataset (urn, tenant_id, display_name) VALUES ($1, $2, $3) "
        "ON CONFLICT (urn) DO NOTHING",
        payload["dataset_urn"],
        tenant_id,
        dataset_name,
    )
    await conn.execute(
        """
        INSERT INTO dataset_version (
            urn, dataset_urn, tenant_id, iceberg_namespace, iceberg_table,
            snapshot_id, row_count, location, producer
        ) VALUES ($1, $2, $3, $4, $5, $6, $7, $8, $9::jsonb)
        ON CONFLICT (urn) DO NOTHING
        """,
        payload["dataset_version_urn"],
        payload["dataset_urn"],
        tenant_id,
        payload["iceberg_namespace"],
        payload["iceberg_table"],
        payload["snapshot_id"],
        payload["row_count"],
        payload["location"],
        _producer_json(payload),
    )

    source_dataset_version_urn = payload.get("source_dataset_version_urn")
    if source_dataset_version_urn:
        await lineage.record_edge(
            conn, tenant_id, source_dataset_version_urn, payload["dataset_version_urn"], "derived_from"
        )

    dynamic_type = await ontology.get_object_type_by_dataset(conn, tenant_id, payload["dataset_urn"])
    if dynamic_type is None:
        logger.info("dataset %r synced with no ObjectType mapping — catalogued, not yet an ObjectType", dataset_name)
        return
    object_type_urn = dynamic_type["urn"]
    await lineage.record_edge(conn, tenant_id, payload["dataset_version_urn"], object_type_urn, "maps_to")
    for prop_name, source_col in dynamic_type["property_mapping"].items():
        await lineage.record_edge(
            conn, tenant_id, payload["dataset_version_urn"], object_type_urn, "maps_to",
            source_column=source_col, target_property=prop_name,
        )

async def _materialize_sync(
    pool: asyncpg.Pool,
    tenant_id: str,
    workspace_id: str,
    payload: dict,
    iceberg_config: dict,
    opensearch_url: str,
    opensearch_password: str,
) -> None:
    """Materialize the dataset's current snapshot into the serving store,
    batch by batch, then rebuild its search documents from the serving store.

    The table's *current* snapshot is read, not the event's: a replayed or
    out-of-order event re-reads the latest state instead of rolling the
    serving store back to an older one.
    """
    dataset_name = payload["dataset_name"]
    dynamic_type = await ontology.get_object_type_by_dataset(pool, tenant_id, payload["dataset_urn"])
    if dynamic_type is None:
        return
    object_type_name = dynamic_type["name"]
    object_type_urn = dynamic_type["urn"]
    pk_column = ontology.primary_key_column(dynamic_type)
    try:
        snapshot_id, batches = await asyncio.to_thread(
            resolver.current_snapshot_batches, dataset_name, **{**iceberg_config, "tenant_id": tenant_id}
        )
    except Exception as exc:
        if _is_transient(exc):
            raise TransientCatalogError(str(exc)) from exc
        raise
    if snapshot_id is None:
        return

    already = await serving_store.materialized_snapshot(pool, object_type_name, tenant_id)
    if already != snapshot_id:
        skipped = 0

        async def _stamped():
            nonlocal skipped
            while True:
                rows = await asyncio.to_thread(next, batches, None)
                if rows is None:
                    return
                stamped, missing = serving_store.stamp_primary_keys(rows, pk_column)
                skipped += missing
                if stamped:
                    yield stamped

        async with pool.acquire() as conn, conn.transaction():
            await serving_store.materialize_batches(
                conn,
                object_type=object_type_name,
                tenant_id=tenant_id,
                snapshot_id=snapshot_id,
                batches=_stamped(),
            )
        if skipped:
            logger.warning(
                "object type %s snapshot %s: skipped %d row(s) with no %r (primary key) value",
                object_type_name, snapshot_id, skipped, pk_column,
            )

    await catalog_reindex.reindex_object_type_search(
        pool,
        object_type_name=object_type_name,
        object_type_urn=object_type_urn,
        tenant_id=tenant_id,
        opensearch_url=opensearch_url,
        opensearch_password=opensearch_password,
        purge_missing=True,
    )

async def _process_sync_completed(
    pool: asyncpg.Pool,
    event,
    workspace_id: str,
    iceberg_config: dict,
    opensearch_url: str,
    opensearch_password: str,
) -> None:
    async with pool.acquire() as conn, conn.transaction():
        await _catalogue_sync(conn, event.tenant_id, workspace_id, event.payload)
    dynamic_type = await ontology.get_object_type_by_dataset(
        pool, event.tenant_id, event.payload["dataset_urn"]
    )
    if dynamic_type is not None:
        from .ontology import definition_cache

        definition_cache.invalidate_object_type(
            urn=dynamic_type["urn"], tenant_id=event.tenant_id
        )
    await _materialize_sync(
        pool,
        event.tenant_id,
        workspace_id,
        event.payload,
        iceberg_config,
        opensearch_url,
        opensearch_password,
    )
    await _materialize_join_links(
        pool,
        event.tenant_id,
        event.payload,
        iceberg_config,
    )
    logger.info("catalogued %s", event.payload["dataset_version_urn"])

async def _commit(consumer: EventConsumer) -> None:
    """A failed commit (a group rebalance, a broker blip) only means the event
    is read again, and cataloguing is idempotent: it must not end the loop."""
    try:
        await consumer.commit()
    except Exception as exc:
        logger.warning("offset commit failed; the event will be redelivered: %s", exc)


async def consume_events(
    pool: asyncpg.Pool,
    consumer: EventConsumer,
    workspace_id: str,
    iceberg_config: dict,
    opensearch_url: str,
    opensearch_password: str,
) -> None:
    """Consume sync events. Transient failures retry; poison goes to the DLQ then commit."""
    await consumer.start()
    async for event in consumer:
        if event.event_type != "connectivity.sync.completed":
            await _commit(consumer)
            continue
        attempts = 0
        while True:
            try:
                await _process_sync_completed(
                    pool,
                    event,
                    workspace_id,
                    iceberg_config,
                    opensearch_url,
                    opensearch_password,
                )
            except Exception as exc:
                attempts += 1
                if _is_transient(exc) and attempts < _EVENT_ATTEMPTS:
                    logger.warning(
                        "transient catalogue failure for %s (attempt %s/%s): %s",
                        event.event_id,
                        attempts,
                        _EVENT_ATTEMPTS,
                        exc,
                    )
                    await asyncio.sleep(_EVENT_RETRY_DELAY_SECONDS)
                    continue
                logger.exception("failed to catalogue event %s", event.event_id)
                if await consumer.quarantine_envelope(event, exc):
                    await _commit(consumer)
                    break
                await asyncio.sleep(_EVENT_RETRY_DELAY_SECONDS)
                continue
            await _commit(consumer)
            break


async def consume_events_forever(
    pool: asyncpg.Pool,
    consumer: EventConsumer,
    workspace_id: str,
    iceberg_config: dict,
    opensearch_url: str,
    opensearch_password: str,
) -> None:
    """Keep the ingest loop alive: any error restarts the consumer, and
    `catalog_state.ingest_status` shows the state on `/ready`."""
    while True:
        catalog_state.ingest_status = "running"
        try:
            await consume_events(pool, consumer, workspace_id, iceberg_config, opensearch_url, opensearch_password)
        except asyncio.CancelledError:
            raise
        except Exception:
            catalog_state.ingest_status = "restarting"
            logger.exception("sync event ingest stopped; restarting the consumer")
            try:
                await consumer.stop()
            except Exception:
                logger.exception("could not stop the failed consumer")
            await asyncio.sleep(_INGEST_RESTART_DELAY_SECONDS)
            continue
        catalog_state.ingest_status = "stopped"
        return

