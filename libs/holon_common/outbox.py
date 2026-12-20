"""Transactional outbox.

"A service that mutates its own state and publishes an event MUST write
both in the same local transaction, via an outbox table relayed to the
bus. Writing directly to both the database and the bus is forbidden."

Expected usage in a service:

    async with pool.acquire() as conn:
        async with conn.transaction():
            await conn.execute("INSERT INTO dataset (...) VALUES (...)")
            await outbox.enqueue(conn, envelope)

    # one background task per process:
    asyncio.create_task(outbox.relay_forever(pool, producer))
"""

from __future__ import annotations

import asyncio
import logging
import os

import asyncpg
from pydantic import ValidationError

from typing import Optional

from . import registry
from .events import EventEnvelope, EventProducer, make_dlq_envelope

logger = logging.getLogger("holon_common.outbox")

_DDL = """
CREATE TABLE IF NOT EXISTS event_outbox (
    id BIGSERIAL PRIMARY KEY,
    event_id TEXT NOT NULL UNIQUE,
    envelope JSONB NOT NULL,
    created_at TIMESTAMPTZ NOT NULL DEFAULT now(),
    published_at TIMESTAMPTZ
);
"""


async def ensure_schema(conn: asyncpg.Connection) -> None:
    await conn.execute(_DDL)


async def enqueue(conn: asyncpg.Connection, envelope: EventEnvelope) -> None:
    """MUST be called within the same transaction as the domain write."""
    await conn.execute(
        "INSERT INTO event_outbox (event_id, envelope) VALUES ($1, $2::jsonb)",
        envelope.event_id,
        envelope.model_dump_json(),
    )


_BATCH_SIZE = 50
_PURGE_INTERVAL_SECONDS = 600.0
_PURGE_BATCH = 1000


def _retention_hours() -> float:
    return float(os.environ.get("HOLON_OUTBOX_RETENTION_HOURS") or 168)


async def _quarantine(row, envelope: EventEnvelope, exc: Exception, dlq_producer: Optional[EventProducer]) -> None:
    logger.exception("poison outbox row %s failed registry validation, skipping", row["id"])
    if dlq_producer is None:
        return
    try:
        await dlq_producer.publish(
            make_dlq_envelope(
                original_topic=envelope.topic(),
                original_event_type=envelope.event_type,
                tenant_id=envelope.tenant_id,
                error=str(exc),
                raw_payload=envelope.payload,
            )
        )
    except Exception:
        logger.exception("failed to publish quarantined outbox row %s to DLQ", row["id"])


async def relay_batch(
    conn: asyncpg.Connection,
    producer: EventProducer,
    *,
    dlq_producer: Optional[EventProducer] = None,
    batch_size: int = _BATCH_SIZE,
) -> int:
    """Publishes up to `batch_size` unpublished rows and returns how many it
    claimed. Rows are locked with SKIP LOCKED so replicas relay disjoint
    batches. A send failure keeps the rows already sent marked, then raises.
    """
    failure: Optional[BaseException] = None
    async with conn.transaction():
        rows = await conn.fetch(
            "SELECT id, envelope FROM event_outbox WHERE published_at IS NULL "
            "ORDER BY id ASC LIMIT $1 FOR UPDATE SKIP LOCKED",
            batch_size,
        )
        for row in rows:
            envelope = EventEnvelope.model_validate_json(row["envelope"])
            try:
                registry.validate(envelope.event_type, envelope.schema_version, envelope.payload)
            except (registry.UnknownEventTypeError, registry.UnknownSchemaVersionError, ValidationError) as exc:
                await _quarantine(row, envelope, exc, dlq_producer)
            else:
                try:
                    await producer.publish(envelope)
                except Exception as exc:  # broker/network: transient, see relay_forever
                    failure = exc
                    break
            await conn.execute("UPDATE event_outbox SET published_at = now() WHERE id = $1", row["id"])
    if failure is not None:
        raise failure
    return len(rows)


async def purge_published(conn: asyncpg.Connection, *, retention_hours: float, batch: int = _PURGE_BATCH) -> int:
    """Deletes published rows older than the retention, in bounded batches."""
    total = 0
    while True:
        status = await conn.execute(
            "DELETE FROM event_outbox WHERE id IN ("
            "SELECT id FROM event_outbox WHERE published_at < now() - make_interval(secs => $1) "
            "ORDER BY published_at LIMIT $2)",
            retention_hours * 3600.0,
            batch,
        )
        deleted = int(status.rsplit(" ", 1)[-1])
        total += deleted
        if deleted < batch:
            return total


async def relay_forever(
    pool: asyncpg.Pool,
    producer: EventProducer,
    poll_interval: float = 1.0,
    *,
    dlq_producer: Optional[EventProducer] = None,
) -> None:
    """Relays outbox rows to the bus.

    Only a registry-validation failure (a genuinely poison row) is skipped
    in place, matching `catalog.consume_events`'s poison-message handling
    (`published_at` set anyway, and — if `dlq_producer` is given — also
    quarantined onto the real Dead Letter Queue instead of only a
    log line). A broker/network error from `producer.publish`'s actual
    send is a *different* failure class — transient, not deterministic —
    and must propagate to the outer retry loop instead. Validated
    explicitly here, before the send, so the two failure classes can be
    told apart.

    A full batch is followed by the next one at once. Published rows older
    than `HOLON_OUTBOX_RETENTION_HOURS` (default 168) are purged every
    ten minutes.
    """
    loop = asyncio.get_running_loop()
    next_purge = loop.time()
    while True:
        claimed = 0
        try:
            async with pool.acquire() as conn:
                claimed = await relay_batch(conn, producer, dlq_producer=dlq_producer)
                if loop.time() >= next_purge:
                    next_purge = loop.time() + _PURGE_INTERVAL_SECONDS
                    await purge_published(conn, retention_hours=_retention_hours())
        except Exception:  # noqa: BLE001 — the relay must never die silently
            logger.exception("outbox relay error, retrying in %ss", poll_interval)
            claimed = 0
        if claimed < _BATCH_SIZE:
            await asyncio.sleep(poll_interval)
