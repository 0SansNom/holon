"""Automation Platform — Agent Chain Trigger.

Handles event-triggered agent session chaining with depth-limit checks.
"""

from __future__ import annotations

import asyncio
import logging
import os
from typing import Optional
from urllib.parse import quote

import httpx

from holon_common import (
    CircuitBreaker,
    CircuitBreakerOpenError,
    EventConsumer,
    Principal,
    active_jwt,
    build_urn,
    issue_token,
)
from holon_common.audit import emit_audit

logger = logging.getLogger("automation.agent_chain_trigger")

_TIMEOUT_SECONDS = 10.0
# Default agent principal local name for chained execution hops
DEFAULT_CHAIN_AGENT_LOCAL_NAME = "ingest-bot"


def _mint(principal: Principal, jwt_secret: str, *, ttl_seconds: int = 60) -> str:
    try:
        secret, kid, secrets_map = active_jwt()
        return issue_token(principal, secret, ttl_seconds=ttl_seconds, kid=kid, secrets=secrets_map)
    except RuntimeError:
        return issue_token(principal, jwt_secret, ttl_seconds=ttl_seconds)


def chain_agent_local_name() -> str:
    return (os.environ.get("HOLON_CHAIN_TRIGGER_AGENT_LOCAL_NAME") or DEFAULT_CHAIN_AGENT_LOCAL_NAME).strip() or (
        DEFAULT_CHAIN_AGENT_LOCAL_NAME
    )


def chain_agent_principal(
    tenant_id: str,
    *,
    on_behalf_of: Optional[str] = None,
    country: Optional[str] = None,
    on_behalf_of_country: Optional[str] = None,
) -> Principal:
    """Return principal for chained agent execution hops."""
    local = chain_agent_local_name()
    effective_mandant_country = (
        on_behalf_of_country if on_behalf_of_country is not None else (country if on_behalf_of else None)
    )
    return Principal(
        urn=build_urn(tenant_id, "global", "agent", local),
        type="agent",
        tenant_id=tenant_id,
        display_name="Ingest Bot" if local == DEFAULT_CHAIN_AGENT_LOCAL_NAME else local,
        on_behalf_of=on_behalf_of,
        country=country,
        on_behalf_of_country=effective_mandant_country,
    )


async def _spawn_next_session(
    client: httpx.AsyncClient,
    breaker: CircuitBreaker,
    *,
    tenant_id: str,
    causation_id: str,
    causation_depth: int,
    max_chain_depth: int,
    on_behalf_of: Optional[str],
    country: Optional[str] = None,
    on_behalf_of_country: Optional[str] = None,
    intelligence_url: str,
    jwt_secret: str,
) -> None:
    principal = chain_agent_principal(
        tenant_id,
        on_behalf_of=on_behalf_of,
        country=country,
        on_behalf_of_country=on_behalf_of_country,
    )
    token = _mint(principal, jwt_secret, ttl_seconds=60)
    headers = {"Authorization": f"Bearer {token}"}

    async def _create_session() -> dict:
        response = await client.post(
            f"{intelligence_url}/sessions",
            headers=headers,
            json={
                "causation_id": causation_id,
                "causation_depth": causation_depth,
                "chain_trigger": True,
                "max_chain_depth": max_chain_depth,
            },
        )
        response.raise_for_status()
        return response.json()

    session = await breaker.call(_create_session)

    async def _run_turn() -> dict:
        safe_session_urn = quote(session["urn"], safe="")
        response = await client.post(
            f"{intelligence_url}/sessions/{safe_session_urn}/turns",
            headers=headers,
            json={
                "message": (
                    f"Automated chain-trigger turn at depth {causation_depth}. "
                    "Reply with a short acknowledgement; do not use any tools."
                )
            },
        )
        response.raise_for_status()
        return response.json()

    await breaker.call(_run_turn)
    emit_audit(
        category="action",
        action="automation.agent_chain.spawned",
        outcome="success",
        tenant_id=tenant_id,
        actor_urn=chain_agent_principal(tenant_id, on_behalf_of=on_behalf_of).urn,
        actor_type="agent",
        resource_type="agent_session",
        resource_urn=session.get("urn"),
        extra={"causation_depth": causation_depth, "max_chain_depth": max_chain_depth},
    )


def _chain_depths(payload: dict) -> Optional[tuple[int, int]]:
    """(depth, max_chain_depth) from a completion event, or None when malformed."""
    depth = payload.get("causation_depth", 0)
    max_chain_depth = payload.get("max_chain_depth", 10)
    for value in (depth, max_chain_depth):
        if isinstance(value, bool) or not isinstance(value, int):
            return None
    if depth < 0:
        return None
    return depth, min(max(1, max_chain_depth), 10)


async def consume_events(
    consumer: EventConsumer,
    *,
    intelligence_url: str,
    jwt_secret: str,
    max_transient_retries: int = 5,
    retry_base_delay: float = 1.0,
) -> None:
    """Consume Intelligence session completion events to spawn chained agent sessions."""
    async with httpx.AsyncClient(
        timeout=_TIMEOUT_SECONDS, limits=httpx.Limits(max_connections=20, max_keepalive_connections=10)
    ) as client:
        breaker = CircuitBreaker(name="intelligence-chain-trigger", failure_threshold=5, cooldown_seconds=30.0)

        await consumer.start()
        async for event in consumer:
            last_transient_exc: Optional[Exception] = None
            for attempt in range(max_transient_retries + 1):
                try:
                    if event.event_type != "intelligence.agent.session_completed":
                        await consumer.commit()
                        last_transient_exc = None
                        break
                    if not event.payload.get("chain_trigger"):
                        await consumer.commit()
                        last_transient_exc = None
                        break
                    depths = _chain_depths(event.payload)
                    if depths is None:
                        logger.warning(
                            "agent chain event %s has an invalid causation_depth/max_chain_depth; not chaining",
                            event.event_id,
                        )
                        await consumer.commit()
                        last_transient_exc = None
                        break
                    depth, max_chain_depth = depths
                    next_depth = depth + 1
                    if next_depth > max_chain_depth:
                        logger.info(
                            "agent chain cut off after depth %d (max_chain_depth=%d) for session %s — loop guard",
                            depth, max_chain_depth, event.payload.get("session_urn"),
                        )
                        emit_audit(
                            category="action",
                            action="automation.agent_chain.cutoff",
                            outcome="deny",
                            tenant_id=event.tenant_id,
                            resource_type="agent_session",
                            resource_urn=event.payload.get("session_urn"),
                            reason="max_chain_depth",
                            extra={"depth": depth, "max_chain_depth": max_chain_depth},
                        )
                        await consumer.commit()
                        last_transient_exc = None
                        break
                    await _spawn_next_session(
                        client,
                        breaker,
                        tenant_id=event.tenant_id,
                        causation_id=event.event_id,
                        causation_depth=next_depth,
                        max_chain_depth=max_chain_depth,
                        on_behalf_of=event.payload.get("on_behalf_of"),
                        country=event.payload.get("country"),
                        on_behalf_of_country=event.payload.get("on_behalf_of_country"),
                        intelligence_url=intelligence_url,
                        jwt_secret=jwt_secret,
                    )
                    await consumer.commit()
                    last_transient_exc = None
                    break
                except (httpx.HTTPError, CircuitBreakerOpenError, OSError, TimeoutError) as exc:
                    last_transient_exc = exc
                    if attempt < max_transient_retries:
                        delay = min(30.0, retry_base_delay * (2 ** attempt))
                        logger.warning(
                            "agent chain trigger failed for event %s (attempt %d/%d) — retrying in %.2fs",
                            event.event_id, attempt + 1, max_transient_retries + 1, delay,
                        )
                        if delay > 0:
                            await asyncio.sleep(delay)
                    else:
                        logger.exception(
                            "agent chain trigger failed permanently after %d attempts for event %s — quarantining",
                            max_transient_retries + 1, event.event_id,
                        )
                except Exception as exc:
                    logger.exception(
                        "permanent failure handling agent chain trigger event %s — quarantining",
                        event.event_id,
                    )
                    last_transient_exc = exc
                    break

            if last_transient_exc is not None:
                dlq_attempt = 0
                while not await consumer.quarantine_envelope(event, last_transient_exc):
                    delay = min(30.0, max(retry_base_delay, 0.1) * (2 ** min(dlq_attempt, 6)))
                    await asyncio.sleep(delay)
                    dlq_attempt += 1
                await consumer.commit()
