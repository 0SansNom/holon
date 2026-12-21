"""Search reindex helpers for the Knowledge catalog."""
from __future__ import annotations

import asyncio
import logging
import time

import asyncpg

from . import catalog_state, ontology, search, serving_store
from .search_metrics import (
    SEARCH_DOCUMENTS_OUTSIDE_POLICY,
    SEARCH_REINDEX_FAILED_OBJECT_TYPES,
    SEARCH_ROWS_SKIPPED_INVALID,
)

logger = logging.getLogger("knowledge.catalog")


_INDEX_METADATA_KEYS = frozenset({"materializedAt", "sourceLagSeconds", "degraded", "_maskedFields", "asOf"})
_REINDEX_PAGE = 500

async def _index_serving_rows(
    pool: asyncpg.Pool,
    batch: list[dict],
    *,
    object_type: dict,
    object_type_name: str,
    object_type_urn: str,
    tenant_id: str,
    shared_by_name: dict,
    classifications: dict,
    opensearch_url: str,
    opensearch_password: str,
    generation: int,
    indexed_at: float,
    raise_on_rejected: bool = True,
) -> tuple[list[str], int]:
    """Index serving-store rows as reads see them (pending Action edits laid
    over). Returns the ids written and how many failed Value Type checks."""
    property_mapping = object_type["property_mapping"]
    property_types = object_type.get("property_types") or {}
    edits = await serving_store.load_edits(
        pool, object_type_name, tenant_id, [serving_store.instance_key(row) for row in batch]
    )
    rows = [
        serving_store.overlay_edits(
            {k: v for k, v in row.items() if k not in _INDEX_METADATA_KEYS},
            edits.get(serving_store.instance_key(row), {}),
            property_mapping,
        )
        for row in batch
    ]
    index_rows, skipped = rows, 0
    if property_types:
        index_rows, invalid = await ontology.partition_rows_by_property_types(
            pool,
            tenant_id,
            property_mapping=property_mapping,
            property_types=property_types,
            rows=rows,
        )
        skipped = len(invalid)
    if not index_rows:
        return [], skipped
    ids = [serving_store.instance_key(row) for row in index_rows]
    instance_markings = await ontology.get_instance_markings_bulk(
        pool, object_type_urn=object_type_urn, tenant_id=tenant_id, instance_ids=ids,
    )
    marking_groups = await search.marking_groups_by_instance(pool, tenant_id, instance_markings)
    await search.index_rows(
        opensearch_url,
        opensearch_password,
        object_type_name=object_type_name,
        tenant_id=tenant_id,
        classification=object_type["classification"],
        property_mapping=property_mapping,
        rows=index_rows,
        property_types=property_types,
        shared_property_types=shared_by_name,
        property_classifications=classifications,
        instance_markings=instance_markings,
        instance_marking_groups=marking_groups,
        index_generation=generation,
        indexed_at=indexed_at,
        raise_on_rejected=raise_on_rejected,
    )
    return ids, skipped


async def reindex_instances(
    pool: asyncpg.Pool,
    *,
    tenant_id: str,
    object_type_name: str,
    instance_ids: list[str],
    opensearch_url: str,
    opensearch_password: str,
) -> None:
    """Rewrite the search documents of a few instances after a change that
    is not a sync — an Action edit, a link write, a deletion, a marking.
    An instance that no longer reads (deleted, invalid) loses its document."""
    object_type = await ontology.get_object_type_by_name(pool, tenant_id, object_type_name)
    written: list[str] = []
    if object_type is not None:
        rows = await serving_store.get_instances(pool, object_type_name, tenant_id, instance_ids)
        shared_rows = await ontology.list_shared_property_types(pool, tenant_id)
        written, _skipped = await _index_serving_rows(
            pool,
            rows,
            object_type=object_type,
            object_type_name=object_type_name,
            object_type_urn=object_type["urn"],
            tenant_id=tenant_id,
            shared_by_name={row["api_name"]: row for row in shared_rows},
            classifications=await ontology.get_property_classifications(pool, object_type["urn"]),
            opensearch_url=opensearch_url,
            opensearch_password=opensearch_password,
            generation=time.time_ns(),
            indexed_at=time.time(),
            # A refused document must not hold up the shared queue; it is counted.
            raise_on_rejected=False,
        )
    gone = [i for i in instance_ids if i not in set(written)]
    if gone:
        await search.delete_instance_documents(
            opensearch_url, opensearch_password, object_type_name=object_type_name, tenant_id=tenant_id, instance_ids=gone,
        )


_QUEUE_BATCH = 200


async def drain_instance_reindex_queue(pool: asyncpg.Pool, opensearch_url: str, opensearch_password: str) -> int:
    """Reindexes queued instances (see migration 0020's triggers).

    Claims a batch inside a short transaction (DELETE ... RETURNING) so no
    DB connection or transaction is held across OpenSearch HTTP calls or
    nested pool acquisitions. Failed groups are re-queued so no update is lost.
    """
    async with pool.acquire() as conn, conn.transaction():
        claimed = await conn.fetch(
            """
            DELETE FROM search_reindex_queue
            WHERE (tenant_id, object_type, instance_id) IN (
                SELECT tenant_id, object_type, instance_id FROM search_reindex_queue
                ORDER BY queued_at LIMIT $1 FOR UPDATE SKIP LOCKED
            )
            RETURNING tenant_id, object_type, instance_id, queued_at
            """,
            _QUEUE_BATCH,
        )
    if not claimed:
        return 0
    groups: dict[tuple[str, str], list[dict]] = {}
    for row in claimed:
        groups.setdefault((row["tenant_id"], row["object_type"]), []).append(dict(row))

    failed_rows: list[dict] = []
    for (tenant_id, object_type_name), rows in groups.items():
        ids = [r["instance_id"] for r in rows]
        try:
            await reindex_instances(
                pool,
                tenant_id=tenant_id,
                object_type_name=object_type_name,
                instance_ids=ids,
                opensearch_url=opensearch_url,
                opensearch_password=opensearch_password,
            )
        except Exception:
            logger.exception(
                "instance search reindex failed for tenant=%s object_type=%s (%d instances) — re-queueing",
                tenant_id, object_type_name, len(rows),
            )
            failed_rows.extend(rows)

    if failed_rows:
        async with pool.acquire() as conn:
            await conn.executemany(
                """
                INSERT INTO search_reindex_queue (tenant_id, object_type, instance_id, queued_at)
                VALUES ($1, $2, $3, $4)
                ON CONFLICT (tenant_id, object_type, instance_id) DO NOTHING
                """,
                [
                    (r["tenant_id"], r["object_type"], r["instance_id"], r["queued_at"])
                    for r in failed_rows
                ],
            )
    return len(claimed) - len(failed_rows)


async def drain_instance_reindex_queue_forever(
    pool: asyncpg.Pool, opensearch_url: str, opensearch_password: str, poll_interval: float = 1.0
) -> None:
    while True:
        try:
            while await drain_instance_reindex_queue(pool, opensearch_url, opensearch_password):
                pass
        except Exception:
            logger.exception("instance search reindex failed, retrying in %ss", poll_interval)
        await asyncio.sleep(poll_interval)


async def reindex_object_type_search(
    pool: asyncpg.Pool,
    *,
    object_type_name: str,
    object_type_urn: str,
    tenant_id: str,
    opensearch_url: str,
    opensearch_password: str,
    purge_missing: bool = True,
) -> dict:
    """Rebuild OpenSearch documents for one ObjectType from the serving store.

    Holon exposes a "Reindex datasources" action when render
    hints or mappings change — Holon re-reads materialized rows and
    re-applies hint-driven indexing rules.

    Documents are written before any delete, so a crash does not empty
    the type. ``purge_missing`` then drops rows that were not rewritten
    and that predate this call. The startup migration passes False: it
    only overwrites, and leaves removal to an explicit reindex.
    """
    started = time.time()
    generation = time.time_ns()
    object_type = await ontology.get_object_type(pool, object_type_urn)
    if object_type is None:
        raise ValueError(f"unknown ObjectType: {object_type_name!r}")

    shared_rows = await ontology.list_shared_property_types(pool, tenant_id)
    shared_by_name = {row["api_name"]: row for row in shared_rows}
    classifications = await ontology.get_property_classifications(pool, object_type_urn)

    indexed = 0
    skipped = 0
    total = 0
    after_id = None
    while True:
        batch = await serving_store.list_instances(
            pool, object_type_name, tenant_id, after_id=after_id, limit=_REINDEX_PAGE
        )
        if not batch:
            break
        total += len(batch)
        batch_indexed, batch_skipped = await _index_serving_rows(
            pool,
            batch,
            object_type=object_type,
            object_type_name=object_type_name,
            object_type_urn=object_type_urn,
            tenant_id=tenant_id,
            shared_by_name=shared_by_name,
            classifications=classifications,
            opensearch_url=opensearch_url,
            opensearch_password=opensearch_password,
            generation=generation,
            indexed_at=started,
        )
        indexed += len(batch_indexed)
        skipped += batch_skipped
        if len(batch) < _REINDEX_PAGE:
            break
        after_id = serving_store.instance_key(batch[-1])

    _record_skipped_invalid(tenant_id, object_type_urn, object_type_name, skipped)
    if purge_missing:
        await search.delete_object_type_documents(
            opensearch_url,
            opensearch_password,
            object_type_name=object_type_name,
            tenant_id=tenant_id,
            keep_generation=generation,
            indexed_before=started,
        )

    return {
        "object_type": object_type_name,
        "indexed": indexed,
        "skipped_invalid": skipped,
        "materialized_total": total,
    }

async def reindex_search_from_serving_store(
    pool: asyncpg.Pool,
    opensearch_url: str,
    opensearch_password: str,
    *,
    retry_seconds: tuple[float, ...] = catalog_state._SEARCH_REINDEX_RETRY_SECONDS,
) -> int:
    """Rewrite search documents that are still on an older policy version.

    Already-current indexes are left alone. Rewrites overwrite by document
    id and do not delete first, so a crash cannot empty a type. Failures
    on one type do not stop the others; failed types are retried with
    backoff until they succeed. Progress is published in
    ``search_reindex_status`` for ``/ready``.
    """
    try:
        pending = await _count_outside_policy_or_none(opensearch_url, opensearch_password)
        if pending == 0:
            catalog_state.search_reindex_status = {"state": "ok", "pending_outside_policy": 0, "failed": []}
            logger.info("search index already at policy_version %s", search.POLICY_VERSION)
            return 0
        rows = await pool.fetch("SELECT urn, name, tenant_id FROM object_type ORDER BY tenant_id, name")
        remaining = list(rows)
        done = 0
        attempt = 0
        catalog_state.search_reindex_status = {"state": "running", "pending_outside_policy": pending, "total": len(rows), "failed": []}
        while True:
            failed = []
            for row in remaining:
                try:
                    await reindex_object_type_search(
                        pool,
                        object_type_name=row["name"],
                        object_type_urn=row["urn"],
                        tenant_id=row["tenant_id"],
                        opensearch_url=opensearch_url,
                        opensearch_password=opensearch_password,
                        purge_missing=False,
                    )
                    done += 1
                except ValueError:
                    logger.info("search policy reindex: %s no longer exists, skipping", row["urn"])
                except Exception:
                    logger.exception("search policy reindex failed for %s", row["urn"])
                    failed.append(row)
            if not failed:
                break
            delay = retry_seconds[min(attempt, len(retry_seconds) - 1)]
            attempt += 1
            catalog_state.search_reindex_status = {
                "state": "degraded", "pending_outside_policy": pending, "total": len(rows),
                "failed": [row["urn"] for row in failed], "attempts": attempt,
            }
            SEARCH_REINDEX_FAILED_OBJECT_TYPES.set(len(failed))
            logger.warning("search policy reindex: %d object types failed, retrying in %ss", len(failed), delay)
            await asyncio.sleep(delay)
            remaining = failed
        SEARCH_REINDEX_FAILED_OBJECT_TYPES.set(0)
        catalog_state.search_reindex_status = {
            "state": "ok",
            "pending_outside_policy": await _count_outside_policy_or_none(opensearch_url, opensearch_password),
            "total": len(rows), "failed": [], "attempts": attempt,
        }
    except Exception:
        catalog_state.search_reindex_status = {"state": "error"}
        logger.exception("search policy reindex aborted")
        return 0
    logger.info(
        "reindexed %d/%d object types onto search policy_version %s",
        done,
        len(rows),
        search.POLICY_VERSION,
    )
    return done

async def _count_outside_policy_or_none(opensearch_url: str, opensearch_password: str) -> int | None:
    try:
        count = await search.count_outside_policy(opensearch_url, opensearch_password)
    except Exception:
        logger.exception("search policy version check failed")
        SEARCH_DOCUMENTS_OUTSIDE_POLICY.set(-1)
        return None
    SEARCH_DOCUMENTS_OUTSIDE_POLICY.set(count)
    return count

def _record_skipped_invalid(tenant_id: str, object_type_urn: str, object_type_name: str, count: int) -> None:
    """Latest snapshot wins: each ingest or reindex replaces the type's count."""
    if count:
        catalog_state.search_skipped_invalid[object_type_urn] = count
    else:
        catalog_state.search_skipped_invalid.pop(object_type_urn, None)
    SEARCH_ROWS_SKIPPED_INVALID.labels(tenant=tenant_id, object_type=object_type_name).set(count)

