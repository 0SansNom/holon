"""Kafka stream task lifecycle helpers for Connectivity."""
from __future__ import annotations

import asyncio
import functools
import logging

from holon_common import EventActor, HolonError, Principal, build_urn

from . import deps, kafka_stream_registry, stream_connector
from .ingest_sync import _finalize_sync
from .deps import ICEBERG_CONFIG, KAFKA_BOOTSTRAP, STREAM_INGEST_URN, WORKFLOW_ENGINE_URN

logger = logging.getLogger("connectivity.scheduler")


def _kafka_stream_task_key(tenant_id: str, name: str) -> tuple[str, str]:
    return (tenant_id, name)

def _spawn_kafka_stream_task(source: dict) -> None:
    """Start or restart a Kafka stream consumer task, on the scheduler leader only.

    Each consumer snapshots every key it has seen, so two replicas splitting the
    partitions would overwrite each other's table with partial views.
    """
    if not deps.stream_leader:
        return
    key = _kafka_stream_task_key(source["tenant_id"], source["name"])
    existing = deps.kafka_stream_tasks.get(key)
    if existing is not None and not existing.done():
        existing.cancel()
    connector_urn = build_urn(source["tenant_id"], "global", "connector", f"kafka-stream-{source['name']}")
    deps.kafka_stream_tasks[key] = asyncio.create_task(
        stream_connector.consume_stream_forever(
            source=source,
            kafka_bootstrap=KAFKA_BOOTSTRAP,
            iceberg_config=ICEBERG_CONFIG,
            connector_urn=connector_urn,
            pool=deps.pool,
            record_sync=functools.partial(
                _finalize_sync,
                actor=EventActor(type="service_account", urn=STREAM_INGEST_URN, on_behalf_of=None),
            ),
        )
    )

def _cancel_kafka_stream_task(tenant_id: str, name: str) -> None:
    key = _kafka_stream_task_key(tenant_id, name)
    task = deps.kafka_stream_tasks.pop(key, None)
    if task is not None and not task.done():
        task.cancel()

async def reconcile_kafka_streams(pool) -> None:
    """Leader: run exactly the active streams, restarting any whose task ended."""
    active = {
        _kafka_stream_task_key(source["tenant_id"], source["name"]): source
        for source in await kafka_stream_registry.list_all_active(pool)
    }
    for key, task in list(deps.kafka_stream_tasks.items()):
        if key not in active or task.done():
            _cancel_kafka_stream_task(*key)
    for key, source in active.items():
        if key not in deps.kafka_stream_tasks:
            _spawn_kafka_stream_task(source)


def stop_kafka_stream_tasks() -> None:
    for key in list(deps.kafka_stream_tasks):
        _cancel_kafka_stream_task(*key)


def _kafka_stream_not_found(name: str) -> HolonError:
    return HolonError.not_found("KafkaStreamNotFound", f"no Kafka stream registered as {name!r}", name=name)

def _plugin_not_found(name: str) -> HolonError:
    return HolonError.not_found("PluginNotFound", f"no plugin registered as {name!r}", name=name)

def _source_not_found(name: str) -> HolonError:
    return HolonError.not_found("SourceNotFound", f"no source registered as {name!r}", name=name)

def _require_workflow_engine(principal: Principal) -> None:
    """Verify caller is the Automation Workflow Engine service account."""
    if principal.type != "service_account" or principal.urn != WORKFLOW_ENGINE_URN:
        raise HolonError.forbidden(
            "AutomationOnlyEndpoint",
            "close-account is restricted to Automation's Workflow Engine — use the approval flow",
        )

