"""Serialises ontology definition writes per tenant.

Cross-registry invariants (an ObjectType satisfies its interfaces, an
interface binding points at a relation with the right cardinality, an
action required by an interface still exists...) are checked against
other registries' current rows. Without a shared lock, two writers can
each validate against the other's old state and both commit. Every
governed write that checks or can break such an invariant takes this
lock for its whole validate-then-write window.

Session-level advisory lock on a dedicated connection: the validators
use other pool connections (and sometimes HTTP), so a transaction-scoped
lock would not cover them. Waiters poll with `pg_try_advisory_lock` and
give their connection back between attempts — a waiter blocked inside
`pg_advisory_lock` would hold a pool slot, and enough of them would
starve the holder of the connections its validators need. asyncpg's pool
runs `pg_advisory_unlock_all()` when a connection is released, so a
failed unlock cannot leak the lock.

Re-entrant within one task: a governed write that calls another one
reuses the lock instead of waiting on itself. On leaving the outermost
lock after a successful write, the tenant's whole ontology is recorded
as a new version (`versions.py`) while the lock is still held.
"""

from __future__ import annotations

import asyncio
import functools
import inspect
import logging
import time
from contextlib import asynccontextmanager
from contextvars import ContextVar
from typing import AsyncIterator

import asyncpg

from .urns import tenant_of

logger = logging.getLogger(__name__)
_held: ContextVar[frozenset] = ContextVar("ontology_locks_held", default=frozenset())

LOCK_WAIT_SECONDS = 30.0
_FIRST_BACKOFF = 0.05
_MAX_BACKOFF = 0.5


class OntologyBusyError(ValueError):
    """Another ontology change for this tenant held the lock too long."""


def _lock_key(tenant_id: str) -> str:
    return f"holon:ontology:{tenant_id}"


async def _acquire(pool: asyncpg.Pool, key: str, wait_seconds: float) -> asyncpg.Connection:
    deadline = time.monotonic() + wait_seconds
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
            raise OntologyBusyError(
                "another ontology change for this tenant is still in progress — retry shortly"
            )
        await asyncio.sleep(backoff)
        backoff = min(backoff * 2, _MAX_BACKOFF)


async def _record_version(conn: asyncpg.Connection, tenant_id: str) -> None:
    from .versions import record_ontology_version

    try:
        await record_ontology_version(conn, tenant_id)
    except Exception:
        # The write itself is committed; the next governed write records
        # the combined state.
        logger.exception("could not record ontology version for tenant %s", tenant_id)


@asynccontextmanager
async def ontology_write_lock(
    pool: asyncpg.Pool, tenant_id: str, *, wait_seconds: float = LOCK_WAIT_SECONDS
) -> AsyncIterator[None]:
    held = _held.get()
    if tenant_id in held:
        yield
        return
    key = _lock_key(tenant_id)
    conn = await _acquire(pool, key, wait_seconds)
    token = _held.set(held | {tenant_id})
    try:
        yield
        await _record_version(conn, tenant_id)
    finally:
        _held.reset(token)
        try:
            await conn.execute("SELECT pg_advisory_unlock(hashtextextended($1, 0))", key)
        finally:
            await pool.release(conn)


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
