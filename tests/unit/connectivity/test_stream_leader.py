"""Kafka streams run on the scheduler leader only and stop once disabled, deleted or changed."""

from __future__ import annotations

import asyncio
import logging
import os
import sys
import types
from pathlib import Path
from unittest.mock import MagicMock

import pytest

os.environ.setdefault("HOLON_TENANT_ID", "acme")
os.environ.setdefault("HOLON_WORKSPACE_ID", "main")
os.environ.setdefault("HOLON_JWT_SECRET", "unit-test-secret")
os.environ.setdefault("HOLON_DB_URL", "postgresql://holon:holon@localhost:5432/holon_connectivity")
os.environ.setdefault("HOLON_KNOWLEDGE_URL", "http://localhost:8003")
os.environ.setdefault("HOLON_KAFKA_BOOTSTRAP", "localhost:9092")
os.environ.setdefault("HOLON_SPICEDB_URL", "http://localhost:8443")
os.environ.setdefault("HOLON_SPICEDB_PRESHARED_KEY", "change-me")
os.environ.setdefault("HOLON_OPA_URL", "http://localhost:8181")
os.environ.setdefault("HOLON_ICEBERG_CATALOG_URI", "http://localhost:8181")
os.environ.setdefault("HOLON_ICEBERG_WAREHOUSE", "s3://holon-warehouse/")
os.environ.setdefault("HOLON_S3_ENDPOINT", "http://localhost:9000")
os.environ.setdefault("AWS_ACCESS_KEY_ID", "holon")
os.environ.setdefault("AWS_SECRET_ACCESS_KEY", "holon")
os.environ.setdefault("AWS_REGION", "us-east-1")

ROOT = Path(__file__).resolve().parents[3]
sys.path.insert(0, str(ROOT / "libs"))
sys.path.insert(0, str(ROOT / "services" / "connectivity"))

from app import deps, ingest_streams, kafka_stream_registry, stream_connector  # noqa: E402

pytestmark = pytest.mark.unit

_SOURCE = {
    "tenant_id": "acme",
    "name": "orders-stream",
    "topic": "acme.orders",
    "key_field": "id",
    "dataset_name": "orders",
    "batch_interval_seconds": 0.01,
    "status": "active",
}


@pytest.fixture
def streams(monkeypatch):
    started: list[str] = []

    async def consume_forever(*, source, **kwargs):
        started.append(source["name"])
        await asyncio.Event().wait()

    active: list[dict] = []

    async def list_all_active(pool):
        return list(active)

    monkeypatch.setattr(stream_connector, "consume_stream_forever", consume_forever)
    monkeypatch.setattr(kafka_stream_registry, "list_all_active", list_all_active)
    monkeypatch.setattr(deps, "kafka_stream_tasks", {})
    monkeypatch.setattr(deps, "stream_leader", False)
    return types.SimpleNamespace(started=started, active=active)


def test_only_the_leader_starts_stream_consumers(streams) -> None:
    async def run() -> None:
        streams.active.append(_SOURCE)
        await ingest_streams.reconcile_kafka_streams(None)
        assert deps.kafka_stream_tasks == {}

        deps.stream_leader = True
        await ingest_streams.reconcile_kafka_streams(None)
        await asyncio.sleep(0)
        assert streams.started == ["orders-stream"]

        streams.active.clear()
        await ingest_streams.reconcile_kafka_streams(None)
        assert deps.kafka_stream_tasks == {}

    asyncio.run(run())


def test_leader_restarts_a_stream_whose_task_ended(streams) -> None:
    async def run() -> None:
        deps.stream_leader = True
        streams.active.append(_SOURCE)
        await ingest_streams.reconcile_kafka_streams(None)
        first = deps.kafka_stream_tasks[("acme", "orders-stream")]
        first.cancel()
        await asyncio.sleep(0)
        await ingest_streams.reconcile_kafka_streams(None)
        assert deps.kafka_stream_tasks[("acme", "orders-stream")] is not first
        ingest_streams.stop_kafka_stream_tasks()
        assert deps.kafka_stream_tasks == {}

    asyncio.run(run())


class _Message:
    def __init__(self, value, offset: int) -> None:
        self.value = value
        self.topic = "acme.orders"
        self.partition = 0
        self.offset = offset


class _Consumer:
    def __init__(self, *args, **kwargs) -> None:
        self.messages = [_Message({"email": "jane@example.com"}, 41), _Message({"email": "joe@example.com"}, 42)]
        self.stopped = False

    async def start(self) -> None:
        pass

    async def stop(self) -> None:
        self.stopped = True

    async def getone(self):
        if self.messages:
            return self.messages.pop(0)
        await asyncio.Event().wait()

    async def commit(self) -> None:
        pass


def test_consumer_stops_when_the_stream_is_disabled_and_never_logs_payloads(monkeypatch, caplog) -> None:
    writes: list = []

    async def noop(*args, **kwargs):
        return None

    async def load_state(pool, tenant_id, name):
        return {"k1": {"id": "k1"}}

    async def get_source(pool, tenant_id, name):
        return {**_SOURCE, "status": "disabled"}

    monkeypatch.setattr(stream_connector, "AIOKafkaConsumer", _Consumer)
    monkeypatch.setattr(kafka_stream_registry, "assert_topic_available", noop)
    monkeypatch.setattr(kafka_stream_registry, "load_state", load_state)
    monkeypatch.setattr(kafka_stream_registry, "get_source", get_source)
    monkeypatch.setattr(kafka_stream_registry, "persist_state", lambda *a, **k: writes.append(a))
    monkeypatch.setattr(stream_connector.iceberg_writer, "write_snapshot", lambda *a, **k: writes.append(a))

    with caplog.at_level(logging.WARNING, logger="connectivity.stream"):
        asyncio.run(
            asyncio.wait_for(
                stream_connector.consume_stream_forever(
                    source=_SOURCE,
                    kafka_bootstrap="x",
                    iceberg_config={},
                    connector_urn="hl:acme:global:connector:kafka-stream-orders-stream",
                    record_sync=noop,
                    pool=None,
                ),
                timeout=5,
            )
        )

    assert writes == []
    text = caplog.text
    assert "skipped 2 message(s)" in text and "offset=42" in text and "['email']" in text
    assert "example.com" not in text


@pytest.mark.parametrize(
    ("current", "expected"),
    [
        (_SOURCE, True),
        (None, False),
        ({**_SOURCE, "status": "disabled"}, False),
        ({**_SOURCE, "topic": "acme.other"}, False),
    ],
)
def test_still_current(current, expected) -> None:
    assert stream_connector._still_current(_SOURCE, current) is expected


def test_a_stream_at_its_key_cap_keeps_known_keys_and_drops_new_ones(monkeypatch) -> None:
    persisted: list[dict] = []
    calls = {"n": 0}

    class _KeyedConsumer(_Consumer):
        def __init__(self, *args, **kwargs) -> None:
            super().__init__()
            self.messages = [_Message({"id": "k1", "v": 2}, 1), _Message({"id": "k2"}, 2), _Message({"id": "k3"}, 3)]

    async def noop(*args, **kwargs):
        return None

    async def load_state(pool, tenant_id, name):
        return {"k1": {"id": "k1", "v": 1}}

    async def get_source(pool, tenant_id, name):
        calls["n"] += 1
        return _SOURCE if calls["n"] == 1 else {**_SOURCE, "status": "disabled"}

    async def persist_state(pool, tenant_id, name, changed):
        persisted.append(dict(changed))

    monkeypatch.setattr(stream_connector, "_MAX_STREAM_KEYS", 2)
    monkeypatch.setattr(stream_connector, "AIOKafkaConsumer", _KeyedConsumer)
    monkeypatch.setattr(kafka_stream_registry, "assert_topic_available", noop)
    monkeypatch.setattr(kafka_stream_registry, "load_state", load_state)
    monkeypatch.setattr(kafka_stream_registry, "get_source", get_source)
    monkeypatch.setattr(kafka_stream_registry, "persist_state", persist_state)
    monkeypatch.setattr(stream_connector.iceberg_writer, "write_snapshot", lambda *a, **k: MagicMock(snapshot_id=1))

    asyncio.run(
        asyncio.wait_for(
            stream_connector.consume_stream_forever(
                source=_SOURCE,
                kafka_bootstrap="x",
                iceberg_config={},
                connector_urn="hl:acme:global:connector:kafka-stream-orders-stream",
                record_sync=noop,
                pool=None,
            ),
            timeout=5,
        )
    )

    assert persisted and set(persisted[0]) == {"k1", "k2"}
    assert persisted[0]["k1"]["v"] == 2
