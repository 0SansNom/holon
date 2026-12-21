"""Approval lifecycle CRUD — reject, expire, get, list."""

from __future__ import annotations

import asyncio
import logging
from datetime import datetime, timedelta, timezone
from typing import Optional

import asyncpg

from holon_common import Principal, build_urn, outbox

from .hardcoded import _event

logger = logging.getLogger("knowledge.actions")

APPROVAL_TTL = timedelta(hours=24)


def bounded_approval_ttl(ttl_seconds: Optional[int]) -> timedelta:
    """The review window is at most `APPROVAL_TTL`. The requester cannot extend it."""
    if ttl_seconds is None:
        return APPROVAL_TTL
    if ttl_seconds <= 0:
        raise ValueError("ttl_seconds must be positive")
    requested = timedelta(seconds=ttl_seconds)
    return requested if requested < APPROVAL_TTL else APPROVAL_TTL


def assert_not_self_approval(requested_by_urn: str, decider_urn: str) -> None:
    """The principal who asked for a high-risk Action cannot be the one who approves it."""
    if requested_by_urn == decider_urn:
        raise ValueError("the requester cannot approve their own action")


async def reject_action(pool: asyncpg.Pool, *, approval_id: int, workspace_id: str, decider: Principal, note: Optional[str] = None) -> dict:
    async with pool.acquire() as conn:
        async with conn.transaction():
            row = await conn.fetchrow("SELECT * FROM action_approval WHERE id = $1 FOR UPDATE", approval_id)
            if row is None:
                raise LookupError(f"approval {approval_id} not found")
            if row["status"] != "pending":
                raise ValueError(f"approval {approval_id} is already {row['status']}")
            if row["expires_at"] < datetime.now(timezone.utc):
                raise ValueError(f"approval {approval_id} has expired")

            from holon_common.urn import parse as parse_urn

            workspace_id = parse_urn(row["instance_urn"]).workspace
            at = datetime.now(timezone.utc)
            await conn.execute(
                "UPDATE action_approval SET status = 'rejected', decided_by_urn = $1, decided_at = $2, decision_note = $3 WHERE id = $4",
                decider.urn, at, note, approval_id,
            )
            event = _event(
                event_type="knowledge.action.rejected",
                tenant_id=row["tenant_id"],
                workspace_id=workspace_id,
                instance_urn=row["instance_urn"],
                actor=decider,
                payload={"action_name": row["action_name"], "instance_urn": row["instance_urn"], "note": note},
            )
            await outbox.enqueue(conn, event)

    return {"status": "rejected", "approvalId": approval_id}


async def sweep_expired_approvals(pool: asyncpg.Pool, workspace_id: str) -> int:
    """Transitions overdue `pending` approvals to the terminal `expired`
    state and publishes `knowledge.action.approval_expired` for each — the
    real "notification": an actual downstream consumer (Slack bot, email,
    whatever) is out of scope, same as every other cross-cutting concern
    this build leaves to a future subscriber of the Platform Event Bus.
    """
    async with pool.acquire() as conn:
        async with conn.transaction():
            rows = await conn.fetch(
                """
                UPDATE action_approval SET status = 'expired'
                WHERE status = 'pending' AND expires_at < now()
                RETURNING id, tenant_id, action_name, instance_urn
                """
            )
            for row in rows:
                from holon_common.urn import InvalidURNError, parse as parse_urn

                try:
                    event_workspace = parse_urn(row["instance_urn"]).workspace
                except InvalidURNError:
                    event_workspace = workspace_id
                event = _event(
                    event_type="knowledge.action.approval_expired",
                    tenant_id=row["tenant_id"],
                    workspace_id=event_workspace,
                    instance_urn=row["instance_urn"],
                    actor=Principal(
                        urn=build_urn(row["tenant_id"], "global", "service-account", "knowledge-expiry-sweep"),
                        type="service_account",
                        tenant_id=row["tenant_id"],
                        display_name="Knowledge Expiry Sweep",
                    ),
                    payload={
                        "action_name": row["action_name"],
                        "instance_urn": row["instance_urn"],
                        "approval_id": row["id"],
                    },
                )
                await outbox.enqueue(conn, event)
    return len(rows)


async def sweep_expired_approvals_forever(pool: asyncpg.Pool, workspace_id: str, poll_interval: float = 5.0) -> None:
    """Same shape as `holon_common.outbox.relay_forever`. Runs on every
    replica: the expiring `UPDATE ... RETURNING` is atomic, so each overdue
    approval expires (and is announced) exactly once.
    """
    while True:
        try:
            expired_count = await sweep_expired_approvals(pool, workspace_id)
            if expired_count:
                logger.info("expired %d overdue approval(s)", expired_count)
        except Exception:
            logger.exception("approval expiry sweep error, retrying in %ss", poll_interval)
        await asyncio.sleep(poll_interval)


async def get_approval(pool: asyncpg.Pool, approval_id: int) -> Optional[dict]:
    row = await pool.fetchrow("SELECT * FROM action_approval WHERE id = $1", approval_id)
    return dict(row) if row else None


async def list_approvals(
    pool: asyncpg.Pool,
    tenant_id: str,
    status: Optional[str] = None,
    *,
    before_id: Optional[int] = None,
    limit: Optional[int] = None,
) -> list[dict]:
    """Newest first (by id), keyset-paged with `before_id`."""
    rows = await pool.fetch(
        """
        SELECT * FROM action_approval
        WHERE tenant_id = $1 AND ($2::text IS NULL OR status = $2) AND ($3::bigint IS NULL OR id < $3)
        ORDER BY id DESC
        LIMIT $4
        """,
        tenant_id, status or None, before_id, limit,
    )
    return [dict(row) for row in rows]
