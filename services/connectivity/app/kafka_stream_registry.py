"""Kafka stream source registry for streaming data ingestion."""

from __future__ import annotations

import json
from typing import Optional

import asyncpg

from holon_common.connector_safety import ConnectorSafetyError, assert_kafka_topic

from .source_registry_base import SourceConflictError, assert_dataset_available


class KafkaStreamConflictError(ValueError):
    pass


def _parse_row(row: asyncpg.Record) -> dict:
    return dict(row)


async def register_source(
    pool: asyncpg.Pool,
    *,
    tenant_id: str,
    name: str,
    topic: str,
    key_field: str,
    dataset_name: str,
    batch_interval_seconds: float,
    created_by_urn: str,
) -> dict:
    try:
        await assert_topic_available(pool, tenant_id=tenant_id, topic=topic)
    except ConnectorSafetyError as exc:
        raise KafkaStreamConflictError(str(exc)) from exc
    await _assert_dataset_free(pool, tenant_id=tenant_id, name=name, dataset_name=dataset_name)
    await pool.execute(
        """
        INSERT INTO kafka_stream_source (tenant_id, name, topic, key_field, dataset_name, batch_interval_seconds, created_by_urn)
        VALUES ($1, $2, $3, $4, $5, $6, $7)
        ON CONFLICT (tenant_id, name) DO UPDATE SET
            topic = EXCLUDED.topic,
            key_field = EXCLUDED.key_field,
            dataset_name = EXCLUDED.dataset_name,
            batch_interval_seconds = EXCLUDED.batch_interval_seconds,
            status = 'active'
        """,
        tenant_id, name, topic, key_field, dataset_name, batch_interval_seconds, created_by_urn,
    )
    return await get_source(pool, tenant_id, name)


async def _assert_dataset_free(pool: asyncpg.Pool, *, tenant_id: str, name: str, dataset_name: str) -> None:
    try:
        await assert_dataset_available(pool, tenant_id=tenant_id, name=dataset_name, exclude_stream=name)
    except SourceConflictError as exc:
        raise KafkaStreamConflictError(str(exc)) from exc


async def assert_topic_available(pool: asyncpg.Pool, *, tenant_id: str, topic: str) -> None:
    """Prefix check plus a bind: one active topic, one tenant.

    Called at registration and again before each consume cycle.
    """
    assert_kafka_topic(topic, tenant_id=tenant_id)
    other = await pool.fetchrow(
        """
        SELECT tenant_id FROM kafka_stream_source
        WHERE topic = $1 AND status = 'active' AND tenant_id <> $2
        LIMIT 1
        """,
        topic.strip(),
        tenant_id,
    )
    if other is not None:
        raise ConnectorSafetyError(f"topic {topic!r} is already bound to another tenant")


async def get_source(pool: asyncpg.Pool, tenant_id: str, name: str) -> Optional[dict]:
    row = await pool.fetchrow(
        "SELECT * FROM kafka_stream_source WHERE tenant_id = $1 AND name = $2", tenant_id, name
    )
    return _parse_row(row) if row else None


async def list_sources(pool: asyncpg.Pool, tenant_id: str) -> list[dict]:
    rows = await pool.fetch("SELECT * FROM kafka_stream_source WHERE tenant_id = $1 ORDER BY name", tenant_id)
    return [_parse_row(row) for row in rows]


async def list_all_active(pool: asyncpg.Pool) -> list[dict]:
    """Every active stream, across tenants — for hydrating consumer
    tasks at startup and for reserving their dataset names against
    plugin/REST-source registration.
    """
    rows = await pool.fetch("SELECT * FROM kafka_stream_source WHERE status = 'active'")
    return [_parse_row(row) for row in rows]


async def set_status(pool: asyncpg.Pool, tenant_id: str, name: str, status: str) -> Optional[dict]:
    if status == "active":
        current = await get_source(pool, tenant_id, name)
        if current is not None:
            await _assert_dataset_free(pool, tenant_id=tenant_id, name=name, dataset_name=current["dataset_name"])
    await pool.execute(
        "UPDATE kafka_stream_source SET status = $1 WHERE tenant_id = $2 AND name = $3",
        status, tenant_id, name,
    )
    return await get_source(pool, tenant_id, name)


async def delete_source(pool: asyncpg.Pool, tenant_id: str, name: str) -> bool:
    async with pool.acquire() as conn:
        async with conn.transaction():
            deleted = await conn.fetchrow(
                "DELETE FROM kafka_stream_source WHERE tenant_id = $1 AND name = $2 RETURNING name",
                tenant_id, name,
            )
            if deleted is None:
                return False
            await conn.execute(
                "DELETE FROM kafka_stream_state WHERE tenant_id = $1 AND source_name = $2", tenant_id, name
            )
    return True


async def load_state(pool: asyncpg.Pool, tenant_id: str, source_name: str) -> dict[str, dict]:
    rows = await pool.fetch(
        "SELECT record_key, data FROM kafka_stream_state WHERE tenant_id = $1 AND source_name = $2",
        tenant_id, source_name,
    )
    result: dict[str, dict] = {}
    for row in rows:
        data = row["data"]
        result[row["record_key"]] = json.loads(data) if isinstance(data, str) else data
    return result


async def persist_state(pool: asyncpg.Pool, tenant_id: str, source_name: str, records: dict[str, dict]) -> None:
    if not records:
        return
    async with pool.acquire() as conn:
        await conn.executemany(
            """
            INSERT INTO kafka_stream_state (tenant_id, source_name, record_key, data)
            VALUES ($1, $2, $3, $4::jsonb)
            ON CONFLICT (tenant_id, source_name, record_key) DO UPDATE SET
                data = EXCLUDED.data, updated_row_at = now()
            """,
            [(tenant_id, source_name, key, json.dumps(value)) for key, value in records.items()],
        )
