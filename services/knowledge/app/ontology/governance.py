"""Serialises ontology definition writes per tenant, and makes each one atomic.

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

The connection that holds the lock also holds one transaction. A governed
function is handed that connection (`LockedPool`) in place of the pool, so
its writes, the writes of any governed function it calls, and the new
ontology version (`versions.py`) commit together or not at all. Work that
must only happen once the change is visible to others — the catalog, the
authorization graph — is queued with `after_commit` and runs after the
commit, outside the lock. A rollback also drops the tenant's cached
definitions, which may have been read inside the transaction.

Re-entrant within one task: a governed write that calls another one reuses
the lock and the transaction. The hold is marked inactive on release, so a
task spawned during the write and outliving it cannot write unlocked.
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
from typing import AsyncIterator, Awaitable, Callable, Optional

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
    __slots__ = ("active", "db", "before_commit", "after_commit", "on_rollback")

    def __init__(self, db: "LockedPool") -> None:
        self.active = True
        self.db = db
        self.before_commit: list[Callable[[], Awaitable[None]]] = []
        self.after_commit: list[Callable[[], Awaitable[None]]] = []
        self.on_rollback: list[Callable[[], Awaitable[None]]] = []


class LockedPool:
    """The lock's connection, with the pool calls governed code makes.
    `acquire()` hands back the same connection; `transaction()` nests as a
    savepoint."""

    def __init__(self, conn: asyncpg.Connection) -> None:
        self._conn = conn

    async def execute(self, *args, **kwargs):
        return await self._conn.execute(*args, **kwargs)

    async def executemany(self, *args, **kwargs):
        return await self._conn.executemany(*args, **kwargs)

    async def fetch(self, *args, **kwargs):
        return await self._conn.fetch(*args, **kwargs)

    async def fetchrow(self, *args, **kwargs):
        return await self._conn.fetchrow(*args, **kwargs)

    async def fetchval(self, *args, **kwargs):
        return await self._conn.fetchval(*args, **kwargs)

    def transaction(self, **kwargs):
        return self._conn.transaction(**kwargs)

    @asynccontextmanager
    async def acquire(self) -> AsyncIterator[asyncpg.Connection]:
        yield self._conn


_held: ContextVar[Optional[dict]] = ContextVar("ontology_locks_held", default=None)
_replaying: ContextVar[bool] = ContextVar("ontology_replaying", default=False)
_actor: ContextVar[Optional[str]] = ContextVar("ontology_actor", default=None)
_workspace: ContextVar[Optional[str]] = ContextVar("ontology_workspace", default=None)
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


def set_ontology_workspace(workspace_id: Optional[str]) -> None:
    """The workspace the current request acts in: where a definition it
    creates is attached when the writer itself takes no workspace."""
    _workspace.set(workspace_id)


def current_workspace() -> Optional[str]:
    return _workspace.get()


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


def after_commit(callback: Callable[[], Awaitable[None]]) -> None:
    """Runs `callback` once the current governed write has committed. A
    failing callback is logged; the change it follows is already committed."""
    hold = _current_hold()
    if hold is None:
        raise RuntimeError("after_commit outside a governed write")
    if not _replaying.get():
        hold.after_commit.append(callback)


def before_commit(callback: Callable[[], Awaitable[None]]) -> None:
    """Runs `callback` inside the governed write, just before it commits: a
    failure rolls the whole write back. For external writes the definition
    must not exist without (its authorization parent, for one)."""
    hold = _current_hold()
    if hold is None:
        raise RuntimeError("before_commit outside a governed write")
    if not _replaying.get():
        hold.before_commit.append(callback)


def on_rollback(callback: Callable[[], Awaitable[None]]) -> None:
    """Undoes an external write made inside the governed write if that
    write rolls back. Runs before the lock is released, so it cannot undo
    the same write made by a later, committed one."""
    hold = _current_hold()
    if hold is None:
        raise RuntimeError("on_rollback outside a governed write")
    if not _replaying.get():
        hold.on_rollback.append(callback)


@asynccontextmanager
async def replaying() -> AsyncIterator[None]:
    """Writes made inside are a dry run (`registry.replay_create`): they queue
    no before/after-commit steps."""
    token = _replaying.set(True)
    try:
        yield
    finally:
        _replaying.reset(token)


def _current_hold() -> Optional[_Hold]:
    for hold in (_held.get() or {}).values():
        if hold.active:
            return hold
    return None


def locked_pool(tenant_id: str) -> Optional[LockedPool]:
    """The connection of the governed write in progress for `tenant_id`."""
    hold = (_held.get() or {}).get(tenant_id)
    return hold.db if hold is not None and hold.active else None


async def _run_after_commit(callbacks: list[Callable[[], Awaitable[None]]]) -> None:
    for callback in callbacks:
        try:
            await callback()
        except Exception:
            logger.exception("ontology after-commit step failed")


@asynccontextmanager
async def ontology_write_lock(
    pool, tenant_id: str, *, wait_seconds: float = LOCK_WAIT_SECONDS
) -> AsyncIterator[LockedPool]:
    held = _held.get() or {}
    existing = held.get(tenant_id)
    if existing is not None and existing.active:
        yield existing.db
        return
    if isinstance(pool, LockedPool):
        raise RuntimeError(f"a governed write for another tenant cannot lock {tenant_id}")
    deadline = time.monotonic() + wait_seconds
    local = _local_lock(tenant_id)
    try:
        await asyncio.wait_for(local.acquire(), timeout=max(wait_seconds, 0.001))
    except asyncio.TimeoutError:
        raise OntologyBusyError() from None
    callbacks: list[Callable[[], Awaitable[None]]] = []
    try:
        key = _lock_key(tenant_id)
        conn = await _acquire(pool, key, deadline)
        hold = _Hold(LockedPool(conn))
        token = _held.set({**held, tenant_id: hold})
        try:
            transaction = conn.transaction()
            await transaction.start()
            committing = False
            try:
                yield hold.db
                for step in hold.before_commit:
                    await step()
                from .versions import record_ontology_version

                await record_ontology_version(conn, tenant_id, actor_urn=current_actor())
                committing = True
                await transaction.commit()
            except BaseException:
                try:
                    if not committing:
                        await transaction.rollback()
                finally:
                    for undo in reversed(hold.on_rollback):
                        try:
                            await undo()
                        except Exception:
                            logger.exception("could not undo an external write of a rolled-back ontology write")
                from . import definition_cache

                definition_cache.drop_tenant(tenant_id)
                raise
            callbacks = hold.after_commit
        finally:
            hold.active = False
            _held.reset(token)
            try:
                await conn.execute("SELECT pg_advisory_unlock(hashtextextended($1, 0))", key)
            finally:
                await pool.release(conn)
    finally:
        local.release()
    await _run_after_commit(callbacks)


def governed(fn):
    """Runs an ontology definition write under its tenant's lock and in its
    transaction: the function's `pool` argument is the lock's connection.
    The tenant comes from a `tenant_id` argument, else from
    `urn`/`object_type_urn`."""
    signature = inspect.signature(fn)

    @functools.wraps(fn)
    async def wrapper(*args, **kwargs):
        bound = signature.bind(*args, **kwargs)
        arguments = bound.arguments
        tenant_id = arguments.get("tenant_id") or tenant_of(
            arguments.get("urn") or arguments["object_type_urn"]
        )
        async with ontology_write_lock(arguments["pool"], tenant_id) as db:
            arguments["pool"] = db
            return await fn(*bound.args, **bound.kwargs)

    return wrapper
