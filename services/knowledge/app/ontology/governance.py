"""Serialises ontology definition writes per tenant.

Cross-registry invariants (an ObjectType satisfies its interfaces, an
interface binding points at a relation with the right cardinality, an
action required by an interface still exists...) are checked against
other registries' current rows. Without a shared lock, two writers can
each validate against the other's old state and both commit. Every
governed write takes this lock for its whole validate-then-write window.

Two layers:
- an in-process `asyncio.Lock` per tenant: FIFO, so waiters are served in
  arrival order, and a waiter holds no database connection;
- a session-level PostgreSQL advisory lock, for writers in other
  processes. It is probed with `pg_try_advisory_lock` (a blocked
  `pg_advisory_lock` would pin a pool slot), so only one connection per
  tenant is ever spent on it. asyncpg's pool runs
  `pg_advisory_unlock_all()` on release, so a failed unlock cannot leak.

Re-entrant within one task: a governed write that calls another one reuses
the lock. The hold is marked inactive on release, so a task spawned during
the write and outliving it cannot write unlocked. On leaving the outermost
lock after a successful write, the tenant's whole ontology is recorded as a
new version (`versions.py`) while the lock is still held.
"""

from __future__ import annotations

import asyncio
import functools
import inspect
import logging
import time
import weakref
from contextlib import asynccontextmanager
from contextvars import ContextVar
from typing import AsyncIterator, Optional

import asyncpg

from holon_common import HolonError

from .urns import tenant_of

logger = logging.getLogger(__name__)

LOCK_WAIT_SECONDS = 30.0
RETRY_AFTER_SECONDS = 2
_FIRST_BACKOFF = 0.05
_MAX_BACKOFF = 0.5
SYSTEM_ACTOR = "system"


class _Hold:
    __slots__ = ("active",)

    def __init__(self) -> None:
        self.active = True


_held: ContextVar[Optional[dict]] = ContextVar("ontology_locks_held", default=None)
_actor: ContextVar[Optional[str]] = ContextVar("ontology_actor", default=None)
# asyncio locks belong to one event loop.
_local_locks: "weakref.WeakKeyDictionary[asyncio.AbstractEventLoop, dict[str, asyncio.Lock]]" = (
    weakref.WeakKeyDictionary()
)


class OntologyBusyError(HolonError):
    """Another ontology change for this tenant held the lock too long."""

    def __init__(self) -> None:
        super().__init__(
            503,
            "OntologyBusy",
            "another ontology change for this tenant is still in progress — retry shortly",
            headers={"Retry-After": str(RETRY_AFTER_SECONDS)},
        )


def set_ontology_actor(actor_urn: Optional[str]) -> None:
    """Who the governed writes of the current request are made by."""
    _actor.set(actor_urn)


def current_actor() -> str:
    return _actor.get() or SYSTEM_ACTOR


def _lock_key(tenant_id: str) -> str:
    return f"holon:ontology:{tenant_id}"


def _local_lock(tenant_id: str) -> asyncio.Lock:
    per_loop = _local_locks.setdefault(asyncio.get_running_loop(), {})
    lock = per_loop.get(tenant_id)
    if lock is None:
        lock = per_loop[tenant_id] = asyncio.Lock()
    return lock


async def _acquire(pool: asyncpg.Pool, key: str, deadline: float) -> asyncpg.Connection:
    backoff = _FIRST_BACKOFF
    while True:
        conn = await pool.acquire()
        try:
            if await conn.fetchval("SELECT pg_try_advisory_lock(hashtextextended($1, 0))", key):
                return conn
        except BaseException:
            await pool.release(conn)
            raise
        await pool.release(conn)
        if time.monotonic() >= deadline:
            raise OntologyBusyError()
        await asyncio.sleep(backoff)
        backoff = min(backoff * 2, _MAX_BACKOFF)


async def _record_version(conn: asyncpg.Connection, tenant_id: str) -> None:
    from .versions import record_ontology_version

    last: Optional[BaseException] = None
    for attempt in range(3):
        try:
            await record_ontology_version(conn, tenant_id, actor_urn=current_actor())
            return
        except Exception as exc:
            last = exc
            await asyncio.sleep(0.05 * (attempt + 1))
    # The definition write is already committed, and its epoch trigger
    # moved with it, so other replicas drop their cache. The reconciler
    # records the version history on its next pass.
    logger.error(
        "could not record ontology version for tenant %s after retries",
        tenant_id,
        exc_info=last,
    )


@asynccontextmanager
async def ontology_write_lock(
    pool: asyncpg.Pool, tenant_id: str, *, wait_seconds: float = LOCK_WAIT_SECONDS
) -> AsyncIterator[None]:
    held = _held.get() or {}
    existing = held.get(tenant_id)
    if existing is not None and existing.active:
        yield
        return
    deadline = time.monotonic() + wait_seconds
    local = _local_lock(tenant_id)
    try:
        await asyncio.wait_for(local.acquire(), timeout=max(wait_seconds, 0.001))
    except asyncio.TimeoutError:
        raise OntologyBusyError() from None
    try:
        key = _lock_key(tenant_id)
        conn = await _acquire(pool, key, deadline)
        hold = _Hold()
        token = _held.set({**held, tenant_id: hold})
        try:
            yield
            await _record_version(conn, tenant_id)
        finally:
            hold.active = False
            _held.reset(token)
            try:
                await conn.execute("SELECT pg_advisory_unlock(hashtextextended($1, 0))", key)
            finally:
                await pool.release(conn)
    finally:
        local.release()


def governed(fn):
    """Runs an ontology definition write under its tenant's lock. The tenant
    comes from a `tenant_id` argument, else from `urn`/`object_type_urn`."""
    signature = inspect.signature(fn)

    @functools.wraps(fn)
    async def wrapper(*args, **kwargs):
        arguments = signature.bind(*args, **kwargs).arguments
        tenant_id = arguments.get("tenant_id") or tenant_of(
            arguments.get("urn") or arguments["object_type_urn"]
        )
        async with ontology_write_lock(arguments["pool"], tenant_id):
            return await fn(*args, **kwargs)

    return wrapper
