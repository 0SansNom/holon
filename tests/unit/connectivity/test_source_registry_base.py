"""Shared source-registry base: secrets, dataset conflicts, deferred cursor commits."""

from __future__ import annotations

import asyncio
import sys
from pathlib import Path
from unittest.mock import AsyncMock, MagicMock

import pytest

REPO = Path(__file__).resolve().parents[3]
sys.path.insert(0, str(REPO / "libs"))
sys.path.insert(0, str(REPO / "services" / "connectivity"))

from holon_common.connector_safety import ConnectorSafetyError  # noqa: E402

from app.source_registry_base import (  # noqa: E402
    ConnectionConflictError,
    SourceConflictError,
    SourceFetchError,
    assert_dataset_available,
    delete_row,
    get_row,
    is_registered,
    list_rows,
    make_column_cursor_commit,
    make_property_cursor_commit,
    resolve_source_secret,
    set_status,
)
from app import (  # noqa: E402
    generic_source_registry,
    object_source_registry,
    salesforce_source_registry,
    sftp_source_registry,
    sql_source_registry,
)

pytestmark = pytest.mark.unit


def test_exception_types_are_shared_across_registries() -> None:
    shared = SourceFetchError
    for mod in (
        generic_source_registry,
        sql_source_registry,
        object_source_registry,
        sftp_source_registry,
        salesforce_source_registry,
    ):
        assert mod.SourceFetchError is shared
        assert mod.SourceConflictError is SourceConflictError
        assert issubclass(mod.SourceFetchError, ValueError)


def test_connection_conflict_error_is_shared() -> None:
    for mod in (generic_source_registry, sql_source_registry, object_source_registry):
        assert mod.ConnectionConflictError is ConnectionConflictError
        assert issubclass(mod.ConnectionConflictError, ValueError)


def test_row_helpers_reject_unknown_table_before_query() -> None:
    pool = MagicMock()
    pool.fetchrow = AsyncMock()
    pool.fetch = AsyncMock()
    pool.fetchval = AsyncMock()
    pool.execute = AsyncMock()
    calls = (
        get_row(pool, table="pg_user", columns="name", tenant_id="t1", name="orders"),
        list_rows(pool, table="pg_user", columns="name", tenant_id="t1"),
        delete_row(pool, table="pg_user", tenant_id="t1", name="orders"),
        set_status(pool, table="pg_user", columns="name", tenant_id="t1", name="orders", status="active"),
        is_registered(pool, table="pg_user", tenant_id="t1", name="orders"),
    )
    for call in calls:
        with pytest.raises(ValueError, match="unknown source table"):
            asyncio.run(call)
    pool.fetchrow.assert_not_awaited()
    pool.fetch.assert_not_awaited()
    pool.fetchval.assert_not_awaited()
    pool.execute.assert_not_awaited()


def test_get_row_reads_allowlisted_table() -> None:
    pool = MagicMock()
    pool.fetchrow = AsyncMock(return_value={"name": "orders"})
    row = asyncio.run(
        get_row(pool, table="sql_source", columns="tenant_id, name", tenant_id="t1", name="orders")
    )
    assert row == {"name": "orders"}
    sql, tenant_id, name = pool.fetchrow.await_args.args
    assert sql == "SELECT tenant_id, name FROM sql_source WHERE tenant_id = $1 AND name = $2"
    assert tenant_id == "t1"
    assert name == "orders"


def test_get_row_rejects_column_list_before_query() -> None:
    pool = MagicMock()
    pool.fetchrow = AsyncMock()
    with pytest.raises(ValueError, match="column list"):
        asyncio.run(get_row(pool, table="sql_source", columns="name; drop", tenant_id="t1", name="orders"))
    pool.fetchrow.assert_not_awaited()


def test_set_status_updates_then_rereads() -> None:
    pool = MagicMock()
    pool.execute = AsyncMock()
    pool.fetchrow = AsyncMock(return_value={"name": "orders", "status": "disabled"})
    row = asyncio.run(
        set_status(
            pool,
            table="object_source",
            columns="name, status",
            tenant_id="t1",
            name="orders",
            status="disabled",
        )
    )
    assert row == {"name": "orders", "status": "disabled"}
    update = pool.execute.await_args.args
    assert update[0] == "UPDATE object_source SET status = $1 WHERE tenant_id = $2 AND name = $3"
    assert update[1:] == ("disabled", "t1", "orders")
    assert "object_source" in pool.fetchrow.await_args.args[0]


def test_resolve_source_secret_maps_connector_safety_to_fetch_error(monkeypatch) -> None:
    def boom(ref, *, tenant_id):
        raise ConnectorSafetyError("tenant mismatch")

    monkeypatch.setattr(
        "app.source_registry_base.resolve_connector_secret",
        boom,
    )
    with pytest.raises(SourceFetchError, match="tenant mismatch"):
        resolve_source_secret("vault://x", tenant_id="t1")


def test_resolve_source_secret_passes_through(monkeypatch) -> None:
    monkeypatch.setattr(
        "app.source_registry_base.resolve_connector_secret",
        lambda ref, *, tenant_id: f"{tenant_id}:{ref}",
    )
    assert resolve_source_secret("vault://s", tenant_id="acme") == "acme:vault://s"


def test_assert_dataset_available_skips_own_table() -> None:
    pool = MagicMock()
    pool.fetchval = AsyncMock(return_value=None)

    asyncio.run(
        assert_dataset_available(
            pool,
            tenant_id="t1",
            name="orders",
            exclude_table="sql_source",
        )
    )

    assert pool.fetchval.await_count == 7
    peer_sql = [c.args[0] for c in pool.fetchval.await_args_list[1:]]
    assert all("FROM sql_source " not in q for q in peer_sql)
    assert any("generic_rest_source" in q for q in peer_sql)
    assert any("object_source" in q for q in peer_sql)


def test_assert_dataset_available_reserved() -> None:
    pool = MagicMock()
    pool.fetchval = AsyncMock()
    with pytest.raises(SourceConflictError, match="reserved"):
        asyncio.run(
            assert_dataset_available(
                pool,
                tenant_id="t1",
                name="system",
                reserved_dataset_names=frozenset({"system"}),
                exclude_table="sql_source",
            )
        )
    pool.fetchval.assert_not_awaited()


def test_assert_dataset_available_peer_conflict() -> None:
    pool = MagicMock()
    pool.fetchval = AsyncMock(side_effect=[None, "orders"])

    with pytest.raises(SourceConflictError, match="REST source"):
        asyncio.run(
            assert_dataset_available(
                pool,
                tenant_id="t1",
                name="orders",
                exclude_table="sql_source",
            )
        )


def _locking_pool(current):
    conn = MagicMock()
    conn.fetchrow = AsyncMock(return_value=current)
    conn.fetchval = AsyncMock(return_value=None if current is None else current.get("last_cursor_value"))
    conn.execute = AsyncMock()
    txn = MagicMock()
    txn.__aenter__ = AsyncMock(return_value=None)
    txn.__aexit__ = AsyncMock(return_value=None)
    conn.transaction = MagicMock(return_value=txn)
    acquire = MagicMock()
    acquire.__aenter__ = AsyncMock(return_value=conn)
    acquire.__aexit__ = AsyncMock(return_value=None)
    pool = MagicMock()
    pool.acquire = MagicMock(return_value=acquire)
    return pool, conn


def test_make_property_cursor_commit() -> None:
    pool, conn = _locking_pool({"last_cursor_value": None, "cursor_boundary_keys": None})
    commit = make_property_cursor_commit(
        pool,
        table="sql_source",
        tenant_id="t1",
        name="orders",
        cursor="2024-01-01",
        boundary_keys='["a"]',
    )
    asyncio.run(commit())
    conn.execute.assert_awaited_once()
    sql, cursor, boundary, tenant_id, name = conn.execute.await_args.args
    assert "sql_source" in sql
    assert "last_cursor_value" in sql
    assert cursor == "2024-01-01"
    assert boundary == '["a"]'
    assert tenant_id == "t1"
    assert name == "orders"


def test_file_cursor_with_more_mtime_digits_still_moves_forward() -> None:
    from app.file_cursor import encode_file_cursor

    older = encode_file_cursor(999, "a")
    newer = encode_file_cursor(1000, "b")
    pool, conn = _locking_pool({"last_cursor_value": older})
    commit = make_column_cursor_commit(
        pool,
        table="object_source",
        tenant_id="t1",
        name="files",
        column="last_synced_key",
        value=newer,
    )
    asyncio.run(commit())
    conn.execute.assert_awaited_once()


def test_property_cursor_does_not_move_backwards() -> None:
    pool, conn = _locking_pool({"last_cursor_value": "9", "cursor_boundary_keys": "[]"})
    commit = make_property_cursor_commit(
        pool, table="sql_source", tenant_id="t1", name="orders", cursor="8", boundary_keys="[]",
    )
    asyncio.run(commit())
    conn.execute.assert_not_awaited()


def test_make_column_cursor_commit_rejects_unknown_column() -> None:
    pool = MagicMock()
    with pytest.raises(ValueError, match="unknown cursor column"):
        make_column_cursor_commit(
            pool,
            table="object_source",
            tenant_id="t1",
            name="files",
            column="drop_me",
            value="x",
        )


def test_make_column_cursor_commit() -> None:
    pool, conn = _locking_pool(None)
    conn.fetchval = AsyncMock(return_value=None)
    commit = make_column_cursor_commit(
        pool,
        table="object_source",
        tenant_id="t1",
        name="files",
        column="last_synced_key",
        value="key/1",
    )
    asyncio.run(commit())
    sql, value, tenant_id, name = conn.execute.await_args.args
    assert "last_synced_key" in sql
    assert value == "key/1"
    assert tenant_id == "t1"
    assert name == "files"


def test_cursor_reset_clears_state_only_when_the_definition_changes() -> None:
    from app.source_registry_base import cursor_reset_assignments

    sql = cursor_reset_assignments("sql_source")
    assert sql.count("CASE WHEN") == 2
    assert "last_cursor_value = CASE WHEN" in sql and "cursor_boundary_keys = CASE WHEN" in sql
    assert (
        "(sql_source.connection_name, sql_source.table_name, sql_source.query, sql_source.cursor_property) "
        "IS NOT DISTINCT FROM (EXCLUDED.connection_name, EXCLUDED.table_name, EXCLUDED.query, EXCLUDED.cursor_property)"
    ) in sql
    assert "ELSE NULL END" in sql
    assert cursor_reset_assignments("object_source").startswith("last_synced_key = CASE WHEN")


@pytest.mark.parametrize(
    "registry, table",
    [
        ("generic_source_registry", "generic_rest_source"),
        ("sql_source_registry", "sql_source"),
        ("salesforce_source_registry", "salesforce_source"),
        ("object_source_registry", "object_source"),
        ("sftp_source_registry", "sftp_source"),
    ],
)
def test_every_source_upsert_resets_its_cursor(registry: str, table: str) -> None:
    import inspect
    import importlib

    from app.source_registry_base import CURSOR_DEFINITION

    source = inspect.getsource(importlib.import_module(f"app.{registry}").register_source)
    assert f'cursor_reset_assignments("{table}")' in source
    assert table in CURSOR_DEFINITION


def test_cursor_generation_changes_with_creation_or_definition() -> None:
    import datetime

    from app.source_registry_base import cursor_generation

    base = {
        "created_at": datetime.datetime(2026, 1, 1, tzinfo=datetime.timezone.utc),
        "connection_name": "c",
        "table_name": "orders",
        "query": None,
        "cursor_property": "id",
    }

    def generation(row):
        pool = MagicMock()
        pool.fetchrow = AsyncMock(return_value=row)
        return asyncio.run(cursor_generation(pool, table="sql_source", tenant_id="t1", name="orders"))

    first = generation(base)
    assert first == generation(dict(base))
    assert first != generation({**base, "created_at": datetime.datetime(2026, 2, 1, tzinfo=datetime.timezone.utc)})
    assert first != generation({**base, "cursor_property": "updated_at"})
    assert generation(None) is None


def test_sql_cursor_generation_changes_when_the_connection_is_repointed() -> None:
    import datetime

    from app.source_registry_base import cursor_generation

    base = {
        "created_at": datetime.datetime(2026, 1, 1, tzinfo=datetime.timezone.utc),
        "connection_name": "c",
        "table_name": "orders",
        "query": None,
        "cursor_property": "id",
        "upstream_dialect": "postgres",
        "upstream_host": "db.example.com",
        "upstream_port": 5432,
        "upstream_database": "sales",
    }
    seen: list[str] = []

    def generation(row):
        pool = MagicMock()

        async def fetchrow(sql, *args):
            seen.append(sql)
            return row

        pool.fetchrow = fetchrow
        return asyncio.run(cursor_generation(pool, table="sql_source", tenant_id="t1", name="orders"))

    first = generation(base)
    assert "LEFT JOIN sql_connection c" in seen[0]
    assert first == generation(dict(base))
    assert first != generation({**base, "upstream_dialect": "redshift", "upstream_host": "c.x.eu-west-1.redshift.amazonaws.com"})
    assert first != generation({**base, "upstream_database": "other"})
