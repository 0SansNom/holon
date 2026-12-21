"""Each SQL wire driver reads through a server-side cursor, in batches."""

from __future__ import annotations

import asyncio
import datetime
import ipaddress
import socket
import ssl
import sys
import tempfile
import threading
import types
from pathlib import Path
from unittest.mock import AsyncMock, MagicMock, call, patch

import pytest

REPO = Path(__file__).resolve().parents[3]
sys.modules.setdefault("asyncpg", MagicMock())
sys.path.insert(0, str(REPO / "libs"))
sys.path.insert(0, str(REPO / "services" / "connectivity"))

from app import sql_drivers, sql_source_fetch  # noqa: E402
from app.source_registry_base import SourceFetchError  # noqa: E402

pytestmark = pytest.mark.unit

_ARGS = dict(host="db.example.com", port=1, database="d", username="u", password="p", sql="SELECT 1", args=[])


def _collect(dialect: str, **extra) -> list[list[dict]]:
    async def run():
        return [batch async for batch in sql_drivers.stream_dicts(dialect=dialect, batch_size=2, **{**_ARGS, **extra})]

    return asyncio.run(run())


def test_postgres_reads_a_cursor_inside_a_read_only_transaction() -> None:
    cursor = MagicMock()
    cursor.fetch = AsyncMock(side_effect=[[{"id": 1}, {"id": 2}], [{"id": 3}], []])
    transaction = MagicMock()
    transaction.__aenter__ = AsyncMock()
    transaction.__aexit__ = AsyncMock(return_value=False)
    conn = MagicMock()
    conn.transaction.return_value = transaction
    conn.cursor = AsyncMock(return_value=cursor)
    conn.close = AsyncMock()

    with patch.object(sql_drivers.asyncpg, "connect", AsyncMock(return_value=conn)):
        batches = _collect("alloydb")

    assert batches == [[{"id": 1}, {"id": 2}], [{"id": 3}]]
    conn.transaction.assert_called_once_with(readonly=True)
    cursor.fetch.assert_awaited_with(2)
    conn.close.assert_awaited_once()


def test_cockroachdb_declares_a_cursor_and_fetches() -> None:
    transaction = MagicMock()
    transaction.__aenter__ = AsyncMock()
    transaction.__aexit__ = AsyncMock(return_value=False)
    conn = MagicMock()
    conn.transaction.return_value = transaction
    conn.execute = AsyncMock()
    conn.fetch = AsyncMock(side_effect=[[{"id": 1}, {"id": 2}], [{"id": 3}], []])
    conn.close = AsyncMock()

    with patch.object(sql_drivers.asyncpg, "connect", AsyncMock(return_value=conn)):
        batches = _collect("cockroachdb")

    assert batches == [[{"id": 1}, {"id": 2}], [{"id": 3}]]
    conn.transaction.assert_called_once_with(readonly=True)
    conn.execute.assert_awaited_once_with("DECLARE holon_sync_cursor NO SCROLL CURSOR FOR SELECT 1")
    conn.fetch.assert_any_await("FETCH 2 FROM holon_sync_cursor")
    conn.cursor.assert_not_called()
    conn.close.assert_awaited_once()


def test_mysql_uses_an_unbuffered_cursor() -> None:
    cursor = MagicMock()
    cursor.execute = AsyncMock()
    cursor.fetchmany = AsyncMock(side_effect=[[{"id": 1}, {"id": 2}], []])
    cursor_cm = MagicMock()
    cursor_cm.__aenter__ = AsyncMock(return_value=cursor)
    cursor_cm.__aexit__ = AsyncMock(return_value=False)
    conn = MagicMock()
    conn.cursor.return_value = cursor_cm
    fake_aiomysql = MagicMock()
    fake_aiomysql.connect = AsyncMock(return_value=conn)
    fake_aiomysql.SSDictCursor = object()

    with patch.dict(sys.modules, {"aiomysql": fake_aiomysql}):
        batches = _collect("mariadb")

    assert batches == [[{"id": 1}, {"id": 2}]]
    conn.cursor.assert_called_once_with(fake_aiomysql.SSDictCursor)
    assert cursor.execute.await_args_list == [
        call("SET SESSION TRANSACTION READ ONLY"),
        call("SELECT 1", None),
    ]
    conn.close.assert_called_once()


def test_mssql_fetches_many_and_names_columns() -> None:
    cursor = AsyncMock()
    cursor.description = [("id",), ("name",)]
    cursor.fetchmany = AsyncMock(side_effect=[[(1, "a"), (2, "b")], [(3, "c")], []])
    cursor.__aenter__ = AsyncMock(return_value=cursor)
    cursor.__aexit__ = AsyncMock(return_value=None)
    conn = AsyncMock()
    conn.cursor = MagicMock(return_value=cursor)
    fake_aioodbc = MagicMock()
    fake_aioodbc.connect = AsyncMock(return_value=conn)

    with patch.dict(sys.modules, {"aioodbc": fake_aioodbc}):
        batches = _collect("azure_synapse", use_tls=True)

    assert batches == [[{"id": 1, "name": "a"}, {"id": 2, "name": "b"}], [{"id": 3, "name": "c"}]]
    assert "Encryption=require;" in fake_aioodbc.connect.await_args.kwargs["dsn"]
    conn.close.assert_awaited_once()


def test_snowflake_fetches_many_off_the_event_loop() -> None:
    cursor = MagicMock()
    cursor.fetchmany.side_effect = [[{"ID": 1}, {"ID": 2}], []]
    conn = MagicMock()
    conn.cursor.return_value = cursor
    fake_sf = MagicMock()
    fake_sf.connector.connect.return_value = conn
    fake_sf.connector.DictCursor = object()

    with patch.dict(sys.modules, {"snowflake": fake_sf, "snowflake.connector": fake_sf.connector}):
        batches = _collect("snowflake", host="acme-xy12345.snowflakecomputing.com")

    assert batches == [[{"ID": 1}, {"ID": 2}]]
    cursor.fetchmany.assert_called_with(2)
    cursor.close.assert_called_once()
    conn.close.assert_called_once()


def test_redshift_iam_secret_leaves_ordinary_passwords_alone() -> None:
    assert sql_drivers.redshift_iam_secret("p@ss") is None
    assert sql_drivers.redshift_iam_secret("{not json") is None
    assert sql_drivers.redshift_iam_secret('{"access_key_id": "AKIA"}') is None


def test_redshift_streams_batches_and_binds_the_cursor() -> None:
    cursor = MagicMock()
    cursor.description = [("updated_at",), ("id",)]
    cursor.fetchall.side_effect = [[("2024-01-02", 1), ("2024-01-03", 2)], []]
    conn = MagicMock()
    conn.cursor.return_value = cursor
    fake = MagicMock()
    fake.connect.return_value = conn

    with patch.dict(sys.modules, {"redshift_connector": fake}):
        batches = _collect(
            "redshift",
            sql='SELECT * FROM "public"."orders" WHERE "updated_at" >= %s',
            args=["2024-01-01"],
            use_tls=True,
        )

    assert batches == [[{"updated_at": "2024-01-02", "id": 1}, {"updated_at": "2024-01-03", "id": 2}]]
    fake.connect.assert_called_once_with(
        host="db.example.com",
        port=1,
        database="d",
        user="u",
        password="p",
        ssl=True,
        sslmode="verify-full",
        timeout=30,
    )
    assert conn.autocommit is False
    assert cursor.execute.call_args_list == [
        call('DECLARE holon_sync_cursor CURSOR FOR SELECT * FROM "public"."orders" WHERE "updated_at" >= %s', ["2024-01-01"]),
        call("FETCH FORWARD 2 FROM holon_sync_cursor"),
        call("FETCH FORWARD 2 FROM holon_sync_cursor"),
        call("CLOSE holon_sync_cursor"),
    ]
    conn.rollback.assert_called_once()
    cursor.close.assert_called_once()
    conn.close.assert_called_once()


def test_redshift_iam_secret_does_not_send_the_json_as_a_password() -> None:
    cursor = MagicMock()
    cursor.description = [("id",)]
    cursor.fetchall.side_effect = [[(1,)], []]
    conn = MagicMock()
    conn.cursor.return_value = cursor
    fake = MagicMock()
    fake.connect.return_value = conn
    secret = (
        '{"access_key_id":"AKIA","secret_access_key":"secret","session_token":"tok",'
        '"region":"eu-west-1","cluster_identifier":"analytics"}'
    )

    with patch.dict(sys.modules, {"redshift_connector": fake}):
        batches = _collect("redshift", password=secret, use_tls=True)

    assert batches == [[{"id": 1}]]
    kwargs = fake.connect.call_args.kwargs
    assert kwargs["iam"] is True
    assert kwargs["password"] == ""
    assert kwargs["db_user"] == "u"
    assert kwargs["access_key_id"] == "AKIA"
    assert kwargs["secret_access_key"] == "secret"
    assert kwargs["session_token"] == "tok"
    assert kwargs["region"] == "eu-west-1"
    assert kwargs["cluster_identifier"] == "analytics"
    assert kwargs["ssl"] is True
    assert kwargs["sslmode"] == "verify-full"
    assert kwargs["timeout"] == 30
    assert conn.autocommit is False
    conn.rollback.assert_called_once()
    cursor.close.assert_called_once()
    conn.close.assert_called_once()


def test_redshift_iam_provisioned_endpoint_preserves_host_and_pins_ip() -> None:
    endpoint = "analytics.abc123.us-east-1.redshift.amazonaws.com"
    seen: dict = {}

    class Connection:
        @staticmethod
        def __get_host_address_info(host: str, port: int):
            raise AssertionError(f"DNS lookup must not happen for {host}:{port}")

    cursor = MagicMock()
    cursor.description = [("id",)]
    cursor.fetchall.side_effect = [[(1,)], []]
    conn = MagicMock()
    conn._usock = None
    conn.cursor.return_value = cursor

    fake = types.ModuleType("redshift_connector")
    fake.Connection = Connection

    def _connect(**kwargs):
        seen["kwargs"] = kwargs
        seen["addr_info"] = Connection._Connection__get_host_address_info(kwargs["host"], kwargs["port"])
        return conn

    fake.connect = _connect

    with patch.dict(sys.modules, {"redshift_connector": fake}):
        batches = _collect(
            "redshift",
            host="54.12.34.56",
            port=5439,
            server_hostname=endpoint,
            password='{"access_key_id":"AKIA","secret_access_key":"secret"}',
            use_tls=True,
        )

    assert batches == [[{"id": 1}]]
    assert seen["kwargs"]["host"] == endpoint
    assert seen["kwargs"]["cluster_identifier"] == "analytics"
    assert seen["kwargs"]["region"] == "us-east-1"
    assert seen["kwargs"]["sslmode"] == "verify-full"
    assert seen["kwargs"]["timeout"] == 30
    assert seen["addr_info"] == ("54.12.34.56", 5439)
    assert getattr(sql_drivers._REDSHIFT_PIN_LOCAL, "pin", None) is None


def test_redshift_iam_serverless_endpoint_infers_workgroup_and_account() -> None:
    endpoint = "my-wg.123456789012.eu-west-1.redshift-serverless.amazonaws.com"
    seen: dict = {}

    class Connection:
        @staticmethod
        def __get_host_address_info(host: str, port: int):
            raise AssertionError(f"DNS lookup must not happen for {host}:{port}")

    cursor = MagicMock()
    cursor.description = [("id",)]
    cursor.fetchall.side_effect = [[(1,)], []]
    conn = MagicMock()
    conn._usock = None
    conn.cursor.return_value = cursor

    fake = types.ModuleType("redshift_connector")
    fake.Connection = Connection

    def _connect(**kwargs):
        seen["kwargs"] = kwargs
        return conn

    fake.connect = _connect

    with patch.dict(sys.modules, {"redshift_connector": fake}):
        batches = _collect(
            "redshift",
            host="54.12.34.56",
            port=5439,
            server_hostname=endpoint,
            password='{"access_key_id":"AKIA","secret_access_key":"secret"}',
            use_tls=True,
        )

    assert batches == [[{"id": 1}]]
    assert seen["kwargs"]["host"] == endpoint
    assert seen["kwargs"]["is_serverless"] is True
    assert seen["kwargs"]["serverless_work_group"] == "my-wg"
    assert seen["kwargs"]["serverless_acct_id"] == "123456789012"
    assert seen["kwargs"]["region"] == "eu-west-1"
    assert seen["kwargs"]["sslmode"] == "verify-full"
    assert seen["kwargs"]["timeout"] == 30


def test_redshift_iam_ip_host_without_cluster_metadata_fails() -> None:
    fake = MagicMock()
    with patch.dict(sys.modules, {"redshift_connector": fake}):
        with pytest.raises(ValueError, match="cluster_identifier"):
            _collect(
                "redshift",
                host="54.12.34.56",
                port=5439,
                password='{"access_key_id":"AKIA","secret_access_key":"secret"}',
                use_tls=True,
            )
    fake.connect.assert_not_called()


def test_redshift_stream_cleans_up_on_fetch_error() -> None:
    cursor = MagicMock()
    cursor.description = [("id",)]
    cursor.fetchall.side_effect = RuntimeError("fetch failed")
    conn = MagicMock()
    conn.cursor.return_value = cursor
    fake = MagicMock()
    fake.connect.return_value = conn

    with patch.dict(sys.modules, {"redshift_connector": fake}):
        with pytest.raises(RuntimeError, match="fetch failed"):
            _collect("redshift", use_tls=True)

    assert cursor.execute.call_args_list[-1] == call("CLOSE holon_sync_cursor")
    conn.rollback.assert_called_once()
    cursor.close.assert_called_once()
    conn.close.assert_called_once()


def test_redshift_cancel_during_connect_closes_late_connection() -> None:
    started = threading.Event()
    release = threading.Event()
    closed = threading.Event()
    conn = MagicMock()
    conn.close.side_effect = closed.set

    def _slow_connect(**_kwargs):
        started.set()
        release.wait(5.0)
        return conn

    async def _run() -> None:
        task = asyncio.create_task(
            sql_drivers.stream_dicts(
                dialect="redshift",
                batch_size=2,
                use_tls=True,
                **_ARGS,
            ).__anext__()
        )
        assert await asyncio.to_thread(started.wait, 2.0)
        task.cancel()
        with pytest.raises(asyncio.CancelledError):
            await task
        release.set()
        assert await asyncio.to_thread(closed.wait, 2.0)

    with patch.object(sql_drivers, "_connect_redshift", side_effect=_slow_connect):
        asyncio.run(_run())

    conn.close.assert_called_once()


def test_redshift_cancel_during_fetch_closes_cursor_and_connection() -> None:
    in_fetch = threading.Event()
    release = threading.Event()
    closed = threading.Event()
    cursor = MagicMock()
    cursor.description = [("id",)]

    def _execute(stmt, _args=None):
        if stmt.startswith("FETCH"):
            in_fetch.set()
            release.wait(5.0)

    cursor.execute.side_effect = _execute
    cursor.fetchall.return_value = [(1,)]
    conn = MagicMock()
    conn.cursor.return_value = cursor
    conn.close.side_effect = closed.set

    async def _run() -> None:
        task = asyncio.create_task(
            sql_drivers.stream_dicts(
                dialect="redshift",
                batch_size=2,
                use_tls=True,
                **_ARGS,
            ).__anext__()
        )
        assert await asyncio.to_thread(in_fetch.wait, 2.0)
        task.cancel()
        with pytest.raises(asyncio.CancelledError):
            await task
        assert not closed.is_set()
        release.set()
        assert await asyncio.to_thread(closed.wait, 2.0)

    with patch.object(sql_drivers, "_connect_redshift", return_value=conn):
        asyncio.run(_run())

    assert cursor.execute.call_args_list[-1] == call("CLOSE holon_sync_cursor")
    conn.rollback.assert_called_once()
    cursor.close.assert_called_once()
    conn.close.assert_called_once()


def _make_test_ca_and_cert(common_name: str):
    from cryptography import x509
    from cryptography.hazmat.primitives import hashes, serialization
    from cryptography.hazmat.primitives.asymmetric import rsa
    from cryptography.x509.oid import NameOID

    now = datetime.datetime.now(datetime.timezone.utc)
    ca_key = rsa.generate_private_key(public_exponent=65537, key_size=2048)
    ca_subject = x509.Name([x509.NameAttribute(NameOID.COMMON_NAME, "Holon Test CA")])
    ca_cert = (
        x509.CertificateBuilder()
        .subject_name(ca_subject)
        .issuer_name(ca_subject)
        .public_key(ca_key.public_key())
        .serial_number(x509.random_serial_number())
        .not_valid_before(now - datetime.timedelta(minutes=5))
        .not_valid_after(now + datetime.timedelta(hours=1))
        .add_extension(x509.BasicConstraints(ca=True, path_length=None), critical=True)
        .sign(ca_key, hashes.SHA256())
    )
    leaf_key = rsa.generate_private_key(public_exponent=65537, key_size=2048)
    leaf_subject = x509.Name([x509.NameAttribute(NameOID.COMMON_NAME, common_name)])
    leaf_cert = (
        x509.CertificateBuilder()
        .subject_name(leaf_subject)
        .issuer_name(ca_subject)
        .public_key(leaf_key.public_key())
        .serial_number(x509.random_serial_number())
        .not_valid_before(now - datetime.timedelta(minutes=5))
        .not_valid_after(now + datetime.timedelta(hours=1))
        .add_extension(x509.SubjectAlternativeName([x509.DNSName(common_name)]), critical=False)
        .sign(ca_key, hashes.SHA256())
    )
    ca_pem = ca_cert.public_bytes(serialization.Encoding.PEM)
    leaf_pem = leaf_cert.public_bytes(serialization.Encoding.PEM)
    leaf_key_pem = leaf_key.private_bytes(
        serialization.Encoding.PEM,
        serialization.PrivateFormat.TraditionalOpenSSL,
        serialization.NoEncryption(),
    )
    return ca_pem, leaf_pem, leaf_key_pem


def test_redshift_pinned_host_enforces_tls_hostname_verification(monkeypatch) -> None:
    configured_host = "analytics.abc123.us-east-1.redshift.amazonaws.com"

    def _run_case(cert_cn: str) -> tuple[list[list[dict]], str]:
        ca_pem, leaf_pem, leaf_key_pem = _make_test_ca_and_cert(cert_cn)
        with tempfile.TemporaryDirectory() as tmp:
            ca_path = Path(tmp) / "ca.pem"
            cert_path = Path(tmp) / "cert.pem"
            key_path = Path(tmp) / "key.pem"
            ca_path.write_bytes(ca_pem)
            cert_path.write_bytes(leaf_pem)
            key_path.write_bytes(leaf_key_pem)

            server_ctx = ssl.SSLContext(ssl.PROTOCOL_TLS_SERVER)
            server_ctx.load_cert_chain(str(cert_path), str(key_path))
            listener = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
            listener.bind(("127.0.0.1", 0))
            listener.listen(1)
            port = listener.getsockname()[1]

            def _serve() -> None:
                try:
                    raw, _addr = listener.accept()
                except OSError:
                    return
                with raw:
                    req = raw.recv(8)
                    if len(req) == 8:
                        raw.sendall(b"S")
                        try:
                            with server_ctx.wrap_socket(raw, server_side=True) as tls_sock:
                                tls_sock.recv(16)
                        except OSError:
                            pass

            server_thread = threading.Thread(target=_serve, daemon=True)
            server_thread.start()

            seen_peers: list[str] = []

            class _TlsStubCursor:
                description = [("id",)]

                def execute(self, _sql, _args=None):
                    return None

                def fetchall(self):
                    if getattr(self, "_done", False):
                        return []
                    self._done = True
                    return [(1,)]

                def close(self):
                    return None

            class Connection:
                @staticmethod
                def __get_host_address_info(host: str, target_port: int):
                    raise AssertionError(f"DNS lookup must not run for {host}:{target_port}")

                def __init__(self, *, host, port, use_ssl: bool, sslmode: str, timeout: int):
                    assert timeout == 30
                    addr = Connection._Connection__get_host_address_info(host, port)
                    sock = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
                    sock.settimeout(timeout)
                    sock.connect(addr)
                    try:
                        if use_ssl:
                            sock.sendall(b"\x00\x00\x00\x08\x04\xd2\x16\x2f")
                            assert sock.recv(1) == b"S"
                            client_ctx = ssl.SSLContext(ssl.PROTOCOL_TLS_CLIENT)
                            client_ctx.verify_mode = ssl.CERT_REQUIRED
                            client_ctx.load_verify_locations(cafile=str(ca_path))
                            client_ctx.check_hostname = sslmode == "verify-full"
                            sock = client_ctx.wrap_socket(sock, server_hostname=host)
                        self._usock = sock
                        seen_peers.append(sock.getpeername()[0])
                    except BaseException:
                        sock.close()
                        raise
                    self.autocommit = True

                def cursor(self):
                    return _TlsStubCursor()

                def rollback(self):
                    return None

                def close(self):
                    self._usock.close()

            fake = types.ModuleType("redshift_connector")
            fake.Connection = Connection
            fake.connect = lambda **kw: Connection(
                host=kw["host"],
                port=kw["port"],
                use_ssl=kw["ssl"],
                sslmode=kw.get("sslmode", "verify-ca"),
                timeout=kw["timeout"],
            )

            class _Pool:
                async def fetchrow(self, sql: str, *args):
                    if "FROM sql_source" in sql:
                        return {
                            "connection_name": "rs",
                            "table_name": "orders",
                            "query": None,
                            "cursor_property": None,
                            "last_cursor_value": None,
                            "cursor_boundary_keys": None,
                        }
                    return {
                        "dialect": "redshift",
                        "host": configured_host,
                        "port": port,
                        "database": "dev",
                        "warehouse": None,
                        "username": "reader",
                        "password": None,
                        "secret_ref": "env:HOLON_CONN_ACME__REDSHIFT",
                        "use_tls": True,
                    }

            monkeypatch.setattr(sql_source_fetch, "pin_connector_host", lambda _host: "127.0.0.1")
            monkeypatch.setattr(sql_source_fetch, "resolve_source_secret", lambda _ref, tenant_id: "s3cret")
            monkeypatch.setattr(sql_source_fetch, "connector_secret", lambda **_kw: "s3cret")

            async def _fetch() -> list[list[dict]]:
                batches, _commit = await sql_source_fetch.fetch_for_dataset(_Pool(), "acme", "orders")
                return [batch async for batch in batches]

            try:
                with patch.dict(sys.modules, {"redshift_connector": fake}):
                    return asyncio.run(_fetch()), (seen_peers[0] if seen_peers else "")
            finally:
                listener.close()
                server_thread.join(timeout=2.0)

    with pytest.raises(SourceFetchError) as exc_info:
        _run_case("attacker.example.com")
    assert isinstance(exc_info.value.__cause__, ssl.SSLCertVerificationError)

    batches, peer_ip = _run_case(configured_host)
    assert batches == [[{"id": 1}]]
    assert ipaddress.ip_address(peer_ip) == ipaddress.ip_address("127.0.0.1")
