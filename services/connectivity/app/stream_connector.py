"""Streaming connector engine for consuming Kafka events to Iceberg snapshots."""

from __future__ import annotations

import asyncio
import json
import logging
import os
from datetime import datetime, timezone
from typing import Any, AsyncIterator, Awaitable, Callable

import asyncpg
from aiokafka import AIOKafkaConsumer

from holon_common.connector_safety import ConnectorSafetyError

from . import iceberg_writer, kafka_stream_registry

logger = logging.getLogger("connectivity.stream")
_MAX_STREAM_KEYS = int(os.environ.get("HOLON_STREAM_MAX_KEYS", "250000"))


async def _drain(consumer: AIOKafkaConsumer, *, timeout: float) -> AsyncIterator[Any]:
    """Yield available messages within timeout window."""
    loop = asyncio.get_event_loop()
    deadline = loop.time() + timeout
    while True:
        remaining = deadline - loop.time()
        if remaining <= 0:
            return
        try:
            msg = await asyncio.wait_for(consumer.getone(), timeout=remaining)
        except asyncio.TimeoutError:
            return
        yield msg


_DEFINITION_FIELDS = ("topic", "key_field", "dataset_name", "batch_interval_seconds")


def _still_current(started: dict, current: dict | None) -> bool:
    """False once the stream was disabled, deleted or redefined; the leader restarts it if needed."""
    return (
        current is not None
        and current.get("status") == "active"
        and all(current.get(field) == started.get(field) for field in _DEFINITION_FIELDS)
    )


async def consume_stream_forever(
    *,
    source: dict,
    kafka_bootstrap: str,
    iceberg_config: dict,
    connector_urn: str,
    record_sync: Callable[..., Awaitable[Any]],
    pool: asyncpg.Pool,
) -> None:
    """Consume events from a Kafka stream topic and commit periodic Iceberg snapshots."""
    tenant_id = source["tenant_id"]
    source_name = source["name"]
    topic = source["topic"]
    key_field = source["key_field"]
    dataset_name = source["dataset_name"]
    batch_interval_seconds = source["batch_interval_seconds"]

    try:
        await kafka_stream_registry.assert_topic_available(pool, tenant_id=tenant_id, topic=topic)
    except ConnectorSafetyError:
        logger.error("stream %r refused topic %r for tenant %r", source_name, topic, tenant_id)
        return

    consumer = AIOKafkaConsumer(
        topic,
        bootstrap_servers=kafka_bootstrap,
        group_id=f"connectivity-stream-{tenant_id}-{source_name}",
        value_deserializer=lambda v: json.loads(v.decode("utf-8")),
        auto_offset_reset="earliest",
        enable_auto_commit=False,
    )
    await consumer.start()

    latest_by_key = await kafka_stream_registry.load_state(pool, tenant_id, source_name)
    if latest_by_key:
        logger.info("stream %r restored %d records from Postgres", source_name, len(latest_by_key))
    dirty = False
    batch_keys: set[str] = set()
    try:
        while True:
            try:
                await kafka_stream_registry.assert_topic_available(pool, tenant_id=tenant_id, topic=topic)
            except ConnectorSafetyError:
                logger.error("stream %r refused topic %r for tenant %r", source_name, topic, tenant_id)
                return
            skipped, last_skipped = 0, None
            try:
                async for msg in _drain(consumer, timeout=batch_interval_seconds):
                    payload = msg.value
                    if not isinstance(payload, dict) or key_field not in payload:
                        skipped += 1
                        last_skipped = msg
                        continue
                    record_key = str(payload[key_field])
                    if record_key not in latest_by_key and len(latest_by_key) >= _MAX_STREAM_KEYS:
                        logger.error(
                            "stream %r reached max key cap (%d); dropping new key %r",
                            source_name, _MAX_STREAM_KEYS, record_key,
                        )
                        continue
                    latest_by_key[record_key] = {**payload, "id": record_key}
                    batch_keys.add(record_key)
                    dirty = True
            except Exception:
                logger.exception("stream %r consume error, retrying", source_name)
            if skipped:
                # Once per cycle, and never the payload: it carries business data.
                fields = sorted(last_skipped.value)[:20] if isinstance(last_skipped.value, dict) else []
                logger.warning(
                    "stream %r: skipped %d message(s) without key field %r "
                    "(last: topic=%s partition=%s offset=%s fields=%s)",
                    source_name, skipped, key_field,
                    last_skipped.topic, last_skipped.partition, last_skipped.offset, fields,
                )

            if not _still_current(source, await kafka_stream_registry.get_source(pool, tenant_id, source_name)):
                logger.info("stream %r was disabled, deleted or changed — stopping", source_name)
                return

            if dirty and latest_by_key:
                try:
                    changed = {k: latest_by_key[k] for k in batch_keys} if batch_keys else dict(latest_by_key)
                    await kafka_stream_registry.persist_state(pool, tenant_id, source_name, changed)
                    started_at = datetime.now(timezone.utc)
                    rows = list(latest_by_key.values())
                    result = await asyncio.to_thread(
                        iceberg_writer.write_snapshot, rows, dataset_name, tenant_id=tenant_id, **iceberg_config
                    )
                    finished_at = datetime.now(timezone.utc)
                    await record_sync(
                        connector_urn=connector_urn,
                        dataset_name=dataset_name,
                        result=result,
                        started_at=started_at,
                        finished_at=finished_at,
                        tenant_id=tenant_id,
                    )
                    await consumer.commit()
                    dirty = False
                    batch_keys = set()
                    logger.info(
                        "stream %r committed snapshot %s (%d records)", source_name, result.snapshot_id, len(rows)
                    )
                except Exception:
                    logger.exception("stream %r snapshot commit failed, will retry next cycle", source_name)
    finally:
        await consumer.stop()
