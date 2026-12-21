"""A pipeline run reads, transforms and records everything under the pipeline's own tenant."""

from __future__ import annotations

import asyncio
import decimal
import importlib
import json
import os
import sys
from pathlib import Path
from unittest.mock import patch

import pytest

os.environ.setdefault("HOLON_TENANT_ID", "acme")
os.environ.setdefault("HOLON_WORKSPACE_ID", "main")
os.environ.setdefault("HOLON_JWT_SECRET", "unit-test-secret")
os.environ.setdefault("HOLON_DB_URL", "postgresql://holon:holon@localhost:5432/holon_connectivity")
os.environ.setdefault("HOLON_KNOWLEDGE_URL", "http://localhost:8003")
os.environ.setdefault("HOLON_KAFKA_BOOTSTRAP", "localhost:9092")
os.environ.setdefault("HOLON_SPICEDB_URL", "http://localhost:8443")
os.environ.setdefault("HOLON_SPICEDB_PRESHARED_KEY", "change-me")
os.environ.setdefault("HOLON_OPA_URL", "http://localhost:8181")
os.environ.setdefault("HOLON_ICEBERG_CATALOG_URI", "http://localhost:8181")
os.environ.setdefault("HOLON_ICEBERG_WAREHOUSE", "s3://holon-warehouse/")
os.environ.setdefault("HOLON_S3_ENDPOINT", "http://localhost:9000")
os.environ.setdefault("AWS_ACCESS_KEY_ID", "holon")
os.environ.setdefault("AWS_SECRET_ACCESS_KEY", "holon")
os.environ.setdefault("AWS_REGION", "us-east-1")

ROOT = Path(__file__).resolve().parents[3]
_STUBBED_ELSEWHERE = ("app", "holon_common", "pyarrow", "pyiceberg", "asyncpg", "prometheus_client", "httpx")
_CONFIG = dict(catalog_uri="x", warehouse="x", s3_endpoint="x", access_key="x", secret_key="x", region="x")

pytestmark = pytest.mark.unit

mods: dict = {}


def _is_stubbable(name: str) -> bool:
    return name.split(".")[0] in _STUBBED_ELSEWHERE


@pytest.fixture(autouse=True)
def real_modules():
    saved = {name: module for name, module in sys.modules.items() if _is_stubbable(name)}
    for name in saved:
        del sys.modules[name]
    try:
        with patch.object(sys, "path", [str(ROOT / "services" / "connectivity"), str(ROOT / "libs"), *sys.path]):
            for name in ("holon_common", "app.iceberg_reader", "app.iceberg_writer", "app.ingest_sync", "app.ingest_pipeline", "httpx"):
                mods[name] = importlib.import_module(name)
            yield
    finally:
        for name in [name for name in sys.modules if _is_stubbable(name)]:
            del sys.modules[name]
        sys.modules.update(saved)


class _Conn:
    def __init__(self, pool: "_Pool") -> None:
        self._pool = pool

    async def __aenter__(self):
        return self

    async def __aexit__(self, *exc) -> bool:
        return False

    def transaction(self):
        return self

    async def execute(self, sql: str, *args):
        self._pool.sync_runs.append(args)


class _Pool:
    def __init__(self) -> None:
        self.sync_runs: list[tuple] = []
        self.lineage_queries: list[tuple] = []

    def acquire(self):
        return _Conn(self)

    async def fetchrow(self, sql: str, *args):
        self.lineage_queries.append(args)
        return {"dataset_version_urn": "hl:globex:sales:dataset-version:7"}


@pytest.fixture
def run(tmp_path, monkeypatch):
    from pyiceberg.catalog.sql import SqlCatalog

    catalog = SqlCatalog("test", uri=f"sqlite:///{tmp_path}/catalog.db", warehouse=f"file://{tmp_path}")
    reader, writer = mods["app.iceberg_reader"], mods["app.iceberg_writer"]
    ingest_pipeline, ingest_sync, httpx = mods["app.ingest_pipeline"], mods["app.ingest_sync"], mods["httpx"]
    monkeypatch.setattr(reader, "_load_catalog", lambda *args: catalog)
    monkeypatch.setattr(writer, "_load_catalog", lambda *args: catalog)
    monkeypatch.setattr(ingest_pipeline, "ICEBERG_CONFIG", _CONFIG)
    monkeypatch.setattr(ingest_pipeline, "PIPELINE_BATCH_ROWS", 2)

    source = writer.SnapshotWriter("events", tenant_id="globex", **_CONFIG)
    source.add([{"id": i, "amount": decimal.Decimal(f"1234567890123.{i:02d}")} for i in range(5)])
    source.commit()

    pool = _Pool()
    monkeypatch.setattr(ingest_pipeline.deps, "pool", pool)
    events: list = []

    async def enqueue(conn, event):
        events.append(event)

    monkeypatch.setattr(ingest_sync.outbox, "enqueue", enqueue)

    async def get_pipeline(_pool, tenant_id, name):
        assert tenant_id == "globex"
        return {
            "name": name,
            "workspace_id": "sales",
            "steps": [{"step_name": "s1", "input_dataset": "events", "function_name": "f", "output_dataset": "clean"}],
        }

    async def record_run(_pool, **kwargs):
        return kwargs

    monkeypatch.setattr(ingest_pipeline.pipeline, "get_pipeline", get_pipeline)
    monkeypatch.setattr(ingest_pipeline.pipeline, "record_run", record_run)

    tokens: list = []
    monkeypatch.setattr(ingest_pipeline, "issue_token", lambda principal, *a, **k: tokens.append(principal) or "t")
    posted: list[list[dict]] = []

    def handler(request):
        rows = json.loads(request.content)["rows"]
        posted.append(rows)
        return httpx.Response(200, json={"rows": [{**row, "ok": True} for row in rows]})

    real_client = httpx.AsyncClient
    monkeypatch.setattr(
        ingest_pipeline.httpx, "AsyncClient",
        lambda **kwargs: real_client(transport=httpx.MockTransport(handler), **kwargs),
    )
    actor = mods["holon_common"].EventActor(type="user", urn="hl:globex:global:user:u", on_behalf_of=None)
    result = asyncio.run(ingest_pipeline._run_pipeline("p", actor=actor, tenant_id="globex"))
    return dict(result=result, pool=pool, events=events, tokens=tokens, posted=posted, catalog=catalog)


def test_pipeline_records_the_run_under_its_own_tenant_and_workspace(run) -> None:
    (sync_run,) = run["pool"].sync_runs
    assert sync_run[0] == "globex"
    assert sync_run[1] == "hl:globex:global:connector:pipeline-transform"
    assert sync_run[2] == "hl:globex:sales:dataset:clean"
    (event,) = run["events"]
    assert (event.tenant_id, event.workspace_id) == ("globex", "sales")
    assert event.payload["source_dataset_version_urn"] == "hl:globex:sales:dataset-version:7"
    assert run["pool"].lineage_queries == [("globex", ":dataset:events")]


def test_function_token_is_minted_for_the_pipeline_tenant(run) -> None:
    assert run["tokens"]
    assert {(p.tenant_id, p.urn) for p in run["tokens"]} == {
        ("globex", "hl:globex:global:service-account:connectivity-pipeline-runner")
    }


def test_rows_are_sent_in_batches_with_exact_decimals(run) -> None:
    assert [len(batch) for batch in run["posted"]] == [2, 2, 1]
    amounts = sorted(row["amount"] for batch in run["posted"] for row in batch)
    assert amounts[0] == "1234567890123.00"
    table = run["catalog"].load_table(("raw", "globex__clean"))
    assert len(table.scan().to_arrow()) == 5
    assert run["result"]["status"] == "succeeded"
