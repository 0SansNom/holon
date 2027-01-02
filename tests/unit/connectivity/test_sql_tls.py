"""TLS is passed through to the postgres and mysql drivers."""

from __future__ import annotations

import asyncio
import ssl
import sys
from pathlib import Path
from unittest.mock import AsyncMock, MagicMock, patch

REPO = Path(__file__).resolve().parents[3]
sys.modules.setdefault("asyncpg", MagicMock())
sys.path.insert(0, str(REPO / "libs"))
sys.path.insert(0, str(REPO / "services" / "connectivity"))

from app import sql_drivers  # noqa: E402


def test_postgres_use_tls_sets_asyncpg_ssl() -> None:
    async def _run() -> None:
        conn = AsyncMock()
        tx = MagicMock()
        tx.__aenter__ = AsyncMock(return_value=tx)
        tx.__aexit__ = AsyncMock(return_value=False)
        conn.transaction = MagicMock(return_value=tx)
        conn.fetch = AsyncMock(return_value=[])
        conn.close = AsyncMock()
        with patch.object(sql_drivers.asyncpg, "connect", AsyncMock(return_value=conn)) as connect:
            await sql_drivers.fetch_dicts(
                dialect="alloydb",
                host="alloy.example",
                port=5432,
                database="db",
                username="u",
                password="p",
                sql="SELECT 1",
                args=[],
                use_tls=True,
            )
        context = connect.await_args.kwargs["ssl"]
        assert isinstance(context, ssl.SSLContext)
        assert context.tls_name == "alloy.example"
        assert context.check_hostname and context.verify_mode == ssl.CERT_REQUIRED

    asyncio.run(_run())


def test_mysql_use_tls_sets_ssl_context() -> None:
    async def _run() -> None:
        cursor = MagicMock()
        cursor.execute = AsyncMock()
        cursor.fetchall = AsyncMock(return_value=[])
        cursor_cm = MagicMock()
        cursor_cm.__aenter__ = AsyncMock(return_value=cursor)
        cursor_cm.__aexit__ = AsyncMock(return_value=False)
        conn = MagicMock()
        conn.cursor.return_value = cursor_cm
        conn.close = MagicMock()
        fake_aiomysql = MagicMock()
        fake_aiomysql.connect = AsyncMock(return_value=conn)
        fake_aiomysql.DictCursor = object()

        with patch.dict(sys.modules, {"aiomysql": fake_aiomysql}):
            await sql_drivers.fetch_dicts(
                dialect="singlestore",
                host="svc.singlestore.com",
                port=3306,
                database="db",
                username="u",
                password="p",
                sql="SELECT 1",
                args=[],
                use_tls=True,
            )

        assert isinstance(fake_aiomysql.connect.await_args.kwargs["ssl"], ssl.SSLContext)
        assert fake_aiomysql.connect.await_args.kwargs["ssl"].tls_name == "svc.singlestore.com"

    asyncio.run(_run())


def test_postgres_dials_the_pinned_address_and_verifies_the_configured_name() -> None:
    async def _run() -> None:
        conn = AsyncMock()
        tx = MagicMock()
        tx.__aenter__ = AsyncMock(return_value=tx)
        tx.__aexit__ = AsyncMock(return_value=False)
        conn.transaction = MagicMock(return_value=tx)
        conn.fetch = AsyncMock(return_value=[])
        with patch.object(sql_drivers.asyncpg, "connect", AsyncMock(return_value=conn)) as connect:
            await sql_drivers.fetch_dicts(
                dialect="postgres",
                host="93.184.216.34",
                server_name="db.example.com",
                port=5432,
                database="db",
                username="u",
                password="p",
                sql="SELECT 1",
                args=[],
                use_tls=True,
            )
        kwargs = connect.await_args.kwargs
        assert kwargs["host"] == "93.184.216.34"
        assert kwargs["ssl"].tls_name == "db.example.com"

    asyncio.run(_run())


def test_tls_context_overrides_the_dialed_address() -> None:
    context = sql_drivers.tls_context("db.example.com")
    tls = context.wrap_bio(ssl.MemoryBIO(), ssl.MemoryBIO(), server_hostname="93.184.216.34")
    assert tls.server_hostname == "db.example.com"


def _self_signed(tmp_path: Path, name: str) -> tuple[Path, Path]:
    import datetime

    from cryptography import x509
    from cryptography.hazmat.primitives import hashes, serialization
    from cryptography.hazmat.primitives.asymmetric import ec
    from cryptography.x509.oid import NameOID

    key = ec.generate_private_key(ec.SECP256R1())
    subject = x509.Name([x509.NameAttribute(NameOID.COMMON_NAME, name)])
    now = datetime.datetime.now(datetime.timezone.utc)
    cert = (
        x509.CertificateBuilder()
        .subject_name(subject)
        .issuer_name(subject)
        .public_key(key.public_key())
        .serial_number(x509.random_serial_number())
        .not_valid_before(now - datetime.timedelta(minutes=1))
        .not_valid_after(now + datetime.timedelta(hours=1))
        .add_extension(x509.SubjectAlternativeName([x509.DNSName(name)]), critical=False)
        .add_extension(x509.BasicConstraints(ca=True, path_length=None), critical=True)
        .sign(key, hashes.SHA256())
    )
    cert_path, key_path = tmp_path / "cert.pem", tmp_path / "key.pem"
    cert_path.write_bytes(cert.public_bytes(serialization.Encoding.PEM))
    key_path.write_bytes(
        key.private_bytes(
            serialization.Encoding.PEM, serialization.PrivateFormat.PKCS8, serialization.NoEncryption()
        )
    )
    return cert_path, key_path


def _handshake(tmp_path: Path, tls_name: str) -> None:
    cert_path, key_path = _self_signed(tmp_path, "db.example.com")
    server_context = ssl.SSLContext(ssl.PROTOCOL_TLS_SERVER)
    server_context.load_cert_chain(cert_path, key_path)
    client_context = sql_drivers.tls_context(tls_name)
    client_context.load_verify_locations(cert_path)

    async def _run() -> None:
        async def handle(reader, writer):
            writer.close()

        server = await asyncio.start_server(handle, "127.0.0.1", 0, ssl=server_context)
        port = server.sockets[0].getsockname()[1]
        try:
            _reader, writer = await asyncio.open_connection("127.0.0.1", port, ssl=client_context)
            writer.close()
        finally:
            server.close()
            await server.wait_closed()

    asyncio.run(_run())


def test_tls_handshake_to_an_ip_accepts_the_certificate_of_the_configured_name(tmp_path) -> None:
    _handshake(tmp_path, "db.example.com")


def test_tls_handshake_still_rejects_a_certificate_for_another_name(tmp_path) -> None:
    import pytest

    with pytest.raises(ssl.SSLCertVerificationError):
        _handshake(tmp_path, "other.example.com")
