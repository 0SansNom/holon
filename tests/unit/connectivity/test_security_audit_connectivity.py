"""Security audit regression tests for Connectivity."""

from __future__ import annotations

import asyncio
import json
import sys
from pathlib import Path
from unittest.mock import AsyncMock, MagicMock, patch

import pytest

REPO = Path(__file__).resolve().parents[3]
sys.modules.setdefault("asyncpg", MagicMock())
sys.path.insert(0, str(REPO / "libs"))
sys.path.insert(0, str(REPO / "services" / "connectivity"))

from app import pipeline, sql_drivers  # noqa: E402
from app.source_registry_base import SourceConfigError  # noqa: E402
from app.sql_source_validation import _require_select_only  # noqa: E402
from holon_common.connector_safety import ConnectorSafetyError  # noqa: E402

pytestmark = pytest.mark.unit


def test_sql_lexer_blocks_obfuscated_and_forbidden_queries() -> None:
    # Unclosed literals/comments fail closed
    for bad in (
        "SELECT 'unterminated",
        "SELECT /* unterminated",
        "SELECT $$ unterminated",
        'SELECT "unterminated',
        "SELECT [unterminated",
        "SELECT `unterminated",
    ):
        dialect = "mssql" if "[" in bad else ("mysql" if "`" in bad else "postgres")
        with pytest.raises(SourceConfigError):
            _require_select_only(bad, dialect)

    # Quoted / schema-qualified forbidden Postgres functions
    for bad in (
        'SELECT "query_to_xml"(\'select 1\', true, false, \'\')',
        "SELECT pg_catalog.pg_stat_file('/etc/passwd')",
        "SELECT pg_ls_dir('.')",
        "SELECT pg_terminate_backend(123)",
        "SELECT pg_cancel_backend(123)",
        "SELECT set_config('log_statement', 'none', false)",
        "SELECT * INTO UNLOGGED tmp_tbl FROM orders",
        "SELECT E'escaped\\'; DROP TABLE users --",
        "SELECT $$ok$$; DROP TABLE users",
    ):
        with pytest.raises(SourceConfigError):
            _require_select_only(bad, "postgres")

    # Bracketed / backticked SELECT ... INTO and MySQL executable comments
    with pytest.raises(SourceConfigError):
        _require_select_only("SELECT * INTO [tmp_tbl] FROM orders", "mssql")
    with pytest.raises(SourceConfigError):
        _require_select_only("SELECT * INTO `tmp_tbl` FROM orders", "mysql")
    with pytest.raises(SourceConfigError):
        _require_select_only("SELECT /*!50000 1 */ FROM orders", "mysql")

    # Benign queries with comments (including nested Postgres), quoted semicolons, and MySQL double-quoted strings
    _require_select_only("SELECT E'it\\'s ok' AS msg FROM orders", "postgres")
    _require_select_only("SELECT $$hello;world$$ AS msg FROM orders", "postgres")
    _require_select_only("SELECT /* outer /* inner */ still outer */ 1 FROM orders", "postgres")
    _require_select_only('SELECT "a;b" FROM orders', "postgres")
    _require_select_only("SELECT id # trailing comment\nFROM orders", "mysql")
    _require_select_only('SELECT "hello;world" FROM orders', "mysql")
    with pytest.raises(SourceConfigError):
        _require_select_only("SELECT /* outer /* inner */ 1", "postgres")
    with pytest.raises(SourceConfigError):
        _require_select_only('SELECT "unterminated', "mysql")


def test_fetch_postgres_uses_readonly_transaction() -> None:
    events: list[str] = []

    class _Tx:
        def __init__(self, readonly: bool) -> None:
            events.append(f"tx(readonly={readonly})")

        async def __aenter__(self):
            return self

        async def __aexit__(self, *exc):
            return False

    conn = MagicMock()
    conn.transaction = lambda readonly=False: _Tx(readonly)
    conn.fetch = AsyncMock(return_value=[{"id": 1}])
    conn.close = AsyncMock()

    with patch.object(sql_drivers, "_connect_postgres", AsyncMock(return_value=conn)):
        rows = asyncio.run(
            sql_drivers._fetch_postgres("db.example", 5432, "app", "u", "p", "SELECT 1", [])
        )
    assert rows == [{"id": 1}]
    assert events == ["tx(readonly=True)"]


def test_mssql_tls_fails_closed_in_production_without_ca_bundle(monkeypatch) -> None:
    monkeypatch.setenv("HOLON_ENV", "production")
    with (
        patch("os.path.isfile", return_value=False),
        patch.dict(sys.modules, {"aioodbc": MagicMock()}),
    ):
        with pytest.raises(ConnectorSafetyError, match="ca-certificates.crt"):
            asyncio.run(
                sql_drivers._connect_mssql(
                    "1.2.3.4", 1433, "db", "u", "p", True, server_name="sql.example.com"
                )
            )


def test_mssql_tls_keeps_pinned_ip_in_dsn(monkeypatch) -> None:
    monkeypatch.delenv("HOLON_ENV", raising=False)
    fake_aioodbc = MagicMock()
    fake_aioodbc.connect = AsyncMock(return_value=AsyncMock())
    with patch.dict(sys.modules, {"aioodbc": fake_aioodbc}):
        asyncio.run(
            sql_drivers._connect_mssql(
                "1.2.3.4", 1433, "db", "u", "p", True, server_name="sql.example.com"
            )
        )
    dsn = fake_aioodbc.connect.await_args.kwargs["dsn"]
    assert "SERVER={1.2.3.4};" in dsn
    assert "sql.example.com" not in dsn
    assert "Encryption=require;" in dsn


def test_named_tls_context_overrides_wrap_socket() -> None:
    ctx = sql_drivers.tls_context("db.example.com")
    assert ctx.tls_name == "db.example.com"
    with patch("ssl.SSLContext.wrap_socket", return_value="wrapped") as mock_wrap:
        result = ctx.wrap_socket(object(), server_hostname="1.2.3.4")
    assert result == "wrapped"
    assert mock_wrap.call_args.kwargs["server_hostname"] == "db.example.com"


def test_pipeline_rejects_traversal_function_name() -> None:
    with pytest.raises(ValueError, match="invalid function_name"):
        pipeline._validate_steps([
            {
                "step_name": "s1",
                "input_dataset": "a",
                "function_name": "../admin/secret",
                "output_dataset": "b",
            }
        ])


def test_object_source_registry_validates_azure_and_gcs_token_uri() -> None:
    lib = MagicMock()
    lib.ArrowException = Exception
    pa_stubs = {
        "pyarrow": MagicMock(),
        "pyarrow.fs": MagicMock(),
        "pyarrow.csv": MagicMock(),
        "pyarrow.json": MagicMock(),
        "pyarrow.parquet": MagicMock(),
        "pyarrow.lib": lib,
    }
    with patch.dict(sys.modules, pa_stubs):
        from app import object_source_registry

        bad_sa = json.dumps({
            "type": "service_account",
            "client_email": "x@y.iam.gserviceaccount.com",
            "private_key": "-----BEGIN PRIVATE KEY-----\nabc\n-----END PRIVATE KEY-----\n",
            "token_uri": "http://169.254.169.254/latest/meta-data/",
        })
        with pytest.raises(SourceConfigError, match="token_uri"):
            object_source_registry._validate_gcs_service_account_json(bad_sa)

        with pytest.raises(SourceConfigError, match="Azure storage account name"):
            asyncio.run(
                object_source_registry.register_connection(
                    MagicMock(),
                    tenant_id="acme",
                    name="az",
                    access_key_id="INVALID_UPPER",
                    created_by_urn="hl:acme:global:user:a",
                    kind="azure",
                )
            )

        with pytest.raises(SourceConfigError, match="custom Azure endpoint"):
            asyncio.run(
                object_source_registry.register_connection(
                    MagicMock(),
                    tenant_id="acme",
                    name="az",
                    access_key_id="validacct123",
                    endpoint="https://evil.example.com",
                    created_by_urn="hl:acme:global:user:a",
                    kind="azure",
                )
            )

        with pytest.raises(SourceConfigError, match="userinfo"):
            asyncio.run(
                object_source_registry.register_connection(
                    MagicMock(),
                    tenant_id="acme",
                    name="s3",
                    access_key_id="ak",
                    endpoint="https://user:pass@s3.example.com",
                    created_by_urn="hl:acme:global:user:a",
                    kind="s3",
                )
            )


def test_write_target_registry_blocks_legacy_shared_db_in_production(monkeypatch) -> None:
    from app import write_target_registry

    monkeypatch.setenv("HOLON_ENV", "production")
    monkeypatch.delenv("HOLON_ALLOW_LEGACY_SHARED_SOURCE_DB", raising=False)
    with pytest.raises(write_target_registry.WriteTargetConfigError, match="disabled in production"):
        asyncio.run(
            write_target_registry.register_write_target(
                MagicMock(),
                tenant_id="acme",
                dataset_name="orders",
                table_name="orders",
                id_column="id",
                allowed_properties={"status": "status"},
                created_by_urn="hl:acme:global:user:a",
            )
        )


def test_generic_source_registry_clears_stale_secret_on_blank_or_destination_change() -> None:
    from app import generic_source_registry

    executed: list[tuple] = []
    pool = MagicMock()
    pool.fetchrow = AsyncMock(return_value={
        "auth_type": "header",
        "oauth2_token_url": None,
        "oauth2_client_id": None,
        "auth_header_value": "old-secret",
        "oauth2_client_secret": None,
        "secret_ref": None,
        "allowed_origin": "https://api.example.com",
    })
    pool.execute = AsyncMock(side_effect=lambda *args: executed.append(args))

    with (
        patch.object(generic_source_registry, "get_connection", AsyncMock(return_value={"name": "c"})),
        patch.dict("os.environ", {"HOLON_ENV": "development"}),
    ):
        with pytest.raises(SourceConfigError):
            asyncio.run(
                generic_source_registry.register_connection(
                    pool,
                    tenant_id="acme",
                    name="c",
                    created_by_urn="hl:acme:global:user:a",
                    auth_type="header",
                    auth_header_name="Authorization",
                    auth_header_value="   ",
                    allowed_origin="https://evil.example.com",
                )
            )

        asyncio.run(
            generic_source_registry.register_connection(
                pool,
                tenant_id="acme",
                name="c",
                created_by_urn="hl:acme:global:user:a",
                auth_type="header",
                auth_header_name="Authorization",
                auth_header_value="new-secret",
                allowed_origin="https://other.example.com",
            )
        )
    assert executed
    # oauth2_client_secret and secret_ref are not retained from old row
    params = executed[0]
    assert params[5] == "new-secret"
    assert params[8] is None
    assert params[10] is None


def test_a_file_one_row_over_the_limit_is_refused() -> None:
    import io

    from app.file_batches import iter_file_batches

    csv = b"id\n1\n2\n3\n"
    assert sum(len(b) for b in iter_file_batches(io.BytesIO(csv), "csv", max_rows=3)) == 3
    with pytest.raises(ValueError, match="maximum row limit \\(2\\)"):
        list(iter_file_batches(io.BytesIO(csv), "csv", max_rows=2))


@pytest.mark.parametrize(
    ("endpoint", "message"),
    [
        ("ftp://s3.example.com", "scheme must be http or https"),
        ("https://s3.example.com/bucket", "must not contain a path"),
        ("https://s3.example.com?x=1", "must not contain a path"),
    ],
)
def test_s3_endpoints_with_another_scheme_a_path_or_a_query_are_refused(endpoint, message) -> None:
    lib = MagicMock()
    lib.ArrowException = Exception
    stubs = {name: MagicMock() for name in ("pyarrow", "pyarrow.fs", "pyarrow.csv", "pyarrow.json", "pyarrow.parquet")}
    with patch.dict(sys.modules, {**stubs, "pyarrow.lib": lib}):
        from app import object_source_registry

        with pytest.raises(SourceConfigError, match=message):
            asyncio.run(
                object_source_registry.register_connection(
                    MagicMock(),
                    tenant_id="acme",
                    name="s3",
                    access_key_id="ak",
                    endpoint=endpoint,
                    created_by_urn="hl:acme:global:user:a",
                    kind="s3",
                )
            )
