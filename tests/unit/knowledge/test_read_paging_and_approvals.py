"""Read paths: masking of unmapped columns, string instance ids, paged
links and graph, streamed export, the untruncated sort key, and approvals
of interface Actions."""

from __future__ import annotations

import asyncio
import importlib
import json
import os
import sys
import types
from pathlib import Path
from unittest.mock import AsyncMock, MagicMock, patch

import pytest

os.environ.setdefault("HOLON_TENANT_ID", "acme")
os.environ.setdefault("HOLON_WORKSPACE_ID", "main")
os.environ.setdefault("HOLON_JWT_SECRET", "unit-test-jwt-secret-must-be-long")
os.environ.setdefault("HOLON_DB_URL", "postgresql://holon:holon@localhost:5432/holon_knowledge")
os.environ.setdefault("HOLON_IDENTITY_URL", "http://localhost:8001")
os.environ.setdefault("HOLON_KAFKA_BOOTSTRAP", "localhost:9092")
os.environ.setdefault("HOLON_OPENSEARCH_URL", "http://localhost:9200")
os.environ.setdefault("HOLON_OPENSEARCH_PASSWORD", "admin")
os.environ.setdefault("HOLON_SPICEDB_URL", "http://localhost:8443")
os.environ.setdefault("HOLON_SPICEDB_PRESHARED_KEY", "change-me")
os.environ.setdefault("HOLON_OPA_URL", "http://localhost:8181")
os.environ.setdefault("HOLON_ICEBERG_CATALOG_URI", "http://localhost:8181")
os.environ.setdefault("HOLON_ICEBERG_WAREHOUSE", "s3://warehouse")
os.environ.setdefault("HOLON_S3_ENDPOINT", "http://localhost:9000")
os.environ.setdefault("AWS_ACCESS_KEY_ID", "test")
os.environ.setdefault("AWS_SECRET_ACCESS_KEY", "test")
os.environ.setdefault("AWS_REGION", "us-east-1")

pytestmark = pytest.mark.unit

REPO_ROOT = Path(__file__).resolve().parents[3]
_STUBBED_ELSEWHERE = ("app", "holon_common", "pyiceberg", "asyncpg", "httpx", "prometheus_client")


def _is_stubbable(name: str) -> bool:
    return name.split(".")[0] in _STUBBED_ELSEWHERE


@pytest.fixture
def kn():
    saved = {name: module for name, module in sys.modules.items() if _is_stubbable(name)}
    for name in saved:
        del sys.modules[name]
    sys.modules.setdefault("duckdb", types.ModuleType("duckdb"))
    try:
        with patch.object(sys, "path", [str(REPO_ROOT / "services" / "knowledge"), str(REPO_ROOT / "libs"), *sys.path]):
            yield types.SimpleNamespace(
                core=importlib.import_module("app.core"),
                masking=importlib.import_module("app.masking"),
                reads=importlib.import_module("app.reads"),
                serving_store=importlib.import_module("app.serving_store"),
                policy=importlib.import_module("app.policy"),
                object_reads=importlib.import_module("app.routers.objects.object_reads"),
                actions_router=importlib.import_module("app.routers.actions"),
            )
    finally:
        for name in [name for name in sys.modules if _is_stubbable(name)]:
            del sys.modules[name]
        sys.modules.update(saved)


def _principal(tenant_id: str = "acme"):
    principal = MagicMock()
    principal.tenant_id = tenant_id
    principal.urn = "hl:acme:global:user:jdoe"
    return principal


def test_an_unmapped_classified_column_is_masked(kn, monkeypatch) -> None:
    monkeypatch.setattr(kn.policy, "hidden_levels", AsyncMock(return_value={"confidential"}))
    monkeypatch.setattr(kn.masking.ontology, "get_property_classifications", AsyncMock(return_value={"name": "internal"}))
    monkeypatch.setattr(
        kn.masking.ontology,
        "get_object_type",
        AsyncMock(return_value={
            "property_mapping": {"id": "id", "name": "name"},
            "column_classification": {"salary": "confidential", "name": "confidential", "region": "internal"},
        }),
    )
    rows = [{"id": 1, "name": "Ada", "salary": 100, "region": "EU"}]
    masked = asyncio.run(kn.masking._mask_confidential_properties("urn:ot", _principal(), rows))
    assert masked == [{"id": 1, "name": "Ada", "salary": None, "region": "EU", "_maskedFields": ["salary"]}]

    joined = asyncio.run(
        kn.masking._mask_confidential_properties("urn:ot", _principal(), [{"s_salary": 5}], key_prefix="s_")
    )
    assert joined[0]["s_salary"] is None

    monkeypatch.setattr(kn.masking.ontology, "get_object_type", AsyncMock(return_value=None))
    assert asyncio.run(kn.masking._mask_confidential_properties("urn:ot", _principal(), rows)) == rows


def test_the_sort_key_is_never_truncated(kn) -> None:
    sort_key = kn.serving_store._sort_key
    long_ids = ["1000000000000000000001", "1000000000000000000004", "1000000000000000000009"]
    assert len({sort_key(i) for i in long_ids}) == 3
    assert sort_key("7") == "7".rjust(40, "0") and sort_key("abc") == "abc"
    assert sort_key("9") < sort_key("10") < sort_key("1" + "0" * 39)
    sql = (REPO_ROOT / "services/knowledge/app/migrations/0025_instance_sort_key_untruncated.sql").read_text()
    assert "40 - length(instance_id)" in sql


def test_list_instances_pages_on_the_untruncated_key(kn) -> None:
    pool = MagicMock()
    pool.fetch = AsyncMock(return_value=[])
    asyncio.run(kn.serving_store.list_instances(pool, "Order", "acme", after_id="1000000000000000000003", limit=5))
    sql, *params = pool.fetch.call_args.args
    assert "instance_sort_key(oi.instance_id), oi.instance_id) >" in sql
    assert "ORDER BY instance_sort_key(oi.instance_id)" in sql and "oi.sort_key" not in sql
    assert params[2] == "1000000000000000000003".rjust(40, "0")


def _stub_handle(kn, monkeypatch, resolved: list):
    handle = {"urn": "hl:acme:main:object-type:Material", "fetch_fn": None, "id_kwarg": "id"}
    monkeypatch.setattr(kn.core, "_type_handle", AsyncMock(return_value=handle))
    monkeypatch.setattr(kn.core, "_authorize_object_type", AsyncMock())

    async def resolve_one(object_type, tenant_id, instance_id, *args, **kwargs):
        resolved.append(instance_id)
        return {"__primaryKey": instance_id}

    monkeypatch.setattr(kn.core, "_resolve_one", resolve_one)
    return handle


def test_path_ids_keep_their_leading_zeros(kn, monkeypatch) -> None:
    resolved: list = []
    _stub_handle(kn, monkeypatch, resolved)
    monkeypatch.setattr(kn.object_reads.ontology, "list_relation_types", AsyncMock(return_value=[]))
    monkeypatch.setattr(kn.object_reads, "list_instance_timeline", AsyncMock(return_value=[]))
    monkeypatch.setattr(kn.policy, "hidden_levels", AsyncMock(return_value=set()))

    graph = asyncio.run(kn.object_reads.get_object_graph("Material", "000000000000012345", principal=_principal()))
    asyncio.run(kn.object_reads.get_object_timeline("Material", "1_000", principal=_principal()))
    assert resolved == ["000000000000012345", "1_000"]
    assert graph["root"] == "Material:000000000000012345"

    captured: dict = {}

    async def mutate_link(**kwargs):
        captured.update(kwargs)
        return {}

    monkeypatch.setattr(kn.object_reads, "_mutate_link", mutate_link)
    asyncio.run(kn.object_reads.delete_object_link("Material", "1", "plants", principal=_principal(), target_id="000123"))
    assert captured["target_id"] == "000123"


def test_a_link_page_reads_only_that_page(kn, monkeypatch) -> None:
    resolved: list = []
    _stub_handle(kn, monkeypatch, resolved)
    relation = {"name": "orders", "cardinality": "one_to_many", "urn": "r"}
    monkeypatch.setattr(kn.object_reads.ontology, "list_relation_types", AsyncMock(return_value=[relation]))
    monkeypatch.setattr(kn.object_reads.ontology, "find_relation_by_link_name", lambda *a: relation)
    monkeypatch.setattr(kn.object_reads.ontology, "get_object_type_by_name", AsyncMock(return_value=None))
    calls: list[dict] = []

    async def neighbors(*args, **kwargs):
        calls.append(kwargs)
        return "Order", [{"__primaryKey": str(i), "_link_object": {"m": i}, "_link_object_type": "Mid"} for i in (4, 5, 6)], "toward_many"

    monkeypatch.setattr(kn.core, "_resolve_relation_neighbors", neighbors)
    cursor = kn.object_reads.page_from_resolved([{"__primaryKey": "3"}, {"__primaryKey": "x"}], page_size=1)["nextPageToken"]
    page = asyncio.run(kn.object_reads._read_object_link(
        "Customer", "1", "orders", _principal(), page_size=2, cursor=cursor,
    ))
    assert calls[0]["after_id"] == "3" and calls[0]["limit"] == 3
    assert [row["__primaryKey"] for row in page["data"]] == ["4", "5"]
    assert len(page["link_objects"]) == 2
    assert page["nextPageToken"] is not None


def test_the_graph_bounds_each_relation_read(kn, monkeypatch) -> None:
    monkeypatch.setattr(kn.object_reads, "MAX_NODES", 3)
    monkeypatch.setattr(kn.object_reads.ontology, "list_relation_types", AsyncMock(return_value=[{"name": "r"}, {"name": "s"}]))
    limits: list = []

    async def neighbors(relation, *args, limit=None, **kwargs):
        limits.append(limit)
        return "Order", [{"__primaryKey": str(i)} for i in range(limit)], "toward_many"

    monkeypatch.setattr(kn.core, "_resolve_relation_neighbors", neighbors)
    graph = asyncio.run(kn.object_reads._traverse_neighborhood("Customer", "1", {"__primaryKey": "1"}, 2, _principal()))
    assert limits == [3]
    assert graph["truncated"] is True and len(graph["nodes"]) == 3


def test_relation_neighbors_page_at_the_store(kn, monkeypatch) -> None:
    relation = {
        "source_object_type_urn": "hl:acme:main:object-type:Order",
        "target_object_type_urn": "hl:acme:main:object-type:Customer",
        "source_property": "customer",
    }
    monkeypatch.setattr(kn.reads.ontology, "get_object_type", AsyncMock(return_value={"property_mapping": {"customer": "cust_id"}}))
    monkeypatch.setattr(kn.core, "_type_handle", AsyncMock(return_value={"urn": "u", "fetch_fn": lambda **k: None, "id_kwarg": "id"}))
    monkeypatch.setattr(kn.reads, "_is_property_masked", AsyncMock(return_value=False))
    many = AsyncMock(return_value=[])
    monkeypatch.setattr(kn.reads, "_resolve_many", many)
    asyncio.run(kn.reads._resolve_relation_neighbors(
        relation, "Customer", "1", {}, _principal(), authorized_types={"Order"}, property_mapping_cache={},
        after_id="9", limit=51,
    ))
    assert many.call_args.kwargs["after_id"] == "9" and many.call_args.kwargs["limit"] == 51

    toward_one = asyncio.run(kn.reads._resolve_relation_neighbors(
        relation, "Order", "1", {"cust_id": 7}, _principal(), authorized_types={"Customer"}, property_mapping_cache={},
        after_id="7", limit=2,
    ))
    assert toward_one == ("Customer", [], "toward_one")


def test_neighbor_ids_are_read_one_page_at_a_time(kn, monkeypatch) -> None:
    assert kn.reads._ids_page(["10", "9", 9, "a"], after_id=None) == ["9", "10", "a"]
    assert kn.reads._ids_page(["10", "9", "a"], after_id="9") == ["10", "a"]
    asked: list[list] = []

    async def by_ids(object_type, tenant_id, ids, **kwargs):
        asked.append(list(ids))
        return [{"__primaryKey": i} for i in ids if i != "2"]

    monkeypatch.setattr(kn.reads, "_resolve_many_by_ids", by_ids)
    ids = [str(i) for i in range(1, 60)]
    rows = asyncio.run(kn.reads._resolve_ids_page("Order", "acme", ids, principal=_principal(), object_type_urn="u", limit=3))
    assert [r["__primaryKey"] for r in rows] == ["1", "3", "4"]
    assert asked == [ids[:16]]
    everything = asyncio.run(kn.reads._resolve_ids_page("Order", "acme", ids, principal=_principal(), object_type_urn="u", limit=None))
    assert len(everything) == 58


def test_the_json_export_is_streamed_in_keyset_batches(kn, monkeypatch) -> None:
    monkeypatch.setattr(kn.object_reads, "EXPORT_BATCH", 2)
    monkeypatch.setattr(kn.core, "_object_type_urn_for", AsyncMock(return_value="u"))
    monkeypatch.setattr(kn.core, "_authorize_object_type", AsyncMock())
    monkeypatch.setattr(kn.core, "_type_handle", AsyncMock(return_value={"urn": "u", "fetch_fn": None}))
    store = [{"__primaryKey": str(i), "name": f"n{i}"} for i in range(1, 6)]
    seen: list = []

    async def resolve_many(object_type, tenant_id, fetch_fn, *, principal, after_id=None, limit=None):
        seen.append((after_id, limit))
        start = 0 if after_id is None else next(i for i, r in enumerate(store) if r["__primaryKey"] == after_id) + 1
        return store[start:] if limit is None else store[start : start + limit]

    monkeypatch.setattr(kn.core, "_resolve_many", resolve_many)

    async def body() -> bytes:
        response = await kn.object_reads.export_objects("Customer", format="json", principal=_principal())
        return b"".join([chunk async for chunk in response.body_iterator])

    assert json.loads(asyncio.run(body())) == store
    assert seen == [(None, 2), ("2", 2), ("4", 2)]

    store[:] = []
    assert json.loads(asyncio.run(body())) == []

    store[:] = [{"__primaryKey": str(i)} for i in range(3)]
    monkeypatch.setattr(kn.object_reads, "MAX_PLUGIN_EXPORT_ROWS", 2)
    monkeypatch.setattr(
        kn.object_reads.export_format_registry, "find_active_format", AsyncMock(return_value=("x.y:Z", "text/csv"))
    )
    with pytest.raises(Exception) as refused:
        asyncio.run(kn.object_reads.export_objects("Customer", format="csv", principal=_principal()))
    assert getattr(refused.value, "error_name", None) == "ExportTooLarge"


def test_an_interface_action_approval_resolves_its_instance_type(kn, monkeypatch) -> None:
    router = kn.actions_router
    monkeypatch.setattr(router.actions, "_get_action_definition", AsyncMock(return_value={"target_object_type": None}))
    urn_for = AsyncMock(return_value="hl:acme:main:object-type:Order")
    monkeypatch.setattr(router.core, "_object_type_urn_for", urn_for)
    approval = {"id": 3, "tenant_id": "acme", "action_name": "Auditable.flag", "instance_urn": "hl:acme:main:instance:Order/42"}
    assert asyncio.run(router._approval_object_type_urn(approval)) == "hl:acme:main:object-type:Order"
    assert urn_for.call_args.args[0] == "Order"


def test_the_approval_list_is_paged_and_checked_once_per_type(kn, monkeypatch) -> None:
    router = kn.actions_router
    rows = [
        {"id": i, "tenant_id": "acme", "action_name": "a", "instance_urn": f"hl:acme:main:instance:{ot}/{i}"}
        for i, ot in zip(range(10, 0, -1), ["Order", "Secret", "Order", "Secret", "Order", "Order", "Gone", "Order", "Order", "Order"])
    ]
    pages: list = []

    async def list_approvals(pool, tenant_id, status=None, *, before_id=None, limit=None):
        pages.append(before_id)
        start = 0 if before_id is None else next(i for i, r in enumerate(rows) if r["id"] == before_id) + 1
        return rows[start : start + limit]

    async def definition(pool, tenant_id, name):
        return {"target_object_type": "Order"}

    async def urn_for(object_type, tenant_id):
        if object_type == "Gone":
            raise KeyError(object_type)
        return f"urn:{object_type}"

    checks: list = []

    async def readable(principal, urn):
        checks.append(urn)
        return urn == "urn:Order"

    monkeypatch.setattr(router.actions, "list_approvals", list_approvals)
    monkeypatch.setattr(router.actions, "_get_action_definition", definition)
    monkeypatch.setattr(router.core, "_object_type_urn_for", urn_for)
    monkeypatch.setattr(router.core, "_is_authorized_read", readable)
    monkeypatch.setattr(router, "_check_instance_markings", AsyncMock(return_value=True))
    monkeypatch.setattr(kn.policy, "hidden_levels", AsyncMock(return_value=set()))

    listed = asyncio.run(router.list_pending_approvals(status=None, limit=3, before_id=None, principal=_principal()))
    assert [r["id"] for r in listed] == [10, 8, 6]
    assert pages == [None, 8]
    assert sorted(checks) == ["urn:Order", "urn:Secret"]

    pages.clear()
    tail = asyncio.run(router.list_pending_approvals(status=None, limit=3, before_id=3, principal=_principal()))
    assert [r["id"] for r in tail] == [2, 1] and pages == [3]


def test_list_approvals_is_keyset_paged(kn) -> None:
    from app.actions import approval

    pool = MagicMock()
    pool.fetch = AsyncMock(return_value=[{"id": 4}])
    assert asyncio.run(approval.list_approvals(pool, "acme", "pending", before_id=9, limit=2)) == [{"id": 4}]
    sql, *params = pool.fetch.call_args.args
    assert "ORDER BY id DESC" in sql and "LIMIT $4" in sql
    assert params == ["acme", "pending", 9, 2]
