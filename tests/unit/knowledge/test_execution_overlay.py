"""`/execute` lays Knowledge's state over the pinned snapshot before computing."""

from __future__ import annotations

import importlib
import os
import sys
from pathlib import Path
from unittest.mock import patch

import pyarrow as pa
import pytest

os.environ.setdefault("HOLON_TENANT_ID", "acme")
os.environ.setdefault("HOLON_WORKSPACE_ID", "main")
os.environ.setdefault("HOLON_JWT_SECRET", "unit-test-jwt-secret-must-be-long")
os.environ.setdefault("HOLON_ICEBERG_CATALOG_URI", "http://localhost:8181")
os.environ.setdefault("HOLON_ICEBERG_WAREHOUSE", "s3://warehouse")
os.environ.setdefault("HOLON_S3_ENDPOINT", "http://localhost:9000")
os.environ.setdefault("AWS_ACCESS_KEY_ID", "test")
os.environ.setdefault("AWS_SECRET_ACCESS_KEY", "test")
os.environ.setdefault("AWS_REGION", "us-east-1")

pytestmark = pytest.mark.unit

REPO_ROOT = Path(__file__).resolve().parents[3]
_STUBBED_ELSEWHERE = ("app", "holon_common", "pyiceberg", "asyncpg", "httpx", "prometheus_client", "duckdb")


def _is_stubbable(name: str) -> bool:
    return name.split(".")[0] in _STUBBED_ELSEWHERE


@pytest.fixture
def execution():
    saved = {name: module for name, module in sys.modules.items() if _is_stubbable(name)}
    for name in saved:
        del sys.modules[name]
    try:
        with patch.object(sys, "path", [str(REPO_ROOT / "services" / "knowledge"), str(REPO_ROOT / "libs"), *sys.path]):
            importlib.import_module("app.core")
            yield importlib.import_module("app.execution")
    finally:
        for name in [name for name in sys.modules if _is_stubbable(name)]:
            del sys.modules[name]
        sys.modules.update(saved)


def _table() -> pa.Table:
    return pa.table({
        "customer_number": pa.array([1, 2, 3, 4], pa.int64()),
        "status": pa.array(["open", "open", "closed", "open"]),
        "amount": pa.array([10.0, 20.0, 30.0, 40.0]),
    })


def test_overlay_removes_hidden_applies_edits_and_adds_created(execution) -> None:
    overlay = {
        "object_type": "Customer",
        "pk": "customer_number",
        "exclude": ["2"],
        "blocked": ["2"],
        "edits": {"3": {"status": "open"}},
        "extra": [{"__primaryKey": "9", "customer_number": 9, "status": "open", "amount": 1.0}],
    }
    rows = execution._apply_overlay(_table(), overlay).to_pylist()
    by_id = {row["customer_number"]: row for row in rows}
    assert sorted(by_id) == [1, 3, 4, 9]
    assert by_id[3]["status"] == "open"
    assert by_id[9]["amount"] == 1.0


def test_empty_overlay_leaves_the_snapshot_alone(execution) -> None:
    table = _table()
    assert execution._apply_overlay(table, None) is table
    same = execution._apply_overlay(table, {"pk": "customer_number", "exclude": [], "edits": {}, "extra": []})
    assert same.num_rows == 4


def test_overlay_needs_the_primary_key_column(execution) -> None:
    with pytest.raises(ValueError, match="primary key column"):
        execution._apply_overlay(_table(), {"pk": "missing", "exclude": [], "edits": {}, "extra": []})


def test_edit_that_does_not_fit_the_schema_is_a_plan_error(execution) -> None:
    overlay = {"pk": "customer_number", "exclude": [], "edits": {"1": {"amount": "lots"}}, "extra": []}
    with pytest.raises(ValueError, match="does not fit"):
        execution._apply_overlay(_table(), overlay)


def test_link_overlay_removes_and_adds_pairs(execution) -> None:
    bridge = pa.table({"src": pa.array([1, 1, 2], pa.int64()), "tgt": pa.array([10, 11, 10], pa.int64())})
    links = {"src": "src", "tgt": "tgt", "remove": [["1", "11"]], "add": [["3", "12"]]}
    pairs = sorted((r["src"], r["tgt"]) for r in execution._apply_link_overlay(bridge, links).to_pylist())
    assert pairs == [(1, 10), (2, 10), (3, 12)]
    assert execution._apply_link_overlay(bridge, None) is bridge


def test_adapter_rows_go_through_the_same_overlay(execution, monkeypatch) -> None:
    import asyncio

    async def get_instances(pool, object_type, tenant_id, ids):
        assert ids == ["3"]
        return [{"__primaryKey": "3", "customer_number": 3, "status": "closed", "materializedAt": "t"}]

    monkeypatch.setattr(execution.serving_store, "get_instances", get_instances)
    overlay = {
        "pk": "customer_number",
        "exclude": ["2"],
        "edits": {"3": {"status": "open"}},
        "extra": [{"__primaryKey": "9", "customer_number": 9, "status": "open"}],
    }
    adapter_rows = [
        {"customer_number": 1, "status": "open"},
        {"customer_number": 2, "status": "open"},
        {"customer_number": 4, "status": "open"},
    ]
    rows = asyncio.run(
        execution._overlay_adapter_rows(None, "acme", "Customer", overlay, "status", "open", adapter_rows)
    )
    assert sorted(r["customer_number"] for r in rows) == [1, 3, 4, 9]
    assert all("materializedAt" not in r for r in rows)


def test_replay_compares_rows_regardless_of_order(execution) -> None:
    rows = [{"id": 1, "v": "a"}, {"id": 2, "v": "b"}]
    assert execution._same_result(rows, list(reversed(rows)))
    assert not execution._same_result(rows, rows[:1])
    assert execution._same_result({"count": 2}, {"count": 2})


def test_the_engine_version_follows_the_result_code_not_its_comments(execution, monkeypatch, tmp_path) -> None:
    import shutil

    for name in ("execution.py", "resolver.py"):
        shutil.copy(Path(execution.__file__).parent / name, tmp_path / name)
    monkeypatch.setattr(execution, "__file__", str(tmp_path / "execution.py"))

    def version() -> str:
        execution.engine_version.cache_clear()
        return execution.engine_version()

    original = version()
    source = (tmp_path / "execution.py").read_text()
    commented = source.replace(
        '    return con.execute(f"SELECT * FROM t WHERE {src} = ? ORDER BY ALL"',
        '    # a comment does not change a result\n    return con.execute(f"SELECT * FROM t WHERE {src} = ? ORDER BY ALL"',
    )
    assert commented != source
    (tmp_path / "execution.py").write_text(commented)
    assert version() == original

    (tmp_path / "execution.py").write_text(source.replace("? ORDER BY ALL", "?"))
    changed = version()
    assert changed != original

    hashed = execution._compute_plan_hash(object_type_urn="u", operation="filter")
    (tmp_path / "execution.py").write_text(source)
    version()
    assert execution._compute_plan_hash(object_type_urn="u", operation="filter") != hashed

    (tmp_path / "execution.py").write_text(source.replace("def _scan(", "def _scan_renamed("))
    with pytest.raises(RuntimeError, match="_scan"):
        version()
    execution.engine_version.cache_clear()
