"""Durable Action side effects: the Function side effect and the webhook.

Enqueued in the same transaction as the Action they follow, so an applied
Action always gets its effects and a rolled-back one never does. A worker
runs them afterwards with retries and backoff; a failure never touches the
Action, which has already committed.
"""

from __future__ import annotations

import asyncio
import json
import logging
import os
from typing import Optional

import asyncpg

from .metrics import ACTION_EVENTS

logger = logging.getLogger("knowledge.actions.effects")

MAX_ATTEMPTS = 8
_LEASE_SECONDS = 120
_BATCH = 20


def _webhook_url(declarative: dict) -> Optional[str]:
    url = (declarative.get("notify_webhook") or "").strip() or (os.environ.get("HOLON_ACTION_NOTIFY_WEBHOOK") or "").strip()
    return url or None


async def enqueue_effects(
    conn: asyncpg.Connection,
    *,
    tenant_id: str,
    definition: dict,
    action_name: str,
    object_type: Optional[str],
    instance_id: Optional[str],
    instance_urn: str,
    invocation_id: int,
) -> None:
    declarative = definition["_declarative"]
    effects: list[tuple[str, dict]] = []
    function_name = definition.get("function_side_effect")
    if function_name and object_type is not None and instance_id is not None:
        effects.append(("function", {
            "action_name": action_name,
            "function_name": function_name,
            "object_type": object_type,
            "instance_id": str(instance_id),
        }))
    url = _webhook_url(declarative)
    if url:
        effects.append(("webhook", {
            "url": url,
            "body": {
                "event": "knowledge.action.invoked",
                "action_name": action_name,
                "instance_urn": instance_urn,
                "tenant_id": tenant_id,
                "status": "applied",
                "invocation_id": invocation_id,
            },
        }))
    for kind, payload in effects:
        await conn.execute(
            "INSERT INTO action_effect (tenant_id, invocation_id, kind, payload) VALUES ($1, $2, $3, $4::jsonb)",
            tenant_id, invocation_id, kind, json.dumps(payload),
        )


async def _run_function(pool: asyncpg.Pool, tenant_id: str, payload: dict) -> None:
    from .. import function_registry, ontology
    from .declarative_edits import _load_serving_instance

    registration = await function_registry.find_active_function_by_name(pool, tenant_id, payload["function_name"])
    if registration is None:
        raise LookupError(f"function {payload['function_name']!r} is not a registered, active Function plugin")
    object_type = await ontology.get_object_type_by_name(pool, tenant_id, payload["object_type"])
    row = await _load_serving_instance(pool, payload["object_type"], tenant_id, payload["instance_id"])
    if object_type is None or row is None:
        return
    translated = {prop: row.get(col) for prop, col in object_type["property_mapping"].items()}
    result = await function_registry.call(registration, translated, tenant_id=tenant_id)
    logger.info(
        "action %s's function_side_effect %r produced %r for %s/%s",
        payload["action_name"], payload["function_name"], result, payload["object_type"], payload["instance_id"],
    )


async def _run_webhook(payload: dict) -> None:
    from .notify import post_notification

    await post_notification(payload["url"], payload["body"])


async def _claim(pool: asyncpg.Pool) -> Optional[asyncpg.Record]:
    """Leases one due effect. Each is claimed just before it runs, so a lease
    never expires while the effect waits behind others."""
    return await pool.fetchrow(
        """
        UPDATE action_effect SET attempts = attempts + 1,
               next_attempt_at = now() + make_interval(secs => $1)
        WHERE id = (
            SELECT id FROM action_effect
            WHERE done_at IS NULL AND attempts < $2 AND next_attempt_at <= now()
            ORDER BY next_attempt_at
            LIMIT 1
            FOR UPDATE SKIP LOCKED
        )
        RETURNING id, tenant_id, kind, payload, attempts
        """,
        _LEASE_SECONDS, MAX_ATTEMPTS,
    )


async def run_due(pool: asyncpg.Pool) -> int:
    """Runs the effects that are due, up to a batch; returns how many were attempted.
    An outcome is recorded only by the lease that ran it (`attempts` unchanged)."""
    attempted = 0
    while attempted < _BATCH:
        effect = await _claim(pool)
        if effect is None:
            break
        attempted += 1
        payload = effect["payload"]
        if isinstance(payload, str):
            payload = json.loads(payload)
        try:
            if effect["kind"] == "function":
                await _run_function(pool, effect["tenant_id"], payload)
            else:
                await _run_webhook(payload)
        except Exception as exc:
            from holon_common.connector_safety import ConnectorSafetyError

            if isinstance(exc, ConnectorSafetyError) and "could not be resolved" not in str(exc):
                await pool.execute(
                    "UPDATE action_effect SET done_at = now(), last_error = $2 "
                    "WHERE id = $1 AND attempts = $3 AND done_at IS NULL",
                    effect["id"], f"{type(exc).__name__}: {exc}"[:2000], effect["attempts"],
                )
                ACTION_EVENTS.labels("effect_failed", payload.get("action_name") or effect["kind"]).inc()
                logger.warning(
                    "action effect %s (%s) refused, attempt %s: %s",
                    effect["id"], effect["kind"], effect["attempts"], exc,
                )
                continue
            backoff = min(2 ** effect["attempts"], 3600)
            await pool.execute(
                "UPDATE action_effect SET last_error = $2, next_attempt_at = now() + make_interval(secs => $3) "
                "WHERE id = $1 AND attempts = $4 AND done_at IS NULL",
                effect["id"], f"{type(exc).__name__}: {exc}"[:2000], backoff, effect["attempts"],
            )
            outcome = "effect_failed" if effect["attempts"] >= MAX_ATTEMPTS else "effect_retry"
            ACTION_EVENTS.labels(outcome, payload.get("action_name") or effect["kind"]).inc()
            logger.warning("action effect %s (%s) failed, attempt %s: %s", effect["id"], effect["kind"], effect["attempts"], exc)
            continue
        await pool.execute(
            "UPDATE action_effect SET done_at = now(), last_error = NULL WHERE id = $1 AND attempts = $2",
            effect["id"], effect["attempts"],
        )
    return attempted


async def run_forever(pool: asyncpg.Pool, poll_interval: float = 2.0) -> None:
    while True:
        try:
            while await run_due(pool):
                pass
        except Exception:
            logger.exception("action effect worker error, retrying in %ss", poll_interval)
        await asyncio.sleep(poll_interval)
