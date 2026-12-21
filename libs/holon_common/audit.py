"""Structured audit channel — stdout for SIEM + optional durable sinks.

Operators ship ``holon.audit`` JSON lines to a SIEM. Services that own a
Postgres pool may also ``install_durable_audit(pool)`` so the same records
are queryable in-platform immediately (no file-polling lag).

Schema version 1 answers who / what / when / where / outcome, with an
enforced ``category`` for filtering. ``traceId`` defaults to the current
correlation id, which is shared by every service that handles one action.
"""

from __future__ import annotations

import asyncio
import json
import logging
import time
from datetime import datetime, timezone
from typing import Any, Awaitable, Callable, Optional

from .correlation import current_correlation_id

_audit_logger = logging.getLogger("holon.audit")
if not _audit_logger.handlers:
    handler = logging.StreamHandler()
    handler.setFormatter(logging.Formatter("%(message)s"))
    _audit_logger.addHandler(handler)
    _audit_logger.setLevel(logging.INFO)
    _audit_logger.propagate = False

SCHEMA_VERSION = 1

# Categories are closed for predictable SIEM / query filters.
CATEGORIES = frozenset({"authz", "action", "identity", "ontology", "access"})

DurableAuditHook = Callable[[dict[str, Any]], Awaitable[None]]
_durable_hooks: list[DurableAuditHook] = []


def register_durable_audit(hook: DurableAuditHook) -> None:
    """Register an async sink (typically Postgres). Called from service lifespan."""
    if hook not in _durable_hooks:
        _durable_hooks.append(hook)


def clear_durable_audit_hooks() -> None:
    """Test helper — drop all durable sinks."""
    _durable_hooks.clear()


# One bounded queue and one writer per event loop: durable writes never
# outnumber one pool connection, and a slow database drops records (still
# on stdout) instead of growing memory.
_QUEUE_MAX = 10_000
_queue: Optional["asyncio.Queue[dict[str, Any]]"] = None
_queue_loop: Optional[asyncio.AbstractEventLoop] = None
_writer: Optional["asyncio.Task[None]"] = None
_dropped = 0


def _ensure_writer(loop: asyncio.AbstractEventLoop) -> "asyncio.Queue[dict[str, Any]]":
    global _queue, _queue_loop, _writer
    if _queue is None or _queue_loop is not loop or _writer is None or _writer.done():
        if _queue is None or _queue_loop is not loop:
            _queue = asyncio.Queue(maxsize=_QUEUE_MAX)
            _queue_loop = loop
        _writer = loop.create_task(_write_durable(_queue))
    return _queue


async def _write_durable(queue: "asyncio.Queue[dict[str, Any]]") -> None:
    while True:
        record = await queue.get()
        try:
            for hook in list(_durable_hooks):
                await _safe_durable(hook, record)
        finally:
            queue.task_done()


async def flush_durable_audit(timeout: float = 10.0) -> None:
    """Writes the queued records, then stops the writer. Call before closing the pool."""
    global _writer
    queue, writer = _queue, _writer
    if queue is None or writer is None or _queue_loop is not asyncio.get_running_loop():
        return
    try:
        await asyncio.wait_for(queue.join(), timeout)
    except asyncio.TimeoutError:
        _audit_logger.warning("durable audit flush timed out with %d records pending", queue.qsize())
    writer.cancel()
    _writer = None


def build_audit_record(
    *,
    category: str,
    action: str,
    outcome: str,
    tenant_id: Optional[str] = None,
    actor_urn: Optional[str] = None,
    actor_type: Optional[str] = None,
    resource_type: Optional[str] = None,
    resource_urn: Optional[str] = None,
    permission: Optional[str] = None,
    reason: Optional[str] = None,
    trace_id: Optional[str] = None,
    request_id: Optional[str] = None,
    extra: Optional[dict[str, Any]] = None,
) -> dict[str, Any]:
    if category not in CATEGORIES:
        raise ValueError(f"unknown audit category: {category!r}")
    now = datetime.now(timezone.utc)
    record: dict[str, Any] = {
        "audit": True,
        "schemaVersion": SCHEMA_VERSION,
        "ts": time.time(),
        "occurredAt": now.isoformat(),
        "category": category,
        "action": action,
        "outcome": outcome,
        "tenantId": tenant_id,
        "actor": actor_urn,
        "actorType": actor_type,
        "resourceType": resource_type,
        "resourceUrn": resource_urn,
        "permission": permission,
        "reason": reason,
        "traceId": trace_id or current_correlation_id(),
        "requestId": request_id,
    }
    if extra:
        record["extra"] = extra
    return record


def emit_audit(
    *,
    action: str,
    outcome: str,
    tenant_id: Optional[str] = None,
    actor_urn: Optional[str] = None,
    resource_type: Optional[str] = None,
    resource_urn: Optional[str] = None,
    reason: Optional[str] = None,
    trace_id: Optional[str] = None,
    category: str = "access",
    permission: Optional[str] = None,
    actor_type: Optional[str] = None,
    request_id: Optional[str] = None,
    extra: Optional[dict[str, Any]] = None,
) -> dict[str, Any]:
    """Emit one audit record to stdout and any registered durable sinks."""
    record = build_audit_record(
        category=category,
        action=action,
        outcome=outcome,
        tenant_id=tenant_id,
        actor_urn=actor_urn,
        actor_type=actor_type,
        resource_type=resource_type,
        resource_urn=resource_urn,
        permission=permission,
        reason=reason,
        trace_id=trace_id,
        request_id=request_id,
        extra=extra,
    )
    _audit_logger.info(json.dumps(record, default=str))
    if _durable_hooks:
        try:
            loop = asyncio.get_running_loop()
        except RuntimeError:
            loop = None
        if loop is not None:
            try:
                _ensure_writer(loop).put_nowait(record)
            except asyncio.QueueFull:
                global _dropped
                _dropped += 1
                if _dropped == 1 or _dropped % 1000 == 0:
                    _audit_logger.warning("durable audit queue full; %d records kept on stdout only", _dropped)
    return record


async def _safe_durable(hook: DurableAuditHook, record: dict[str, Any]) -> None:
    try:
        await hook(record)
    except Exception:
        _audit_logger.exception("durable audit sink failed for action=%s", record.get("action"))
