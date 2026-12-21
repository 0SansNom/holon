"""Async SQL drivers for the no-code SQL source connector.

Wire protocols: postgres → asyncpg, mysql → aiomysql, mssql → aioodbc
(FreeTDS), snowflake → snowflake-connector-python, redshift →
redshift_connector. The last two are synchronous and run in a worker thread.

Compatible products (AlloyDB, CockroachDB, …) are named dialects that map
onto the wire drivers — same guard, quoting, and bind style.
"""

from __future__ import annotations

import asyncio
import json
import re
import ssl
from typing import Any, AsyncIterator, Optional

import asyncpg

# Stored dialect name → wire driver / quoting / bind style.
DIALECT_WIRE: dict[str, str] = {
    "postgres": "postgres",
    "alloydb": "postgres",
    "cockroachdb": "postgres",
    "enterprisedb": "postgres",
    "greenplum": "postgres",
    "mysql": "mysql",
    "mariadb": "mysql",
    "singlestore": "mysql",
    "mssql": "mssql",
    "azure_synapse": "mssql",
    "azure_synapse_serverless": "mssql",
    "snowflake": "snowflake",
    "redshift": "redshift",
}
VALID_DIALECTS = frozenset(DIALECT_WIRE)
WIRE_DIALECTS = frozenset(DIALECT_WIRE.values())

DEFAULT_PORTS: dict[str, int] = {
    "postgres": 5432,
    "alloydb": 5432,
    "cockroachdb": 26257,
    "enterprisedb": 5444,
    "greenplum": 5432,
    "mysql": 3306,
    "mariadb": 3306,
    "singlestore": 3306,
    "mssql": 1433,
    "azure_synapse": 1433,
    "azure_synapse_serverless": 1433,
    "snowflake": 443,
    "redshift": 5439,
}

# Products that refuse cleartext. Omitted `use_tls` on register uses this set.
# Snowflake is already HTTPS and is not listed — the flag is ignored for it.
TLS_BY_DEFAULT = frozenset({
    "alloydb",
    "cockroachdb",
    "azure_synapse",
    "azure_synapse_serverless",
    "redshift",
})

_SNOWFLAKE_HOST_SUFFIX = ".snowflakecomputing.com"
_SNOWFLAKE_ACCOUNT_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._-]*$")


def normalize_dialect(dialect: Optional[str]) -> str:
    """Canonical stored dialect name (product alias or wire name)."""
    d = (dialect or "postgres").strip().lower().replace("-", "_").replace(" ", "_")
    if d not in VALID_DIALECTS:
        raise ValueError(
            f"unsupported dialect {dialect!r} — must be one of {sorted(VALID_DIALECTS)}"
        )
    return d


def wire_dialect(dialect: str) -> str:
    """Wire protocol used for drivers, quoting, and cursor binds."""
    return DIALECT_WIRE[normalize_dialect(dialect)]


def default_port_for(dialect: str) -> int:
    return DEFAULT_PORTS[normalize_dialect(dialect)]


def default_tls_for(dialect: str) -> bool:
    """Whether a new connection should encrypt when the client omits `use_tls`."""
    return normalize_dialect(dialect) in TLS_BY_DEFAULT


def resolve_use_tls(dialect: str, use_tls: Optional[bool]) -> bool:
    """Stored TLS flag. Explicit false stays false (local proxy). Snowflake is always false."""
    stored = normalize_dialect(dialect)
    if wire_dialect(stored) == "snowflake":
        return False
    if use_tls is None:
        return stored in TLS_BY_DEFAULT
    return bool(use_tls)


def normalize_snowflake_host(host: str) -> str:
    """Expand an account locator to the public Snowflake HTTPS hostname.

    Accepts either the account id (`xy12345.eu-central-1`) or the full
    `*.snowflakecomputing.com` FQDN. Returns the FQDN used for SSRF checks.
    """
    raw = (host or "").strip()
    if "://" in raw:
        raw = raw.split("://", 1)[1]
    raw = raw.split("/", 1)[0].rstrip(".").lower()
    if not raw:
        raise ValueError("Snowflake host / account locator is required")
    if raw.endswith(_SNOWFLAKE_HOST_SUFFIX):
        account = raw[: -len(_SNOWFLAKE_HOST_SUFFIX)]
    else:
        account = raw
        raw = f"{account}{_SNOWFLAKE_HOST_SUFFIX}"
    if not _SNOWFLAKE_ACCOUNT_RE.match(account):
        raise ValueError(
            f"invalid Snowflake account locator {account!r} — use the account id "
            "(e.g. 'xy12345' or 'xy12345.eu-central-1')"
        )
    return raw


def snowflake_account_from_host(host: str) -> str:
    """Account id passed to snowflake.connector.connect(account=...)."""
    normalized = normalize_snowflake_host(host)
    return normalized[: -len(_SNOWFLAKE_HOST_SUFFIX)]


def cursor_placeholder(dialect: str, index: int = 1) -> str:
    """Bound-parameter marker for a single incremental-cursor compare."""
    d = wire_dialect(dialect)
    if d in {"mysql", "snowflake", "redshift"}:
        return "%s"
    if d == "mssql":
        return "?"
    return f"${index}"


async def fetch_dicts(
    *,
    dialect: str,
    host: str,
    port: int,
    database: str,
    username: str,
    password: Optional[str],
    sql: str,
    args: list[Any],
    warehouse: Optional[str] = None,
    use_tls: bool = False,
) -> list[dict]:
    """Connect, run one read query, return rows as plain dicts."""
    d = wire_dialect(dialect)
    if d == "postgres":
        return await _fetch_postgres(
            host, port, database, username, password, sql, args, use_tls=use_tls
        )
    if d == "mysql":
        return await _fetch_mysql(
            host, port, database, username, password, sql, args, use_tls=use_tls
        )
    if d == "mssql":
        return await _fetch_mssql(
            host, port, database, username, password, sql, args, use_tls=use_tls
        )
    if d == "redshift":
        return await asyncio.to_thread(
            _fetch_redshift_sync,
            host=host,
            port=port,
            database=database,
            username=username,
            password=password,
            sql=sql,
            args=args,
            use_tls=use_tls,
        )
    return await asyncio.to_thread(
        _fetch_snowflake_sync,
        host=host,
        database=database,
        username=username,
        password=password,
        warehouse=warehouse,
        sql=sql,
        args=args,
    )


async def stream_dicts(
    *,
    dialect: str,
    host: str,
    port: int,
    database: str,
    username: str,
    password: Optional[str],
    sql: str,
    args: list[Any],
    batch_size: int,
    warehouse: Optional[str] = None,
    use_tls: bool = False,
) -> AsyncIterator[list[dict]]:
    """Run one read query and yield its rows in batches of at most `batch_size`.

    Each driver reads through a server-side cursor, so the result set is never
    held in memory whole. CockroachDB has no portal fetch unless a preview
    feature is on, so it uses DECLARE / FETCH instead.
    """
    d = wire_dialect(dialect)
    if normalize_dialect(dialect) == "cockroachdb":
        stream = _stream_cockroach(host, port, database, username, password, sql, args, batch_size, use_tls)
    elif d == "postgres":
        stream = _stream_postgres(host, port, database, username, password, sql, args, batch_size, use_tls)
    elif d == "mysql":
        stream = _stream_mysql(host, port, database, username, password, sql, args, batch_size, use_tls)
    elif d == "mssql":
        stream = _stream_mssql(host, port, database, username, password, sql, args, batch_size, use_tls)
    elif d == "redshift":
        stream = _stream_redshift(
            host=host, port=port, database=database, username=username, password=password,
            sql=sql, args=args, batch_size=batch_size, use_tls=use_tls,
        )
    else:
        stream = _stream_snowflake(
            host=host, database=database, username=username, password=password,
            warehouse=warehouse, sql=sql, args=args, batch_size=batch_size,
        )
    async for batch in stream:
        yield batch


async def _connect_postgres(host, port, database, username, password, use_tls):
    return await asyncpg.connect(
        host=host,
        port=port,
        database=database,
        user=username,
        password=password,
        timeout=15.0,
        # True uses the default trust store. No private CA in this connector.
        ssl=True if use_tls else None,
    )


async def _fetch_postgres(
    host: str,
    port: int,
    database: str,
    username: str,
    password: Optional[str],
    sql: str,
    args: list[Any],
    use_tls: bool = False,
) -> list[dict]:
    conn = await _connect_postgres(host, port, database, username, password, use_tls)
    try:
        records = await conn.fetch(sql, *args)
        return [dict(record) for record in records]
    finally:
        await conn.close()


async def _stream_cockroach(host, port, database, username, password, sql, args, batch_size, use_tls):
    conn = await _connect_postgres(host, port, database, username, password, use_tls)
    size = int(batch_size)
    try:
        async with conn.transaction(readonly=True):
            await conn.execute(f"DECLARE holon_sync_cursor NO SCROLL CURSOR FOR {sql}", *args)
            while records := await conn.fetch(f"FETCH {size} FROM holon_sync_cursor"):
                yield [dict(record) for record in records]
    finally:
        await conn.close()


async def _stream_postgres(host, port, database, username, password, sql, args, batch_size, use_tls):
    conn = await _connect_postgres(host, port, database, username, password, use_tls)
    try:
        # Portals only live inside a transaction; read-only also bars side effects.
        async with conn.transaction(readonly=True):
            cursor = await conn.cursor(sql, *args)
            while records := await cursor.fetch(batch_size):
                yield [dict(record) for record in records]
    finally:
        await conn.close()


async def _connect_mysql(host, port, database, username, password, use_tls):
    import aiomysql

    return await aiomysql.connect(
        host=host,
        port=port,
        db=database,
        user=username,
        password=password or "",
        connect_timeout=15,
        autocommit=True,
        ssl=ssl.create_default_context() if use_tls else None,
    )


async def _fetch_mysql(
    host: str,
    port: int,
    database: str,
    username: str,
    password: Optional[str],
    sql: str,
    args: list[Any],
    use_tls: bool = False,
) -> list[dict]:
    import aiomysql

    conn = await _connect_mysql(host, port, database, username, password, use_tls)
    try:
        async with conn.cursor(aiomysql.DictCursor) as cur:
            await cur.execute("SET SESSION TRANSACTION READ ONLY")
            # None skips pyformat interpolation, so a literal % in a custom query survives.
            await cur.execute(sql, args or None)
            rows = await cur.fetchall()
            return [dict(row) for row in rows]
    finally:
        conn.close()


async def _stream_mysql(host, port, database, username, password, sql, args, batch_size, use_tls):
    import aiomysql

    conn = await _connect_mysql(host, port, database, username, password, use_tls)
    try:
        # Unbuffered cursor: rows arrive as they are read instead of all at execute().
        async with conn.cursor(aiomysql.SSDictCursor) as cur:
            await cur.execute("SET SESSION TRANSACTION READ ONLY")
            await cur.execute(sql, args or None)
            while rows := await cur.fetchmany(batch_size):
                yield [dict(row) for row in rows]
    finally:
        conn.close()


def _odbc_brace(value: object) -> str:
    """Wrap one connection-string value so `;` and `}` stay inside it."""
    text = "" if value is None else str(value)
    return "{" + text.replace("}", "}}") + "}"


async def _connect_mssql(host, port, database, username, password, use_tls):
    import aioodbc

    # FreeTDS is registered in the Connectivity image (see Dockerfile).
    # Braces keep `;` and `}` inside a password or host from becoming another setting.
    encryption = "Encryption=require;" if use_tls else ""
    dsn = (
        "DRIVER={FreeTDS};"
        f"SERVER={_odbc_brace(host)};"
        f"PORT={port};"
        f"DATABASE={_odbc_brace(database)};"
        f"UID={_odbc_brace(username)};"
        f"PWD={_odbc_brace(password or '')};"
        "TDS_Version=7.4;"
        f"{encryption}"
    )
    return await aioodbc.connect(dsn=dsn, timeout=15)


async def _fetch_mssql(
    host: str,
    port: int,
    database: str,
    username: str,
    password: Optional[str],
    sql: str,
    args: list[Any],
    use_tls: bool = False,
) -> list[dict]:
    conn = await _connect_mssql(host, port, database, username, password, use_tls)
    try:
        async with conn.cursor() as cur:
            await cur.execute(sql, args)
            if cur.description is None:
                return []
            columns = [col[0] for col in cur.description]
            rows = await cur.fetchall()
            return [dict(zip(columns, row)) for row in rows]
    finally:
        await conn.close()


async def _stream_mssql(host, port, database, username, password, sql, args, batch_size, use_tls):
    conn = await _connect_mssql(host, port, database, username, password, use_tls)
    try:
        async with conn.cursor() as cur:
            await cur.execute(sql, args)
            if cur.description is None:
                return
            columns = [col[0] for col in cur.description]
            while rows := await cur.fetchmany(batch_size):
                yield [dict(zip(columns, row)) for row in rows]
    finally:
        await conn.close()


def redshift_iam_secret(secret: Optional[str]) -> Optional[dict[str, str]]:
    """IAM credentials when the stored secret is a JSON object, else a password.

    Both ``access_key_id`` and ``secret_access_key`` are required. Optional
    ``session_token``, ``region``, and ``cluster_identifier`` are forwarded
    when present. Any other secret, including invalid JSON, stays a password.
    """
    raw = (secret or "").strip()
    if not raw.startswith("{"):
        return None
    try:
        parsed = json.loads(raw)
    except json.JSONDecodeError:
        return None
    if not isinstance(parsed, dict):
        return None
    access = parsed.get("access_key_id")
    key = parsed.get("secret_access_key")
    if not isinstance(access, str) or not access.strip():
        return None
    if not isinstance(key, str) or not key.strip():
        return None
    creds = {"access_key_id": access.strip(), "secret_access_key": key.strip()}
    for name in ("session_token", "region", "cluster_identifier"):
        value = parsed.get(name)
        if isinstance(value, str) and value.strip():
            creds[name] = value.strip()
    return creds


def _connect_redshift(*, host, port, database, username, password, use_tls):
    import redshift_connector

    iam = redshift_iam_secret(password)
    if iam is not None:
        kwargs: dict[str, Any] = {
            "iam": True,
            "host": host,
            "port": port,
            "database": database,
            "db_user": username,
            "user": "",
            "password": "",
            "ssl": bool(use_tls),
            "access_key_id": iam["access_key_id"],
            "secret_access_key": iam["secret_access_key"],
        }
        for name in ("session_token", "region", "cluster_identifier"):
            if name in iam:
                kwargs[name] = iam[name]
        return redshift_connector.connect(**kwargs)
    return redshift_connector.connect(
        host=host,
        port=port,
        database=database,
        user=username,
        password=password or "",
        ssl=bool(use_tls),
    )


def _redshift_rows(cursor) -> list[dict]:
    if cursor.description is None:
        return []
    columns = [col[0] for col in cursor.description]
    return [dict(zip(columns, row)) for row in cursor.fetchall()]


def _fetch_redshift_sync(*, host, port, database, username, password, sql, args, use_tls) -> list[dict]:
    conn = _connect_redshift(
        host=host, port=port, database=database, username=username, password=password, use_tls=use_tls,
    )
    try:
        cur = conn.cursor()
        try:
            # None skips pyformat interpolation, so a literal % in a custom query survives.
            cur.execute(sql, args or None)
            return _redshift_rows(cur)
        finally:
            cur.close()
    finally:
        conn.close()


async def _stream_redshift(*, host, port, database, username, password, sql, args, batch_size, use_tls):
    conn = await asyncio.to_thread(
        _connect_redshift,
        host=host, port=port, database=database, username=username, password=password, use_tls=use_tls,
    )
    try:
        cur = conn.cursor()
        try:
            await asyncio.to_thread(cur.execute, sql, args or None)
            if cur.description is None:
                return
            columns = [col[0] for col in cur.description]
            while rows := await asyncio.to_thread(cur.fetchmany, batch_size):
                yield [dict(zip(columns, row)) for row in rows]
        finally:
            await asyncio.to_thread(cur.close)
    finally:
        await asyncio.to_thread(conn.close)


def _connect_snowflake(*, host, database, username, password, warehouse):
    import snowflake.connector

    connect_kwargs: dict[str, Any] = {
        "user": username,
        "password": password or "",
        "account": snowflake_account_from_host(host),
        "database": database,
        "login_timeout": 15,
        "network_timeout": 30,
    }
    if warehouse and str(warehouse).strip():
        connect_kwargs["warehouse"] = str(warehouse).strip()
    return snowflake.connector.connect(**connect_kwargs)


def _fetch_snowflake_sync(
    *,
    host: str,
    database: str,
    username: str,
    password: Optional[str],
    warehouse: Optional[str],
    sql: str,
    args: list[Any],
) -> list[dict]:
    import snowflake.connector

    conn = _connect_snowflake(
        host=host, database=database, username=username, password=password, warehouse=warehouse
    )
    try:
        cur = conn.cursor(snowflake.connector.DictCursor)
        try:
            # None skips pyformat interpolation, so a literal % in a custom query survives.
            cur.execute(sql, args or None)
            rows = cur.fetchall()
            return [dict(row) for row in rows]
        finally:
            cur.close()
    finally:
        conn.close()


async def _stream_snowflake(*, host, database, username, password, warehouse, sql, args, batch_size):
    import snowflake.connector

    # The connector is synchronous: every blocking call runs in a worker thread.
    conn = await asyncio.to_thread(
        _connect_snowflake,
        host=host, database=database, username=username, password=password, warehouse=warehouse,
    )
    try:
        cur = conn.cursor(snowflake.connector.DictCursor)
        try:
            await asyncio.to_thread(cur.execute, sql, args or None)
            while rows := await asyncio.to_thread(cur.fetchmany, batch_size):
                yield [dict(row) for row in rows]
        finally:
            await asyncio.to_thread(cur.close)
    finally:
        await asyncio.to_thread(conn.close)
