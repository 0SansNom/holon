"""Per-tenant database roles for execution adapter plugins (migration 0021)."""

from __future__ import annotations

import hashlib
import hmac
import time
from urllib.parse import quote, urlsplit, urlunsplit

import asyncpg

_ROLE_PREFIX = "holon_plugin_"
# The password is reset at most this long after another replica (one still
# on the previous signing secret, during a rotation) set a different one.
DSN_TTL_SECONDS = 300.0
_ready: dict[str, tuple[str, float]] = {}


def role_name(tenant_id: str) -> str:
    return _ROLE_PREFIX + hashlib.sha256(tenant_id.encode()).hexdigest()[:24]


def _password(tenant_id: str) -> str:
    from . import core

    return hmac.new(core.JWT_SECRET.encode(), f"plugin-db:{tenant_id}".encode(), hashlib.sha256).hexdigest()


def _dsn(base_url: str, role: str, password: str) -> str:
    parts = urlsplit(base_url)
    host = parts.hostname or "localhost"
    netloc = f"{quote(role)}:{quote(password)}@{host}" + (f":{parts.port}" if parts.port else "")
    return urlunsplit((parts.scheme, netloc, parts.path, parts.query, parts.fragment))


async def tenant_dsn(pool: asyncpg.Pool, base_url: str, tenant_id: str) -> str:
    """The connection string of `tenant_id`'s plugin role, creating the role
    (or resetting its password) on first use in this process, again once
    `DSN_TTL_SECONDS` have passed, and after `forget`."""
    cached = _ready.get(tenant_id)
    if cached is not None and time.monotonic() - cached[1] < DSN_TTL_SECONDS:
        return cached[0]
    role, password = role_name(tenant_id), _password(tenant_id)
    async with pool.acquire() as conn, conn.transaction():
        await conn.execute("SELECT pg_advisory_xact_lock(hashtextextended($1, 0))", f"plugin-role:{role}")
        exists = await conn.fetchval("SELECT 1 FROM pg_roles WHERE rolname = $1", role)
        verb = "ALTER" if exists else "CREATE"
        statement = await conn.fetchval(
            f"SELECT format('{verb} ROLE %I LOGIN NOINHERIT PASSWORD %L', $1::text, $2::text)", role, password
        )
        await conn.execute(statement)
        for grant in (
            "GRANT USAGE ON SCHEMA public TO %I",
            "GRANT SELECT ON object_instance TO %I",
        ):
            await conn.execute(await conn.fetchval("SELECT format($1::text, $2::text)", grant, role))
        await conn.execute(
            "INSERT INTO plugin_db_role (role_name, tenant_id) VALUES ($1, $2) ON CONFLICT DO NOTHING",
            role, tenant_id,
        )
    dsn = _dsn(base_url, role, password)
    _ready[tenant_id] = (dsn, time.monotonic())
    return dsn


def forget(tenant_id: str) -> None:
    """The next `tenant_dsn` resets the role's password: a failed adapter
    run may have been refused with a password another replica replaced."""
    _ready.pop(tenant_id, None)
