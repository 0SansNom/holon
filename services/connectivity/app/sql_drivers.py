"""Async SQL drivers for the no-code SQL source connector.

Wire protocols: postgres → asyncpg, mysql → aiomysql, mssql → aioodbc
(FreeTDS), snowflake → snowflake-connector-python, redshift →
redshift_connector. The last two are synchronous and run in a worker thread.

Compatible products (AlloyDB, CockroachDB, …) are named dialects that map
onto the wire drivers — same guard, quoting, and bind style.
"""

from __future__ import annotations

import asyncio
import ipaddress
import json
import re
import ssl
import threading
from typing import Any, AsyncIterator, Optional

import asyncpg

from holon_common.connector_safety import ConnectorSafetyError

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


class _NamedTLSContext(ssl.SSLContext):
    """Verifies the certificate (and sends SNI) for `tls_name`, whatever address was dialed."""

    tls_name: str

    def wrap_bio(self, incoming, outgoing, server_side=False, server_hostname=None, session=None):
        return super().wrap_bio(
            incoming, outgoing, server_side=server_side, server_hostname=self.tls_name, session=session
        )

    def wrap_socket(
        self, sock, server_side=False, do_handshake_on_connect=True,
        suppress_ragged_eofs=True, server_hostname=None, session=None,
    ):
        return super().wrap_socket(
            sock,
            server_side=server_side,
            do_handshake_on_connect=do_handshake_on_connect,
            suppress_ragged_eofs=suppress_ragged_eofs,
            server_hostname=self.tls_name,
            session=session,
        )


def tls_context(server_name: str) -> ssl.SSLContext:
    """Default-trust, hostname-checked context bound to the configured host name."""
    context = _NamedTLSContext(ssl.PROTOCOL_TLS_CLIENT)
    context.load_default_certs()
    context.tls_name = server_name
    return context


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
    server_name: Optional[str] = None,
) -> list[dict]:
    """Connect, run one read query, return rows as plain dicts.

    `host` is the address dialed; `server_name` (default `host`) is the
    configured name used for TLS verification and the Snowflake account.
    """
    d = wire_dialect(dialect)
    name = server_name or host
    tls = tls_context(name) if use_tls else None
    if d == "postgres":
        return await _fetch_postgres(host, port, database, username, password, sql, args, tls=tls)
    if d == "mysql":
        return await _fetch_mysql(host, port, database, username, password, sql, args, tls=tls)
    if d == "mssql":
        return await _fetch_mssql(
            host, port, database, username, password, sql, args, use_tls=use_tls, server_name=name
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
            server_hostname=name,
        )
    return await asyncio.to_thread(
        _fetch_snowflake_sync,
        host=name,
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
    server_name: Optional[str] = None,
) -> AsyncIterator[list[dict]]:
    """Run one read query and yield its rows in batches of at most `batch_size`.

    Each driver reads through a server-side cursor, so the result set is never
    held in memory whole. CockroachDB has no portal fetch unless a preview
    feature is on, so it uses DECLARE / FETCH instead.
    """
    d = wire_dialect(dialect)
    name = server_name or host
    tls = tls_context(name) if use_tls else None
    if normalize_dialect(dialect) == "cockroachdb":
        stream = _stream_cockroach(host, port, database, username, password, sql, args, batch_size, tls)
    elif d == "postgres":
        stream = _stream_postgres(host, port, database, username, password, sql, args, batch_size, tls)
    elif d == "mysql":
        stream = _stream_mysql(host, port, database, username, password, sql, args, batch_size, tls)
    elif d == "mssql":
        stream = _stream_mssql(
            host, port, database, username, password, sql, args, batch_size, use_tls, server_name=name
        )
    elif d == "redshift":
        stream = _stream_redshift(
            host=host,
            port=port,
            database=database,
            username=username,
            password=password,
            sql=sql,
            args=args,
            batch_size=batch_size,
            use_tls=use_tls,
            server_hostname=name,
        )
    else:
        stream = _stream_snowflake(
            host=name, database=database, username=username, password=password,
            warehouse=warehouse, sql=sql, args=args, batch_size=batch_size,
        )
    async for batch in stream:
        yield batch


async def _connect_postgres(host, port, database, username, password, tls):
    return await asyncpg.connect(
        host=host,
        port=port,
        database=database,
        user=username,
        password=password,
        timeout=15.0,
        # Default trust store, no private CA in this connector.
        ssl=tls,
    )


async def _fetch_postgres(
    host: str,
    port: int,
    database: str,
    username: str,
    password: Optional[str],
    sql: str,
    args: list[Any],
    tls: Optional[ssl.SSLContext] = None,
) -> list[dict]:
    conn = await _connect_postgres(host, port, database, username, password, tls)
    try:
        async with conn.transaction(readonly=True):
            records = await conn.fetch(sql, *args)
            return [dict(record) for record in records]
    finally:
        await conn.close()


async def _stream_cockroach(host, port, database, username, password, sql, args, batch_size, tls):
    conn = await _connect_postgres(host, port, database, username, password, tls)
    size = int(batch_size)
    try:
        async with conn.transaction(readonly=True):
            await conn.execute(f"DECLARE holon_sync_cursor NO SCROLL CURSOR FOR {sql}", *args)
            while records := await conn.fetch(f"FETCH {size} FROM holon_sync_cursor"):
                yield [dict(record) for record in records]
    finally:
        await conn.close()


async def _stream_postgres(host, port, database, username, password, sql, args, batch_size, tls):
    conn = await _connect_postgres(host, port, database, username, password, tls)
    try:
        # Portals only live inside a transaction; read-only also bars side effects.
        async with conn.transaction(readonly=True):
            cursor = await conn.cursor(sql, *args)
            while records := await cursor.fetch(batch_size):
                yield [dict(record) for record in records]
    finally:
        await conn.close()


async def _connect_mysql(host, port, database, username, password, tls):
    import aiomysql

    return await aiomysql.connect(
        host=host,
        port=port,
        db=database,
        user=username,
        password=password or "",
        connect_timeout=15,
        autocommit=True,
        ssl=tls,
    )


async def _fetch_mysql(
    host: str,
    port: int,
    database: str,
    username: str,
    password: Optional[str],
    sql: str,
    args: list[Any],
    tls: Optional[ssl.SSLContext] = None,
) -> list[dict]:
    import aiomysql

    conn = await _connect_mysql(host, port, database, username, password, tls)
    try:
        async with conn.cursor(aiomysql.DictCursor) as cur:
            await cur.execute("SET SESSION TRANSACTION READ ONLY")
            # None skips pyformat interpolation, so a literal % in a custom query survives.
            await cur.execute(sql, args or None)
            rows = await cur.fetchall()
            return [dict(row) for row in rows]
    finally:
        conn.close()


async def _stream_mysql(host, port, database, username, password, sql, args, batch_size, tls):
    import aiomysql

    conn = await _connect_mysql(host, port, database, username, password, tls)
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


async def _connect_mssql(host, port, database, username, password, use_tls, *, server_name: Optional[str] = None):
    import os

    import aioodbc
    from holon_common.security_posture import is_production

    if use_tls and is_production() and not os.path.isfile("/etc/ssl/certs/ca-certificates.crt"):
        raise ConnectorSafetyError(
            "MSSQL TLS requires /etc/ssl/certs/ca-certificates.crt in production"
        )
    # FreeTDS is registered in the Connectivity image (see Dockerfile).
    # Braces keep `;` and `}` inside a password or host from becoming another setting.
    # Always dial the SSRF-checked address `host` (PR #254) so FreeTDS never
    # performs a second DNS lookup vulnerable to rebinding. FreeTDS then checks
    # the certificate chain only (freetds.conf): it cannot verify a name while
    # connecting to an IP.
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
    server_name: Optional[str] = None,
) -> list[dict]:
    conn = await _connect_mssql(host, port, database, username, password, use_tls, server_name=server_name)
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


async def _stream_mssql(
    host, port, database, username, password, sql, args, batch_size, use_tls, *, server_name: Optional[str] = None
):
    conn = await _connect_mssql(host, port, database, username, password, use_tls, server_name=server_name)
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


_REDSHIFT_TIMEOUT_SECONDS = 30
_REDSHIFT_CURSOR_NAME = "holon_sync_cursor"
_REDSHIFT_PROVISIONED_HOST_RE = re.compile(
    r"^([a-z0-9-]+)\.[a-z0-9-]+\.([a-z0-9-]+)\.redshift(?:-dev)?\.amazonaws\.com(?:\.[a-z]+)?$"
)
_REDSHIFT_SERVERLESS_WORKGROUP_HOST_RE = re.compile(
    r"^([a-z0-9-]+)\.(\d+)\.([a-z0-9-]+)\.redshift-serverless(?:-dev)?\.amazonaws\.com(?:\.[a-z]+)?$"
)
_REDSHIFT_SERVERLESS_HOST_RE = re.compile(
    r"^(\d+)\.([a-z0-9-]+)\.redshift-serverless(?:-dev)?\.amazonaws\.com(?:\.[a-z]+)?$"
)
_REDSHIFT_PIN_LOCK = threading.Lock()
_REDSHIFT_PIN_LOCAL = threading.local()
_REDSHIFT_ADDR_INFO_ATTR = "_Connection__get_host_address_info"
_REDSHIFT_HOOKED_ATTR = "_holon_pinned_hook_installed"


def _parse_ip_literal(value: Optional[str]) -> Optional[str]:
    raw = (value or "").strip().strip("[]")
    if not raw:
        return None
    try:
        return str(ipaddress.ip_address(raw))
    except ValueError:
        return None


def _redshift_endpoint_metadata(host: str) -> dict[str, Any]:
    name = (host or "").strip().rstrip(".").lower()
    match = _REDSHIFT_SERVERLESS_WORKGROUP_HOST_RE.fullmatch(name)
    if match:
        return {
            "is_serverless": True,
            "serverless_work_group": match.group(1),
            "serverless_acct_id": match.group(2),
            "region": match.group(3),
        }
    match = _REDSHIFT_SERVERLESS_HOST_RE.fullmatch(name)
    if match:
        return {
            "is_serverless": True,
            "serverless_acct_id": match.group(1),
            "region": match.group(2),
        }
    match = _REDSHIFT_PROVISIONED_HOST_RE.fullmatch(name)
    if match:
        return {
            "cluster_identifier": match.group(1),
            "region": match.group(2),
        }
    return {}


def _close_quietly(resource: Any) -> None:
    if resource is None:
        return
    try:
        resource.close()
    except Exception:
        pass


def _ensure_redshift_pin_hook(conn_cls: type) -> bool:
    if not hasattr(conn_cls, _REDSHIFT_ADDR_INFO_ATTR):
        return False
    with _REDSHIFT_PIN_LOCK:
        if getattr(conn_cls, _REDSHIFT_HOOKED_ATTR, False):
            return True
        orig = getattr(conn_cls, _REDSHIFT_ADDR_INFO_ATTR)

        def _pinned_addr_info(target_host: str, target_port: int):
            pin = getattr(_REDSHIFT_PIN_LOCAL, "pin", None)
            if pin is not None and target_host == pin[0]:
                return (pin[1], int(target_port))
            return orig(target_host, target_port)

        setattr(conn_cls, _REDSHIFT_ADDR_INFO_ATTR, staticmethod(_pinned_addr_info))
        setattr(conn_cls, _REDSHIFT_HOOKED_ATTR, True)
        return True


def redshift_iam_secret(secret: Optional[str]) -> Optional[dict[str, Any]]:
    """IAM credentials when the stored secret is a JSON object, else a password.

    Both ``access_key_id`` and ``secret_access_key`` are required. Optional
    ``session_token``, ``region``, ``cluster_identifier``, ``is_serverless``,
    ``serverless_work_group``, and ``serverless_acct_id`` are forwarded when
    present. Any other secret, including invalid JSON, stays a password.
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
    creds: dict[str, Any] = {"access_key_id": access.strip(), "secret_access_key": key.strip()}
    for name in (
        "session_token",
        "region",
        "cluster_identifier",
        "serverless_work_group",
        "serverless_acct_id",
    ):
        value = parsed.get(name)
        if isinstance(value, str) and value.strip():
            creds[name] = value.strip()
    is_serverless = parsed.get("is_serverless")
    if isinstance(is_serverless, bool):
        creds["is_serverless"] = is_serverless
    return creds


def _connect_redshift(
    *,
    host,
    port,
    database,
    username,
    password,
    use_tls,
    server_hostname=None,
):
    import redshift_connector

    configured_host = (server_hostname or host).strip().rstrip(".")
    host_ip = _parse_ip_literal(host)
    pinned_ip = host_ip if (host_ip is not None and configured_host != host_ip) else None

    iam = redshift_iam_secret(password)
    if iam is not None:
        meta = {**_redshift_endpoint_metadata(configured_host), **iam}
        if _parse_ip_literal(configured_host) is not None:
            has_cluster = bool(meta.get("cluster_identifier"))
            has_serverless = bool(meta.get("is_serverless") and meta.get("serverless_work_group"))
            if not (has_cluster or has_serverless):
                raise ValueError(
                    "Redshift IAM authentication with an IP host requires cluster_identifier "
                    "or is_serverless with serverless_work_group in the secret JSON"
                )
        kwargs: dict[str, Any] = {
            "iam": True,
            "host": configured_host,
            "port": port,
            "database": database,
            "db_user": username,
            "user": "",
            "password": "",
            "ssl": bool(use_tls),
            "timeout": _REDSHIFT_TIMEOUT_SECONDS,
            "access_key_id": meta["access_key_id"],
            "secret_access_key": meta["secret_access_key"],
        }
        for name in (
            "session_token",
            "region",
            "cluster_identifier",
            "is_serverless",
            "serverless_work_group",
            "serverless_acct_id",
        ):
            if name in meta:
                kwargs[name] = meta[name]
    else:
        kwargs = {
            "host": configured_host,
            "port": port,
            "database": database,
            "user": username,
            "password": password or "",
            "ssl": bool(use_tls),
            "timeout": _REDSHIFT_TIMEOUT_SECONDS,
        }
    if use_tls:
        # Without an explicit sslmode, redshift_connector 2.2.0 only warns on hostname mismatch.
        kwargs["sslmode"] = "verify-full"

    if pinned_ip is not None:
        conn_cls = getattr(redshift_connector, "Connection", None)
        if not isinstance(conn_cls, type):
            conn_cls = getattr(getattr(redshift_connector, "core", None), "Connection", None)
        if isinstance(conn_cls, type):
            if isinstance(ipaddress.ip_address(pinned_ip), ipaddress.IPv6Address):
                raise ConnectorSafetyError(
                    f"Redshift driver requires an IPv4 address for {configured_host!r}, got {pinned_ip}"
                )
            if not _ensure_redshift_pin_hook(conn_cls):
                raise ConnectorSafetyError(
                    f"Redshift driver cannot pin socket address for {configured_host!r}"
                )
        _REDSHIFT_PIN_LOCAL.pin = (configured_host, pinned_ip)
    try:
        conn = redshift_connector.connect(**kwargs)
    finally:
        if pinned_ip is not None:
            _REDSHIFT_PIN_LOCAL.pin = None

    if pinned_ip is not None:
        usock = getattr(conn, "_usock", None)
        if usock is not None:
            try:
                peer = usock.getpeername()
            except Exception:
                peer = None
            if isinstance(peer, tuple) and peer and isinstance(peer[0], str):
                try:
                    peer_ip = ipaddress.ip_address(peer[0])
                except ValueError as exc:
                    _close_quietly(conn)
                    raise ConnectorSafetyError(
                        f"host {configured_host!r} connected to an unreadable peer"
                    ) from exc
                if peer_ip != ipaddress.ip_address(pinned_ip):
                    _close_quietly(conn)
                    raise ConnectorSafetyError(
                        f"host {configured_host!r} connected to {peer[0]}, not the checked address {pinned_ip}"
                    )
    return conn


async def _open_redshift_cancellable(**connect_kwargs):
    cancelled = threading.Event()
    conn_lock = threading.Lock()
    state: dict[str, Any] = {"conn": None}

    def _connect_or_close():
        if cancelled.is_set():
            return None
        conn = _connect_redshift(**connect_kwargs)
        with conn_lock:
            if cancelled.is_set():
                _close_quietly(conn)
                return None
            state["conn"] = conn
            return conn

    loop = asyncio.get_running_loop()
    fut = loop.run_in_executor(None, _connect_or_close)
    try:
        conn = await fut
    except BaseException:
        with conn_lock:
            cancelled.set()
            to_close = state["conn"]
            state["conn"] = None
        if to_close is not None:
            if loop.is_closed():
                _close_quietly(to_close)
            else:
                loop.run_in_executor(None, _close_quietly, to_close)
        raise
    if conn is None:
        raise asyncio.CancelledError
    with conn_lock:
        state["conn"] = None
    return conn


def _redshift_rows(cursor) -> list[dict]:
    if cursor.description is None:
        return []
    columns = [col[0] for col in cursor.description]
    return [dict(zip(columns, row)) for row in cursor.fetchall()]


def _fetch_redshift_sync(
    *,
    host,
    port,
    database,
    username,
    password,
    sql,
    args,
    use_tls,
    server_hostname=None,
) -> list[dict]:
    conn = _connect_redshift(
        host=host,
        port=port,
        database=database,
        username=username,
        password=password,
        use_tls=use_tls,
        server_hostname=server_hostname,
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


async def _stream_redshift(
    *,
    host,
    port,
    database,
    username,
    password,
    sql,
    args,
    batch_size,
    use_tls,
    server_hostname=None,
):
    size = int(batch_size)
    if size <= 0:
        raise ValueError("batch_size must be positive")
    conn = await _open_redshift_cancellable(
        host=host,
        port=port,
        database=database,
        username=username,
        password=password,
        use_tls=use_tls,
        server_hostname=server_hostname,
    )
    cur = conn.cursor()
    op_lock = threading.Lock()
    flag_lock = threading.Lock()
    state = {"declared": False, "busy": False, "aborted": False, "closed": False}

    def _cleanup_locked() -> None:
        if state["closed"]:
            return
        state["closed"] = True
        try:
            if state["declared"]:
                try:
                    cur.execute(f"CLOSE {_REDSHIFT_CURSOR_NAME}")
                except Exception:
                    pass
                state["declared"] = False
            try:
                conn.rollback()
            except Exception:
                pass
        finally:
            _close_quietly(cur)
            _close_quietly(conn)

    def _run_op(fn):
        with flag_lock:
            if state["aborted"] or state["closed"]:
                return None
            state["busy"] = True
        try:
            with op_lock:
                return fn()
        finally:
            with flag_lock:
                state["busy"] = False
                should_cleanup = state["aborted"] and not state["closed"]
            if should_cleanup:
                with op_lock:
                    _cleanup_locked()

    def _declare() -> None:
        conn.autocommit = False
        # Cursor.execute opens the transaction automatically when autocommit is False.
        # None skips pyformat interpolation, so a literal % in a custom query survives.
        cur.execute(f"DECLARE {_REDSHIFT_CURSOR_NAME} CURSOR FOR {sql}", args or None)
        state["declared"] = True

    def _fetch_batch() -> Optional[list[dict]]:
        cur.execute(f"FETCH FORWARD {size} FROM {_REDSHIFT_CURSOR_NAME}")
        if cur.description is None:
            return []
        columns = [col[0] for col in cur.description]
        rows = cur.fetchall()
        if not rows:
            return []
        return [dict(zip(columns, row)) for row in rows]

    def _finish() -> None:
        with op_lock:
            _cleanup_locked()

    await_cleanup = False
    try:
        await asyncio.to_thread(_run_op, _declare)
        while True:
            batch = await asyncio.to_thread(_run_op, _fetch_batch)
            if not batch:
                break
            yield batch
        await_cleanup = True
    except GeneratorExit:
        await_cleanup = True
        raise
    except Exception:
        await_cleanup = True
        raise
    finally:
        with flag_lock:
            state["aborted"] = True
            busy = state["busy"]
            closed = state["closed"]
        if not busy and not closed:
            if await_cleanup:
                await asyncio.to_thread(_finish)
            else:
                loop = asyncio.get_running_loop()
                if loop.is_closed():
                    _finish()
                else:
                    loop.run_in_executor(None, _finish)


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
