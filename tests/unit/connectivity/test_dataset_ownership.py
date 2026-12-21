"""One writer per (tenant, dataset): streams, pipelines and re-enabled sources are checked too."""

from __future__ import annotations

import asyncio
import os
import sys
from pathlib import Path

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
sys.path.insert(0, str(ROOT / "libs"))
sys.path.insert(0, str(ROOT / "services" / "connectivity"))

from holon_common import HolonError  # noqa: E402

from app import kafka_stream_registry, pipeline, source_registry_base  # noqa: E402
from app.routers import pipelines as pipeline_routes  # noqa: E402
from app.routers.sources import _shared  # noqa: E402

pytestmark = pytest.mark.unit


class _Pool:
    """Answers ownership lookups from a {sql fragment: owner} map."""

    def __init__(self, owners: dict[str, str], row: dict | None = None) -> None:
        self.owners = owners
        self.row = row
        self.executed: list[tuple] = []
        self.fetchval_args: list[tuple] = []

    async def fetchval(self, sql: str, *args):
        self.fetchval_args.append((sql, args))
        for fragment, owner in self.owners.items():
            if fragment in sql:
                return owner
        return None

    async def fetchrow(self, sql: str, *args):
        return self.row

    async def execute(self, sql: str, *args):
        self.executed.append((sql, args))


def _register_stream(pool) -> None:
    asyncio.run(
        kafka_stream_registry.register_source(
            pool,
            tenant_id="acme",
            name="orders-stream",
            topic="acme.orders",
            key_field="id",
            dataset_name="orders",
            batch_interval_seconds=5,
            created_by_urn="hl:acme:global:user:u",
        )
    )


def test_stream_cannot_claim_a_dataset_owned_by_a_source() -> None:
    pool = _Pool({"FROM sql_source": "orders"})
    with pytest.raises(kafka_stream_registry.KafkaStreamConflictError, match="SQL source"):
        _register_stream(pool)
    assert pool.executed == []


def test_stream_cannot_claim_a_dataset_written_by_a_pipeline() -> None:
    pool = _Pool({"pipeline_definition": "enrich"})
    with pytest.raises(kafka_stream_registry.KafkaStreamConflictError, match="pipeline 'enrich'"):
        _register_stream(pool)


def test_stream_re_register_excludes_itself() -> None:
    pool = _Pool({})
    _register_stream(pool)
    stream_check = next(args for sql, args in pool.fetchval_args if "kafka_stream_source" in sql)
    assert stream_check == ("acme", "orders", "orders-stream")


def test_enabling_a_stream_rechecks_its_dataset() -> None:
    pool = _Pool({"FROM object_source": "orders"}, row={"name": "orders-stream", "dataset_name": "orders"})
    with pytest.raises(kafka_stream_registry.KafkaStreamConflictError):
        asyncio.run(kafka_stream_registry.set_status(pool, "acme", "orders-stream", "active"))
    assert pool.executed == []


def test_pipeline_output_cannot_overwrite_a_source_dataset() -> None:
    pool = _Pool({"FROM sql_source": "orders"})
    steps = [{"step_name": "s", "input_dataset": "raw_orders", "function_name": "f", "output_dataset": "orders"}]
    with pytest.raises(source_registry_base.SourceConflictError, match="SQL source"):
        asyncio.run(pipeline.create_pipeline(pool, tenant_id="acme", name="p", workspace_id="w2", steps=steps))
    assert pool.executed == []


def test_pipeline_output_cannot_overwrite_a_stream_dataset() -> None:
    pool = _Pool({"kafka_stream_source": "orders-stream"})
    steps = [{"step_name": "s", "input_dataset": "raw_orders", "function_name": "f", "output_dataset": "orders"}]
    with pytest.raises(source_registry_base.SourceConflictError, match="Kafka stream"):
        asyncio.run(pipeline.create_pipeline(pool, tenant_id="acme", name="p", workspace_id="w2", steps=steps))


def test_re_enabling_a_source_rechecks_the_dataset_name() -> None:
    pool = _Pool({"FROM sql_source": "orders"})
    with pytest.raises(source_registry_base.SourceConflictError, match="SQL source"):
        asyncio.run(
            source_registry_base.set_source_status_row(
                pool, table="generic_rest_source", public_columns="name", tenant_id="acme", name="orders", status="active"
            )
        )
    assert pool.executed == []


def test_disabling_a_source_skips_the_check() -> None:
    pool = _Pool({"FROM sql_source": "orders"}, row={"name": "orders"})
    asyncio.run(
        source_registry_base.set_source_status_row(
            pool, table="generic_rest_source", public_columns="name", tenant_id="acme", name="orders", status="disabled"
        )
    )
    assert len(pool.executed) == 1


class _Principal:
    tenant_id = "acme"
    urn = "hl:acme:global:user:u"


def test_enable_route_maps_the_conflict_to_409(monkeypatch) -> None:
    class _Registry:
        async def get_source(self, pool, tenant_id, name):
            return {"name": name, "workspace_id": "main"}

        async def set_source_status(self, pool, tenant_id, name, status):
            raise source_registry_base.SourceConflictError("taken")

    async def allow(*args, **kwargs):
        return None

    monkeypatch.setattr(_shared, "_authorize_source", allow)
    with pytest.raises(HolonError) as caught:
        asyncio.run(_shared._set_source_status(_Registry(), _Principal(), "orders", "active"))
    assert caught.value.error_name == "SourceConflict"


def test_pipeline_inputs_need_read_on_their_owner(monkeypatch) -> None:
    checks: list[tuple] = []

    async def resolve(pool, tenant_id, dataset):
        if dataset == "orders":
            return object(), {"name": "orders", "workspace_id": "w2"}
        return None

    async def producer(pool, tenant_id, dataset, *, exclude=None):
        return {"name": "upstream", "workspace_id": "w3"} if dataset == "derived" else None

    async def authorize_source(principal, permission, *, name, workspace_id=None):
        checks.append(("source", permission, name, workspace_id))

    async def authorize_pipeline(principal, permission, *, name, workspace_id=None):
        checks.append(("pipeline", permission, name, workspace_id))

    async def authorize_workspace(principal, permission, *, workspace_id=None):
        checks.append(("workspace", permission, workspace_id))

    monkeypatch.setattr(pipeline_routes.source_kinds, "resolve_registered_source", resolve)
    monkeypatch.setattr(pipeline_routes.pipeline, "find_output_producer", producer)
    monkeypatch.setattr(pipeline_routes, "_authorize_source", authorize_source)
    monkeypatch.setattr(pipeline_routes, "_authorize_pipeline", authorize_pipeline)
    monkeypatch.setattr(pipeline_routes, "_authorize_workspace", authorize_workspace)
    steps = [
        {"input_dataset": "orders", "output_dataset": "a"},
        {"input_dataset": "a", "output_dataset": "b"},
        {"input_dataset": "derived", "output_dataset": "c"},
        {"input_dataset": "stream_ds", "output_dataset": "d"},
    ]

    asyncio.run(pipeline_routes._authorize_inputs(_Principal(), "p", steps))

    assert checks == [
        ("source", "read", "orders", "w2"),
        ("pipeline", "read", "upstream", "w3"),
        ("workspace", "read", None),
    ]


def test_input_read_denied_stops_the_pipeline(monkeypatch) -> None:
    async def resolve(pool, tenant_id, dataset):
        return object(), {"name": dataset, "workspace_id": "w2"}

    async def deny(*args, **kwargs):
        raise HolonError.forbidden("PermissionDenied", "no")

    monkeypatch.setattr(pipeline_routes.source_kinds, "resolve_registered_source", resolve)
    monkeypatch.setattr(pipeline_routes, "_authorize_source", deny)
    with pytest.raises(HolonError) as caught:
        asyncio.run(pipeline_routes._authorize_inputs(_Principal(), "p", [{"input_dataset": "x", "output_dataset": "y"}]))
    assert caught.value.error_name == "PermissionDenied"
