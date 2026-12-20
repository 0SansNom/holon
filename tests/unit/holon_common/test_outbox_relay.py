"""Outbox relay: replicas claim disjoint rows, failures keep sent rows marked, old rows are purged."""

from __future__ import annotations

import asyncio
from contextlib import asynccontextmanager

import pytest

from holon_common import outbox, registry
from holon_common.events import EventActor, EventEnvelope


def _envelope(event_id: str) -> EventEnvelope:
    return EventEnvelope(
        event_id=event_id,
        event_type="identity.token.revoked",
        tenant_id="acme",
        aggregate_type="token",
        aggregate_id=event_id,
        correlation_id=event_id,
        partition_key=event_id,
        producer="test",
        actor=EventActor(type="service_account", urn="hl:acme:global:service-account:t"),
        payload={"jti": event_id},
    )


class _Conn:
    def __init__(self, rows: list[dict]) -> None:
        self.rows = rows
        self.queries: list[str] = []
        self.published: list[int] = []
        self.delete_results: list[int] = []

    @asynccontextmanager
    async def _tx(self):
        yield

    def transaction(self):
        return self._tx()

    async def fetch(self, query: str, *args):
        self.queries.append(query)
        return self.rows[: args[0]]

    async def execute(self, query: str, *args):
        self.queries.append(query)
        if query.startswith("UPDATE"):
            self.published.append(args[0])
            return "UPDATE 1"
        return f"DELETE {self.delete_results.pop(0)}"


class _Producer:
    def __init__(self, fail_on: set[str] | None = None) -> None:
        self.sent: list[str] = []
        self.fail_on = fail_on or set()

    async def publish(self, envelope: EventEnvelope) -> None:
        if envelope.event_id in self.fail_on:
            raise ConnectionError("broker down")
        self.sent.append(envelope.event_id)


@pytest.fixture(autouse=True)
def _valid(monkeypatch) -> None:
    monkeypatch.setattr(registry, "validate", lambda *a, **k: None)


def _rows(*ids: str) -> list[dict]:
    return [{"id": i, "envelope": _envelope(event_id).model_dump_json()} for i, event_id in enumerate(ids, 1)]


def test_batch_is_claimed_with_skip_locked_and_marked() -> None:
    conn = _Conn(_rows("e1", "e2"))
    producer = _Producer()
    assert asyncio.run(outbox.relay_batch(conn, producer)) == 2
    assert "FOR UPDATE SKIP LOCKED" in conn.queries[0]
    assert producer.sent == ["e1", "e2"]
    assert conn.published == [1, 2]


def test_send_failure_keeps_earlier_rows_marked_and_raises() -> None:
    conn = _Conn(_rows("e1", "e2", "e3"))
    producer = _Producer(fail_on={"e2"})
    with pytest.raises(ConnectionError):
        asyncio.run(outbox.relay_batch(conn, producer))
    assert conn.published == [1]


def test_poison_row_is_marked_without_sending(monkeypatch) -> None:
    def reject(*a, **k):
        raise registry.UnknownEventTypeError("nope")

    monkeypatch.setattr(registry, "validate", reject)
    conn = _Conn(_rows("e1"))
    producer = _Producer()
    dlq = _Producer()
    assert asyncio.run(outbox.relay_batch(conn, producer, dlq_producer=dlq)) == 1
    assert producer.sent == []
    assert len(dlq.sent) == 1
    assert conn.published == [1]


def test_purge_deletes_in_batches_until_short() -> None:
    conn = _Conn([])
    conn.delete_results = [2, 1]
    assert asyncio.run(outbox.purge_published(conn, retention_hours=1, batch=2)) == 3
    assert all("published_at <" in q for q in conn.queries)


def test_relay_forever_skips_the_sleep_after_a_full_batch(monkeypatch) -> None:
    batches = [outbox._BATCH_SIZE, 0]
    sleeps: list[float] = []

    async def fake_batch(conn, producer, *, dlq_producer=None):
        return batches.pop(0)

    async def fake_purge(conn, *, retention_hours):
        return 0

    class _Stop(Exception):
        pass

    async def fake_sleep(seconds):
        sleeps.append(seconds)
        raise _Stop

    class _Pool:
        @asynccontextmanager
        async def _acquire(self):
            yield object()

        def acquire(self):
            return self._acquire()

    monkeypatch.setattr(outbox, "relay_batch", fake_batch)
    monkeypatch.setattr(outbox, "purge_published", fake_purge)
    monkeypatch.setattr(outbox.asyncio, "sleep", fake_sleep)
    with pytest.raises(_Stop):
        asyncio.run(outbox.relay_forever(_Pool(), _Producer()))
    assert batches == []
    assert sleeps == [1.0]
