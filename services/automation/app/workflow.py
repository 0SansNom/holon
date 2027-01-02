"""Automation Platform — Workflow Engine.

Sagas are implemented by the Workflow Engine (Automation), with persisted state
and declared compensation steps.
"""

from __future__ import annotations

import asyncio
import logging
import os
from urllib.parse import quote
import uuid
from typing import Optional

import asyncpg
import httpx

from holon_common import (
    CircuitBreaker,
    CircuitBreakerOpenError,
    EventActor,
    EventConsumer,
    EventEnvelope,
    Principal,
    active_jwt,
    build_urn,
    is_production,
    issue_token,
    outbox,
)
from holon_common.audit import emit_audit
from holon_common.correlation import current_correlation_id

logger = logging.getLogger("automation.workflow")

_TIMEOUT_SECONDS = 10.0

WRITEBACK_FAILURE_SENTINEL = "__simulate_failure__"
FAILURE_HOOK_ENV = "HOLON_AUTOMATION_FAILURE_HOOK"


def failure_hook_enabled() -> bool:
    """The saga test hook needs an explicit opt-in and is never active in production."""
    raw = (os.environ.get(FAILURE_HOOK_ENV) or "").strip().lower()
    return raw in {"1", "true", "yes"} and not is_production()


def _mint(principal: Principal, jwt_secret: str, *, ttl_seconds: int = 60) -> str:
    """Mint JWT token for internal service calls."""
    try:
        secret, kid, secrets_map = active_jwt()
        return issue_token(principal, secret, ttl_seconds=ttl_seconds, kid=kid, secrets=secrets_map)
    except RuntimeError:
        return issue_token(principal, jwt_secret, ttl_seconds=ttl_seconds)


WORKFLOW_ENGINE_URN_NAME = "automation-workflow-engine"


def _workflow_engine_principal(tenant_id: str) -> Principal:
    return Principal(
        urn=build_urn(tenant_id, "global", "service-account", WORKFLOW_ENGINE_URN_NAME),
        type="service_account",
        tenant_id=tenant_id,
        display_name="Automation Workflow Engine",
    )


async def get_workflow_execution(
    pool: asyncpg.Pool, approval_id: int, *, tenant_id: str
) -> Optional[dict]:
    row = await pool.fetchrow(
        "SELECT * FROM workflow_execution WHERE approval_id = $1 AND tenant_id = $2 ORDER BY id DESC LIMIT 1",
        approval_id,
        tenant_id,
    )
    return dict(row) if row else None


async def _fetch_writeback_dataset(
    client: httpx.AsyncClient, *, tenant_id: str, action_name: str, knowledge_url: str, jwt_secret: str
) -> Optional[str]:
    """Fetch writeback dataset name for an action type from Knowledge."""
    token = _mint(_workflow_engine_principal(tenant_id), jwt_secret, ttl_seconds=60)
    safe_action = quote(action_name, safe="")
    response = await client.get(
        f"{knowledge_url}/api/holon/actions/{safe_action}",
        headers={"Authorization": f"Bearer {token}"},
    )
    response.raise_for_status()
    return response.json().get("writeback_dataset")


async def _notify_generic_write_target(
    client: httpx.AsyncClient,
    breaker: CircuitBreaker,
    *,
    tenant_id: str,
    dataset_name: str,
    instance_id: str,
    edits: dict,
    connectivity_url: str,
    jwt_secret: str,
) -> None:
    """Send writeback payload to Connectivity service."""
    token = _mint(_workflow_engine_principal(tenant_id), jwt_secret, ttl_seconds=60)

    async def _do() -> httpx.Response:
        safe_dataset = quote(dataset_name, safe="")
        safe_instance = quote(instance_id, safe="")
        response = await client.post(
            f"{connectivity_url}/source/{safe_dataset}/{safe_instance}/write",
            json={"edits": edits},
            headers={"Authorization": f"Bearer {token}"},
        )
        response.raise_for_status()
        return response

    await breaker.call(_do)


async def _request_compensation(
    client: httpx.AsyncClient,
    breaker: CircuitBreaker,
    *,
    tenant_id: str,
    approval_id: int,
    error: str,
    knowledge_url: str,
    jwt_secret: str,
) -> None:
    """Request approval compensation in Knowledge service."""
    token = _mint(_workflow_engine_principal(tenant_id), jwt_secret, ttl_seconds=60)

    async def _do() -> httpx.Response:
        response = await client.post(
            f"{knowledge_url}/api/holon/internal/approvals/{approval_id}/compensate",
            json={"error": error},
            headers={"Authorization": f"Bearer {token}"},
        )
        response.raise_for_status()
        return response

    await breaker.call(_do)


def _publish_event(*, tenant_id: str, workspace_id: str, instance_urn: str, action_name: str, approval_id: int) -> EventEnvelope:
    event_id = uuid.uuid4().hex
    actor = _workflow_engine_principal(tenant_id)
    return EventEnvelope(
        event_id=event_id,
        event_type="automation.workflow.completed",
        tenant_id=tenant_id,
        workspace_id=workspace_id,
        aggregate_type="Workflow",
        aggregate_id=instance_urn,
        correlation_id=current_correlation_id() or event_id,
        partition_key=f"{tenant_id}/{instance_urn}",
        producer="automation-platform@0.1.0",
        actor=EventActor(type=actor.type, urn=actor.urn, on_behalf_of=actor.on_behalf_of),
        payload={"workflow_name": action_name, "approval_id": approval_id, "instance_urn": instance_urn},
    )


async def _run_workflow(
    pool: asyncpg.Pool,
    client: httpx.AsyncClient,
    connectivity_breaker: CircuitBreaker,
    knowledge_breaker: CircuitBreaker,
    *,
    tenant_id: str,
    workspace_id: str,
    approval_id: int,
    action_name: str,
    instance_urn: str,
    reason: str = "",
    dataset_name: str,
    instance_id: str,
    edits: Optional[dict] = None,
    connectivity_url: str,
    knowledge_url: str,
    jwt_secret: str,
) -> None:
    existing = await pool.fetchrow(
        "SELECT id, status FROM workflow_execution WHERE tenant_id = $1 AND approval_id = $2 "
        "ORDER BY id DESC LIMIT 1",
        tenant_id,
        approval_id,
    )
    if existing and existing["status"] in ("completed", "compensated"):
        logger.info(
            "workflow for approval %s (tenant %s) already %s, skipping duplicate execution",
            approval_id,
            tenant_id,
            existing["status"],
        )
        return

    execution_id = await pool.fetchval(
        "INSERT INTO workflow_execution (tenant_id, approval_id, action_name, status) VALUES ($1, $2, $3, 'running') RETURNING id",
        tenant_id, approval_id, action_name,
    )

    try:
        if reason == WRITEBACK_FAILURE_SENTINEL and failure_hook_enabled():
            raise httpx.HTTPError("simulated downstream failure")
        await _notify_generic_write_target(
            client, connectivity_breaker,
            tenant_id=tenant_id, dataset_name=dataset_name, instance_id=instance_id, edits=edits or {},
            connectivity_url=connectivity_url, jwt_secret=jwt_secret,
        )
    except (httpx.HTTPError, CircuitBreakerOpenError) as exc:
        error = str(exc)
        await pool.execute(
            "UPDATE workflow_execution SET status = 'compensated', error = $1, updated_at = now() WHERE id = $2",
            error, execution_id,
        )
        try:
            await _request_compensation(
                client, knowledge_breaker,
                tenant_id=tenant_id, approval_id=approval_id, error=error,
                knowledge_url=knowledge_url, jwt_secret=jwt_secret,
            )
        except (httpx.HTTPError, CircuitBreakerOpenError):
            logger.exception("compensation callback to Knowledge failed for approval %s", approval_id)
        emit_audit(
            category="action",
            action="automation.workflow.compensated",
            outcome="failure",
            tenant_id=tenant_id,
            actor_urn=build_urn(tenant_id, "global", "service-account", WORKFLOW_ENGINE_URN_NAME),
            actor_type="service_account",
            resource_type="object",
            resource_urn=instance_urn,
            reason=error,
            extra={"approval_id": approval_id, "action_name": action_name},
        )
        return

    await pool.execute(
        "UPDATE workflow_execution SET status = 'completed', updated_at = now() WHERE id = $1", execution_id
    )
    async with pool.acquire() as conn, conn.transaction():
        await outbox.enqueue(
            conn,
            _publish_event(
                tenant_id=tenant_id, workspace_id=workspace_id, instance_urn=instance_urn,
                action_name=action_name, approval_id=approval_id,
            ),
        )
    emit_audit(
        category="action",
        action="automation.workflow.completed",
        outcome="success",
        tenant_id=tenant_id,
        actor_urn=build_urn(tenant_id, "global", "service-account", WORKFLOW_ENGINE_URN_NAME),
        actor_type="service_account",
        resource_type="object",
        resource_urn=instance_urn,
        extra={"approval_id": approval_id, "action_name": action_name},
    )


async def _record_failed_execution(
    pool: asyncpg.Pool, *, tenant_id: str, approval_id: int, action_name: str, error: str
) -> None:
    try:
        await pool.execute(
            "INSERT INTO workflow_execution (tenant_id, approval_id, action_name, status, error) "
            "VALUES ($1, $2, $3, 'failed', $4)",
            tenant_id, approval_id, action_name, error,
        )
    except Exception:  # noqa: BLE001 — the DLQ copy is the durable record when Postgres is down
        logger.exception("could not record failed workflow for approval %s", approval_id)


async def consume_events(
    pool: asyncpg.Pool,
    consumer: EventConsumer,
    *,
    workspace_id: str,
    connectivity_url: str,
    knowledge_url: str,
    jwt_secret: str,
    max_transient_retries: int = 5,
    retry_base_delay: float = 1.0,
) -> None:
    """Consume Knowledge events to execute writeback workflows for approved actions."""
    async with httpx.AsyncClient(
        timeout=_TIMEOUT_SECONDS, limits=httpx.Limits(max_connections=20, max_keepalive_connections=10)
    ) as client:
        connectivity_breaker = CircuitBreaker(name="connectivity-writeback", failure_threshold=5, cooldown_seconds=30.0)
        knowledge_breaker = CircuitBreaker(name="knowledge-compensate", failure_threshold=5, cooldown_seconds=30.0)

        await consumer.start()
        async for event in consumer:
            last_transient_exc: Optional[Exception] = None
            for attempt in range(max_transient_retries + 1):
                try:
                    if event.event_type != "knowledge.action.invoked":
                        await consumer.commit()
                        last_transient_exc = None
                        break
                    action_name = event.payload["action_name"]
                    approval_id = event.payload.get("approval_id")
                    if approval_id is None:
                        await consumer.commit()
                        last_transient_exc = None
                        break
                    instance_urn = event.payload["instance_urn"]

                    edits = event.payload.get("edits")
                    if edits is None:
                        await consumer.commit()
                        last_transient_exc = None
                        break
                    writeback_dataset = await _fetch_writeback_dataset(
                        client, tenant_id=event.tenant_id, action_name=action_name,
                        knowledge_url=knowledge_url, jwt_secret=jwt_secret,
                    )
                    if writeback_dataset is None:
                        await consumer.commit()
                        last_transient_exc = None
                        break
                    _, _, local = instance_urn.rpartition(":")
                    _, _, instance_id = local.rpartition("/")
                    await _run_workflow(
                        pool, client, connectivity_breaker, knowledge_breaker,
                        tenant_id=event.tenant_id,
                        workspace_id=workspace_id,
                        approval_id=approval_id,
                        action_name=action_name,
                        instance_urn=instance_urn,
                        reason=event.payload.get("reason", ""),
                        dataset_name=writeback_dataset,
                        instance_id=instance_id,
                        edits=edits,
                        connectivity_url=connectivity_url,
                        knowledge_url=knowledge_url,
                        jwt_secret=jwt_secret,
                    )
                    await consumer.commit()
                    last_transient_exc = None
                    break
                except (httpx.HTTPError, CircuitBreakerOpenError, asyncpg.PostgresError, OSError, TimeoutError) as exc:
                    last_transient_exc = exc
                    if attempt < max_transient_retries:
                        delay = min(30.0, retry_base_delay * (2 ** attempt))
                        logger.warning(
                            "transient failure processing workflow trigger for event %s (attempt %d/%d) — retrying in %.2fs",
                            event.event_id, attempt + 1, max_transient_retries + 1, delay,
                        )
                        if delay > 0:
                            await asyncio.sleep(delay)
                    else:
                        logger.exception(
                            "transient failure persisted for workflow trigger event %s after %d attempts — quarantining",
                            event.event_id, max_transient_retries + 1,
                        )
                except Exception as exc:
                    logger.exception(
                        "permanent failure processing workflow trigger for event %s — quarantining",
                        event.event_id,
                    )
                    last_transient_exc = exc
                    break

            if last_transient_exc is not None:
                approval_id = (event.payload or {}).get("approval_id")
                if approval_id is not None:
                    await _record_failed_execution(
                        pool, tenant_id=event.tenant_id, approval_id=approval_id,
                        action_name=str(event.payload.get("action_name", "")), error=str(last_transient_exc),
                    )
                dlq_attempt = 0
                while not await consumer.quarantine_envelope(event, last_transient_exc):
                    delay = min(30.0, max(retry_base_delay, 0.1) * (2 ** min(dlq_attempt, 6)))
                    await asyncio.sleep(delay)
                    dlq_attempt += 1
                await consumer.commit()
