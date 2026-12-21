from __future__ import annotations

import asyncio
import sys
import types
from pathlib import Path
from unittest.mock import AsyncMock, MagicMock, patch

import pytest

REPO = Path(__file__).resolve().parents[3]
sys.path.insert(0, str(REPO / "libs"))
sys.path.insert(0, str(REPO / "services" / "connectivity"))


def _ensure_iceberg_stubs() -> None:
    if "pyarrow" not in sys.modules:
        pa_mod = types.ModuleType("pyarrow")
        pa_mod.__path__ = []  # type: ignore[attr-defined]
        pa_mod.Schema = object
        pa_mod.Table = object
        pa_mod.types = types.SimpleNamespace(is_null=lambda _: False)
        pa_fs = types.ModuleType("pyarrow.fs")
        sys.modules["pyarrow"] = pa_mod
        sys.modules["pyarrow.fs"] = pa_fs
        for sub in ("csv", "json", "parquet", "compute", "lib"):
            sys.modules[f"pyarrow.{sub}"] = types.ModuleType(f"pyarrow.{sub}")
        sys.modules["pyarrow.lib"].ArrowException = Exception  # type: ignore[attr-defined]
    if "pyiceberg" not in sys.modules:
        pi = types.ModuleType("pyiceberg")
        cat = types.ModuleType("pyiceberg.catalog")
        cat.load_catalog = MagicMock()
        exc = types.ModuleType("pyiceberg.exceptions")

        class _NoSuchTableError(Exception):
            pass

        class _CommitFailedException(Exception):
            pass

        class _NamespaceAlreadyExistsError(Exception):
            pass

        exc.NoSuchTableError = _NoSuchTableError
        exc.CommitFailedException = _CommitFailedException
        exc.NamespaceAlreadyExistsError = _NamespaceAlreadyExistsError
        sys.modules["pyiceberg"] = pi
        sys.modules["pyiceberg.catalog"] = cat
        sys.modules["pyiceberg.exceptions"] = exc
    if "paramiko" not in sys.modules:
        pm = types.ModuleType("paramiko")
        pm.AutoAddPolicy = object  # type: ignore[attr-defined]
        pm.RejectPolicy = object  # type: ignore[attr-defined]
        pm.WarningPolicy = object  # type: ignore[attr-defined]
        pm.MissingHostKeyPolicy = object  # type: ignore[attr-defined]
        sys.modules["paramiko"] = pm


_ensure_iceberg_stubs()

from app import iceberg_reader, iceberg_writer  # noqa: E402
from app.cursor_window import CursorTracker  # noqa: E402
from app.source_registry_base import SourceConfigError  # noqa: E402
from app.sql_source_validation import _require_select_only  # noqa: E402


@pytest.mark.unit
def test_iceberg_writer_does_not_rename_legacy_table_without_explicit_owner(monkeypatch) -> None:
    monkeypatch.delenv("HOLON_ICEBERG_LEGACY_TENANT", raising=False)
    catalog = MagicMock()
    ident = iceberg_writer._ensure_prefixed_identifier(catalog, "tenantb", "customers")
    assert ident == ("raw", "tenantb__customers")
    catalog.rename_table.assert_not_called()

    monkeypatch.setenv("HOLON_ICEBERG_LEGACY_TENANT", "tenanta")
    ident_b = iceberg_writer._ensure_prefixed_identifier(catalog, "tenantb", "customers")
    assert ident_b == ("raw", "tenantb__customers")
    catalog.rename_table.assert_not_called()

    catalog.load_table.side_effect = iceberg_writer.NoSuchTableError("missing")
    ident_a = iceberg_writer._ensure_prefixed_identifier(catalog, "tenanta", "customers")
    assert ident_a == ("raw", "tenanta__customers")
    catalog.rename_table.assert_called_once_with(("raw", "customers"), ("raw", "tenanta__customers"))


@pytest.mark.unit
def test_iceberg_reader_does_not_fallback_to_legacy_table_for_other_tenants(monkeypatch) -> None:
    monkeypatch.setenv("HOLON_ICEBERG_LEGACY_TENANT", "tenanta")
    catalog = MagicMock()
    catalog.load_table.side_effect = iceberg_reader.NoSuchTableError("missing")
    with patch.object(iceberg_reader, "_load_catalog", return_value=catalog):
        with pytest.raises(iceberg_reader.NoSuchTableError):
            list(iceberg_reader.iter_table_batches(
                "customers",
                tenant_id="tenantb",
                batch_rows=10,
                catalog_uri="u",
                warehouse="w",
                s3_endpoint="e",
                access_key="k",
                secret_key="s",
                region="r",
            ))
    called_ids = [call.args[0] for call in catalog.load_table.call_args_list]
    assert called_ids == [("raw", "tenantb__customers")]


@pytest.mark.unit
def test_cursor_tracker_case_insensitive_for_snowflake() -> None:
    tracker = CursorTracker(
        cursor_property="updated_at",
        last_cursor="2026-01-01T00:00:00Z",
        boundary_keys="[]",
        case_insensitive=True,
    )
    kept = tracker.keep(
        [
            {"ID": 1, "UPDATED_AT": "2025-12-31T00:00:00Z"},
            {"ID": 2, "UPDATED_AT": "2026-01-02T00:00:00Z"},
        ]
    )
    assert [r["ID"] for r in kept] == [2]
    adv = tracker.result()
    assert adv.changed is True
    assert adv.cursor == "2026-01-02T00:00:00Z"


@pytest.mark.unit
@pytest.mark.parametrize(
    "query,dialect",
    [
        ("SELECT 1 EXEC('DROP TABLE x')", "mssql"),
        ("SELECT 1 EXEC sp_executesql N'SELECT 1'", "mssql"),
        ("WITH c AS (SELECT 1 AS a) MERGE INTO t USING c ON t.a = c.a", "postgres"),
        ("SELECT 1 WAITFOR DELAY '0:0:5'", "mssql"),
        ("SELECT 1 DECLARE @x INT", "mssql"),
        ("SELECT 'a\\' UNION SELECT pg_read_file('/etc/passwd') -- '", "postgres"),
        ("SELECT 1 /*!50000 INTO OUTFILE '/tmp/pwn' */", "mysql"),
        ("SELECT 1 /*!50000 SLEEP(10) */", "mysql"),
    ],
)
def test_sql_validation_blocks_exec_merge_and_mssql_bypass(query: str, dialect: str) -> None:
    with pytest.raises(SourceConfigError):
        _require_select_only(query, dialect=dialect)


@pytest.mark.unit
def test_sql_validation_allows_forbidden_words_inside_comments_and_strings() -> None:
    _require_select_only(
        "SELECT id, 'delete me exec' AS note /* drop table */ FROM customers -- update x",
        dialect="mssql",
    )


@pytest.mark.unit
def test_admin_quiesce_requires_approve_permission(monkeypatch) -> None:
    monkeypatch.setenv("HOLON_TENANT_ID", "acme")
    monkeypatch.setenv("HOLON_WORKSPACE_ID", "main")
    monkeypatch.setenv("HOLON_JWT_SECRET", "s" * 32)
    monkeypatch.setenv("HOLON_KNOWLEDGE_URL", "http://know")
    monkeypatch.setenv("HOLON_IDENTITY_URL", "http://id")
    monkeypatch.setenv("HOLON_DB_URL", "postgresql://u:p@localhost/db")
    monkeypatch.setenv("HOLON_KAFKA_BOOTSTRAP", "localhost:9092")
    monkeypatch.setenv("HOLON_SPICEDB_URL", "http://spicedb")
    monkeypatch.setenv("HOLON_SPICEDB_PRESHARED_KEY", "tok")
    monkeypatch.setenv("HOLON_OPA_URL", "http://opa")
    monkeypatch.setenv("HOLON_S3_ENDPOINT", "http://minio")
    monkeypatch.setenv("AWS_ACCESS_KEY_ID", "ak")
    monkeypatch.setenv("AWS_SECRET_ACCESS_KEY", "sk")
    monkeypatch.setenv("AWS_REGION", "us-east-1")
    monkeypatch.setenv("HOLON_ICEBERG_CATALOG_URI", "http://iceberg")
    monkeypatch.setenv("HOLON_ICEBERG_WAREHOUSE", "s3://wh")
    from holon_common import Principal
    from app.routers import admin

    principal = Principal(
        urn="hl:acme:global:user:alice",
        type="user",
        tenant_id=admin.TENANT_ID,
        display_name="Alice",
    )
    body = MagicMock(quiesced=True)
    with (
        patch.object(admin, "require_tenant_match"),
        patch.object(admin, "_authorize_workspace", new_callable=AsyncMock, side_effect=PermissionError("denied")) as authz,
    ):
        with pytest.raises(PermissionError):
            asyncio.run(admin.admin_quiesce(body, principal))
        authz.assert_awaited_once_with(principal, "approve", workspace_id=admin.WORKSPACE_ID)


@pytest.mark.unit
def test_run_pipeline_propagates_tenant_and_workspace(monkeypatch) -> None:
    monkeypatch.setenv("HOLON_TENANT_ID", "acme")
    monkeypatch.setenv("HOLON_WORKSPACE_ID", "main")
    monkeypatch.setenv("HOLON_JWT_SECRET", "s" * 32)
    monkeypatch.setenv("HOLON_KNOWLEDGE_URL", "http://know")
    monkeypatch.setenv("HOLON_IDENTITY_URL", "http://id")
    monkeypatch.setenv("HOLON_DB_URL", "postgresql://u:p@localhost/db")
    monkeypatch.setenv("HOLON_KAFKA_BOOTSTRAP", "localhost:9092")
    monkeypatch.setenv("HOLON_SPICEDB_URL", "http://spicedb")
    monkeypatch.setenv("HOLON_SPICEDB_PRESHARED_KEY", "tok")
    monkeypatch.setenv("HOLON_OPA_URL", "http://opa")
    monkeypatch.setenv("HOLON_S3_ENDPOINT", "http://minio")
    monkeypatch.setenv("AWS_ACCESS_KEY_ID", "ak")
    monkeypatch.setenv("AWS_SECRET_ACCESS_KEY", "sk")
    monkeypatch.setenv("AWS_REGION", "us-east-1")
    monkeypatch.setenv("HOLON_ICEBERG_CATALOG_URI", "http://iceberg")
    monkeypatch.setenv("HOLON_ICEBERG_WAREHOUSE", "s3://wh")
    from holon_common import EventActor
    from app import ingest_pipeline

    definition = {
        "name": "p1",
        "workspace_id": "ws-beta",
        "steps": [
            {
                "step_name": "s1",
                "input_dataset": "in_ds",
                "output_dataset": "out_ds",
                "function_name": "fn1",
            }
        ],
    }
    sync_res = MagicMock()
    sync_res.model_dump.return_value = {"snapshot_id": 1}
    fake_resp = MagicMock()
    fake_resp.raise_for_status = MagicMock()
    fake_resp.json.return_value = {"rows": [{"id": 1}]}
    fake_client = MagicMock()
    fake_client.post = AsyncMock(return_value=fake_resp)
    client_cm = MagicMock()
    client_cm.__aenter__ = AsyncMock(return_value=fake_client)
    client_cm.__aexit__ = AsyncMock(return_value=False)

    with (
        patch.object(ingest_pipeline.pipeline, "get_pipeline", new_callable=AsyncMock, return_value=definition),
        patch.object(ingest_pipeline.pipeline, "record_run", new_callable=AsyncMock, return_value={"status": "succeeded"}),
        patch.object(ingest_pipeline, "_latest_dataset_version_urn", new_callable=AsyncMock, return_value="dv1") as latest_dv,
        patch.object(ingest_pipeline.iceberg_reader, "iter_table_batches", side_effect=lambda *a, **k: (batch for batch in [[{"id": 1}]])),
        patch.object(ingest_pipeline.iceberg_writer, "SnapshotWriter", return_value=MagicMock()),
        patch.object(ingest_pipeline, "_function_invocation_token", return_value="tok") as fn_tok,
        patch.object(ingest_pipeline, "_finalize_sync", new_callable=AsyncMock, return_value=sync_res) as finalize,
        patch.object(ingest_pipeline.httpx, "AsyncClient", return_value=client_cm),
    ):
        asyncio.run(
            ingest_pipeline._run_pipeline(
                "p1",
                actor=EventActor(type="user", urn="hl:beta:global:user:bob"),
                tenant_id="beta",
            )
        )

    fn_tok.assert_called_once_with(tenant_id="beta")
    latest_dv.assert_awaited_once_with("in_ds", tenant_id="beta")
    assert finalize.await_args.kwargs["tenant_id"] == "beta"
    assert finalize.await_args.kwargs["workspace_id"] == "ws-beta"
    assert finalize.await_args.kwargs["connector_urn"] == "hl:beta:global:connector:pipeline-transform"
