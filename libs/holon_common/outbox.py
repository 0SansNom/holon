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
import json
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


_PURGE_INTERVAL_SECONDS = 600.0
_PURGE_BATCH = 1000


def _retention_hours() -> float:
    return float(os.environ.get("HOLON_OUTBOX_RETENTION_HOURS") or 168)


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
        deleted = int(str(status or "DELETE 0").rsplit(" ", 1)[-1])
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
    and must propagate to the outer retry loop instead.
    so much as hiccups, which this host has done more than once this
    session. Validated explicitly here, before the send, specifically so
    the two failure classes can be told apart.

    Published rows older than `HOLON_OUTBOX_RETENTION_HOURS` (default 168)
    are purged every ten minutes.
    """
    loop = asyncio.get_running_loop()
    next_purge = loop.time()
    while True:
        try:
            while True:
                async with pool.acquire() as conn, conn.transaction():
                    row = await conn.fetchrow(
                        "SELECT id, envelope FROM event_outbox WHERE published_at IS NULL "
                        "ORDER BY id ASC LIMIT 1 FOR UPDATE SKIP LOCKED"
                    )
                    if row is None:
                        break
                    envelope: Optional[EventEnvelope] = None
                    try:
                        envelope = EventEnvelope.model_validate_json(row["envelope"])
                        registry.validate(envelope.event_type, envelope.schema_version, envelope.payload)
                    except (registry.UnknownEventTypeError, registry.UnknownSchemaVersionError, ValidationError, ValueError) as exc:
                        logger.exception("poison outbox row %s failed envelope/registry validation, skipping", row["id"])
                        quarantined = True
                        if dlq_producer is not None:
                            if envelope is not None:
                                orig_topic = envelope.topic()
                                orig_event_type = envelope.event_type
                                tenant_id = envelope.tenant_id
                                raw_payload = envelope.payload
                            else:
                                raw = row["envelope"]
                                try:
                                    parsed = json.loads(raw) if isinstance(raw, (str, bytes, bytearray)) else raw
                                except (ValueError, TypeError):
                                    parsed = None
                                if isinstance(parsed, dict):
                                    orig_event_type = str(parsed.get("event_type") or "unknown")
                                    tenant_id = str(parsed.get("tenant_id") or "unknown")
                                    raw_payload = parsed
                                else:
                                    orig_event_type = "unknown"
                                    tenant_id = "unknown"
                                    raw_payload = {"_unparseable": str(raw)}
                                orig_topic = "unknown"
                            try:
                                await dlq_producer.publish(
                                    make_dlq_envelope(
                                        original_topic=orig_topic,
                                        original_event_type=orig_event_type,
                                        tenant_id=tenant_id,
                                        error=str(exc),
                                        raw_payload=raw_payload,
                                    )
                                )
                            except Exception:
                                quarantined = False
                                logger.exception("failed to publish quarantined outbox row %s to DLQ", row["id"])
                        if quarantined:
                            await conn.execute(
                                "UPDATE event_outbox SET published_at = now() WHERE id = $1", row["id"]
                            )
                        continue
                    await producer.publish(envelope)  # broker/network errors propagate — see docstring
                    await conn.execute(
                        "UPDATE event_outbox SET published_at = now() WHERE id = $1", row["id"]
                    )
            if loop.time() >= next_purge:
                next_purge = loop.time() + _PURGE_INTERVAL_SECONDS
                async with pool.acquire() as conn:
                    await purge_published(conn, retention_hours=_retention_hours())
        except Exception:  # noqa: BLE001 — the relay must never die silently
            logger.exception("outbox relay error, retrying in %ss", poll_interval)
        await asyncio.sleep(poll_interval)
