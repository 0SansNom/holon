from __future__ import annotations

import asyncio
import json
import sys
import types
from pathlib import Path
from unittest.mock import AsyncMock, MagicMock, patch

import pytest

REPO = Path(__file__).resolve().parents[3]
sys.path.insert(0, str(REPO / "libs"))
sys.path.insert(0, str(REPO / "services" / "knowledge"))

if "regex" not in sys.modules:
    import re as _re

    _regex_stub = types.ModuleType("regex")
    _regex_stub.compile = _re.compile  # type: ignore[attr-defined]
    _regex_stub.error = _re.error  # type: ignore[attr-defined]
    sys.modules["regex"] = _regex_stub

if "duckdb" not in sys.modules:
    sys.modules["duckdb"] = MagicMock()

if "pyiceberg" not in sys.modules:
    _pi = types.ModuleType("pyiceberg")
    _pi.__path__ = []  # type: ignore[attr-defined]
    _cat = types.ModuleType("pyiceberg.catalog")
    _cat.load_catalog = MagicMock()  # type: ignore[attr-defined]
    _exc = types.ModuleType("pyiceberg.exceptions")
    _exc.NoSuchTableError = type("NoSuchTableError", (Exception,), {})  # type: ignore[attr-defined]
    _expr = types.ModuleType("pyiceberg.expressions")
    _expr.EqualTo = MagicMock()  # type: ignore[attr-defined]
    sys.modules["pyiceberg"] = _pi
    sys.modules["pyiceberg.catalog"] = _cat
    sys.modules["pyiceberg.exceptions"] = _exc
    sys.modules["pyiceberg.expressions"] = _expr

from app import catalog, catalog_reindex, search_query, writeback_targets  # noqa: E402
from app.ontology import authz_seed, markings  # noqa: E402


@pytest.mark.unit
def test_search_query_escapes_lucene_field_targeting_for_leading_wildcards() -> None:
    clause = search_query._text_query_clause(
        "restricted_text:secret /regex/ [a TO b] *foo?",
        fields=["text"],
        allow_leading_wildcards=True,
    )
    q = clause["query_string"]["query"]
    assert "restricted_text\\:secret" in q
    assert "\\/regex\\/" in q
    assert "\\[a TO b\\]" in q
    assert "*foo?" in q


@pytest.mark.unit
def test_writeback_dataset_validation_and_url_quoting() -> None:
    assert writeback_targets.validate_writeback_dataset("customers_v1") == "customers_v1"
    for bad in ("../admin/quiesce", "a/b", "a?x=1", "a#frag", "a..b", "a b"):
        with pytest.raises(ValueError):
            writeback_targets.validate_writeback_dataset(bad)


@pytest.mark.unit
def test_latest_dataset_version_urn_filters_by_tenant_id() -> None:
    pool = MagicMock()
    pool.fetchrow = AsyncMock(return_value={"urn": "dv-1"})
    out = asyncio.run(catalog.latest_dataset_version_urn(pool, "ds-1", tenant_id="beta"))
    assert out == "dv-1"
    sql, *args = pool.fetchrow.await_args.args
    assert "tenant_id = $1" in sql
    assert args == ["beta", "ds-1"]


@pytest.mark.unit
def test_authz_seed_all_includes_global_parent_for_multi_workspace_tenant() -> None:
    pairs = {("beta", "east"), ("beta", "west")}
    seen: list[tuple[str, str, str]] = []

    async def fake_seed(_client, tenant, workspace, _pool, *, global_parent_workspace):
        seen.append((tenant, workspace, global_parent_workspace))

    with (
        patch.object(authz_seed, "discover_seed_pairs", new_callable=AsyncMock, return_value=pairs),
        patch.object(authz_seed, "ensure_authz_seeded", side_effect=fake_seed),
    ):
        asyncio.run(authz_seed.ensure_authz_seeded_all(MagicMock(), MagicMock(), "acme", "main"))

    assert ("beta", "main", "main") in seen


@pytest.mark.unit
def test_set_instance_markings_authorizes_existing_markings_before_replace() -> None:
    tx = MagicMock()
    tx.__aenter__ = AsyncMock(return_value=None)
    tx.__aexit__ = AsyncMock(return_value=False)
    conn = MagicMock()
    conn.transaction.return_value = tx
    conn.fetchrow = AsyncMock(return_value={"markings": json.dumps(["restricted-hr"])})
    conn.execute = AsyncMock()
    acq = MagicMock()
    acq.__aenter__ = AsyncMock(return_value=conn)
    acq.__aexit__ = AsyncMock(return_value=False)
    pool = MagicMock()
    pool.acquire.return_value = acq

    checked: list[list[str]] = []

    async def deny_current(current: list[str]) -> None:
        checked.append(current)
        raise PermissionError("missing marking")

    with (
        patch.object(markings, "_validate_markings", new_callable=AsyncMock),
        pytest.raises(PermissionError),
    ):
        asyncio.run(
            markings.set_instance_markings(
                pool,
                object_type_urn="hl:acme:main:object-type:Employee",
                tenant_id="acme",
                instance_id="e1",
                markings=[],
                authorize_current=deny_current,
            )
        )
    assert checked == [["restricted-hr"]]
    conn.execute.assert_not_awaited()


@pytest.mark.unit
def test_drain_instance_reindex_queue_releases_tx_before_reindex_and_requeues_failures() -> None:
    events: list[str] = []

    class _Tx:
        async def __aenter__(self):
            events.append("tx_enter")
            return self

        async def __aexit__(self, *_):
            events.append("tx_exit")
            return False

    class _Conn:
        def transaction(self):
            return _Tx()

        async def fetch(self, sql, limit):
            assert "DELETE FROM search_reindex_queue" in sql
            return [{"tenant_id": "acme", "object_type": "Customer", "instance_id": "1", "queued_at": "t1"}]

        async def executemany(self, sql, args):
            events.append(f"requeue:{len(args)}")

    class _Acq:
        async def __aenter__(self):
            return _Conn()

        async def __aexit__(self, *_):
            return False

    pool = MagicMock()
    pool.acquire.return_value = _Acq()

    async def fake_reindex(*args, **kwargs):
        events.append("reindex")
        raise RuntimeError("opensearch down")

    with patch.object(catalog_reindex, "reindex_instances", side_effect=fake_reindex):
        count = asyncio.run(catalog_reindex.drain_instance_reindex_queue(pool, "http://os", "pw"))

    assert count == 1
    assert events == ["tx_enter", "tx_exit", "reindex", "requeue:1"]
