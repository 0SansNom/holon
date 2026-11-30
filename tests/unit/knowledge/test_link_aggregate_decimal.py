"""Link sums use decimals, and a page of parents is one grouped query."""

from __future__ import annotations

import asyncio
import os
import sys
import types
from decimal import Decimal
from pathlib import Path
from unittest.mock import AsyncMock, MagicMock

import pytest

os.environ.setdefault("HOLON_TENANT_ID", "acme")
os.environ.setdefault("HOLON_WORKSPACE_ID", "main")
os.environ.setdefault("HOLON_JWT_SECRET", "unit-test-secret")
os.environ.setdefault("HOLON_ICEBERG_CATALOG_URI", "http://localhost:8181")
os.environ.setdefault("HOLON_ICEBERG_WAREHOUSE", "s3://holon-warehouse/")
os.environ.setdefault("HOLON_S3_ENDPOINT", "http://localhost:9000")
os.environ.setdefault("AWS_ACCESS_KEY_ID", "holon")
os.environ.setdefault("AWS_SECRET_ACCESS_KEY", "holon")
os.environ.setdefault("AWS_REGION", "us-east-1")

sys.modules.setdefault("duckdb", types.ModuleType("duckdb"))

REPO = Path(__file__).resolve().parents[3]
sys.path.insert(0, str(REPO / "services" / "knowledge"))
sys.path.insert(0, str(REPO / "libs"))

import app.core  # noqa: E402, F401 — loads derived through core; importing derived first is a cycle
from app.derived import _combine_fk_aggregate, _reduce_numeric  # noqa: E402
from app.serving_store import aggregate_fk_children  # noqa: E402

pytestmark = pytest.mark.unit


def test_sum_of_tenths_is_exact() -> None:
    assert _reduce_numeric(["0.10", "0.20"], "sum") == Decimal("0.30")
    assert _reduce_numeric(["0.10", "0.20"], "avg") == Decimal("0.15")


def test_grouped_counts_are_filled_in_for_every_parent() -> None:
    grouped = [{"parent_id": "a", "n": 2, "total": None, "min_v": None, "max_v": None, "numeric_n": 0, "bad": 0}]
    result = _combine_fk_aggregate("count", ["a", "b"], grouped, [], set())
    assert result == {"a": 2, "b": 0}


def test_aggregate_fk_children_groups_once() -> None:
    async def scenario() -> None:
        pool = MagicMock()
        pool.fetch = AsyncMock(side_effect=[[], []])
        grouped, marked = await aggregate_fk_children(
            pool,
            child_object_type="Order",
            tenant_id="acme",
            child_object_type_urn="hl:acme:main:object-type:Order",
            fk_column="customer_id",
            fk_property="customerId",
            parent_ids=["c1", "c2"],
            value_column="amount",
            value_property="amount",
        )
        assert grouped == []
        assert marked == []
        assert pool.fetch.await_count == 2
        sql = pool.fetch.await_args_list[0].args[0]
        assert "GROUP BY" in sql
        assert "ANY" in sql

    asyncio.run(scenario())


def test_a_two_hop_aggregate_resolves_each_hop_once_for_the_page(monkeypatch) -> None:
    from app import core, derived

    relations = [
        {"name": "Order.customer", "source_object_type_urn": "hl:acme:main:object-type:Order",
         "target_object_type_urn": "hl:acme:main:object-type:Customer", "target_property": "orders"},
        {"name": "Line.order", "source_object_type_urn": "hl:acme:main:object-type:Line",
         "target_object_type_urn": "hl:acme:main:object-type:Order", "target_property": "lines"},
    ]
    graph = {
        ("Customer", "c1"): [{"__primaryKey": "o1"}, {"__primaryKey": "o2"}],
        ("Customer", "c2"): [{"__primaryKey": "o3"}],
        ("Order", "o1"): [{"__primaryKey": "l1", "amount": "1.5"}, {"__primaryKey": "l2", "amount": "2"}],
        ("Order", "o2"): [{"__primaryKey": "l3", "amount": "0.5"}],
        ("Order", "o3"): [],
    }
    calls: list[tuple[str, list[str]]] = []

    async def many(relation, current_type, rows, principal, **_kwargs):
        ids = [row["__primaryKey"] for row in rows]
        calls.append((current_type, ids))
        neighbor = "Order" if current_type == "Customer" else "Line"
        return neighbor, {i: graph.get((current_type, i), []) for i in ids}

    async def type_handle(name, tenant_id):
        return {"urn": f"hl:acme:main:object-type:{name}"}

    async def get_object_type(pool, urn):
        return {"property_mapping": {"amount": "amount"}}

    monkeypatch.setattr(core, "_resolve_relation_neighbors_many", many)
    monkeypatch.setattr(core, "_type_handle", type_handle)
    monkeypatch.setattr(core.ontology, "get_object_type", get_object_type)
    rule = {"kind": "link_aggregate", "path": ["orders", "lines"], "aggregate": "sum", "property": "amount"}
    rows = [{"__primaryKey": "c1"}, {"__primaryKey": "c2"}, {"id": "no-key"}]
    result = asyncio.run(derived._compute_link_aggregate(
        rule, "Customer", rows, types.SimpleNamespace(tenant_id="acme"),
        relation_types=relations, authorized_types={"Customer"}, property_mapping_cache={},
        neighbor_property_mapping_cache={},
    ))
    assert result == {"c1": Decimal("4.0")}
    assert calls == [("Customer", ["c1", "c2"]), ("Order", ["o1", "o2", "o3"])]

    count = asyncio.run(derived._compute_link_aggregate(
        {**rule, "aggregate": "count"}, "Customer", rows, types.SimpleNamespace(tenant_id="acme"),
        relation_types=relations, authorized_types={"Customer"}, property_mapping_cache={},
        neighbor_property_mapping_cache={},
    ))
    assert count == {"c1": 3, "c2": 0}

    broken = asyncio.run(derived._compute_link_aggregate(
        {**rule, "path": ["orders", "gone"]}, "Customer", rows, types.SimpleNamespace(tenant_id="acme"),
        relation_types=relations, authorized_types={"Customer"}, property_mapping_cache={},
        neighbor_property_mapping_cache={},
    ))
    assert broken == {}
