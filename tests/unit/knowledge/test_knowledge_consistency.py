"""Struct edits, revert locking, approval errors, join-link refresh,
snapshot pinning, overlay scope, ingest loop, path ontology, lineage loading."""

from __future__ import annotations

import asyncio
import importlib
import json
import os
import sys
from datetime import datetime, timezone
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock, patch

import pytest

for _key, _value in {
    "HOLON_TENANT_ID": "acme",
    "HOLON_WORKSPACE_ID": "main",
    "HOLON_JWT_SECRET": "unit-test-jwt-secret-must-be-long",
    "HOLON_ICEBERG_CATALOG_URI": "http://localhost:8181",
    "HOLON_ICEBERG_WAREHOUSE": "s3://warehouse",
    "HOLON_S3_ENDPOINT": "http://localhost:9000",
    "AWS_ACCESS_KEY_ID": "test",
    "AWS_SECRET_ACCESS_KEY": "test",
    "AWS_REGION": "us-east-1",
}.items():
    os.environ.setdefault(_key, _value)

pytestmark = pytest.mark.unit

REPO_ROOT = Path(__file__).resolve().parents[3]
_STUBBED_ELSEWHERE = ("app", "holon_common", "pyiceberg", "asyncpg", "httpx", "prometheus_client", "duckdb")


def _is_stubbable(name: str) -> bool:
    return name.split(".")[0] in _STUBBED_ELSEWHERE


@pytest.fixture
def knowledge():
    saved = {name: module for name, module in sys.modules.items() if _is_stubbable(name)}
    for name in saved:
        del sys.modules[name]
    try:
        with patch.object(sys, "path", [str(REPO_ROOT / "services" / "knowledge"), str(REPO_ROOT / "libs"), *sys.path]):
            importlib.import_module("app.core")
            yield importlib.import_module
    finally:
        for name in [name for name in sys.modules if _is_stubbable(name)]:
            del sys.modules[name]
        sys.modules.update(saved)


class _Transaction:
    async def __aenter__(self):
        return self

    async def __aexit__(self, *exc):
        return False


class _Conn:
    """Answers by SQL text; records every statement."""

    def __init__(self, answers=None):
        self.answers = answers or {}
        self.sql: list[tuple] = []

    def _answer(self, query, default):
        for needle, value in self.answers.items():
            if needle in query:
                return value(*self.sql[-1][1:]) if callable(value) else value
        return default

    async def execute(self, query, *args):
        self.sql.append((query, *args))

    async def fetchrow(self, query, *args):
        self.sql.append((query, *args))
        return self._answer(query, None)

    async def fetchval(self, query, *args):
        self.sql.append((query, *args))
        return self._answer(query, None)

    async def fetch(self, query, *args):
        self.sql.append((query, *args))
        return self._answer(query, [])

    def transaction(self):
        return _Transaction()


class _Pool(_Conn):
    def acquire(self):
        pool = self

        class _Acquire:
            async def __aenter__(self):
                return pool

            async def __aexit__(self, *exc):
                return False

        return _Acquire()


def _principal(urn="hl:acme:global:user:jdoe"):
    return SimpleNamespace(urn=urn, type="user", tenant_id="acme", on_behalf_of=None)


# --- dotted-path struct edits ---------------------------------------------


def test_dotted_edit_merges_into_the_materialized_struct(knowledge, monkeypatch) -> None:
    edits = knowledge("app.actions.declarative_edits")
    ontology = knowledge("app.ontology")
    serving_store = knowledge("app.serving_store")
    definition = {
        "property_mapping": {"address": "address_json"},
        "property_types": {"address": {"kind": "struct", "properties": {"street": {}, "zip": {}, "city": {}}}},
    }
    monkeypatch.setattr(ontology, "get_object_type_by_name", AsyncMock(return_value=definition))
    monkeypatch.setattr(serving_store, "get_instance", AsyncMock(return_value={
        "address_json": json.dumps({"street": "1 rue X", "zip": "75001", "city": "Lyon"}),
    }))
    conn = _Conn()
    result, prior = asyncio.run(edits._write_instance_edits(
        conn, "acme", "Order", "42", {"address.city": "Paris"},
        action_urn="a", actor=_principal(), at=datetime.now(timezone.utc),
    ))
    assert result == {"address": {"street": "1 rue X", "zip": "75001", "city": "Paris"}}
    assert prior == {"address": {"existed": False, "value": None}}


def test_materialized_value_of_a_plain_or_missing_property(knowledge, monkeypatch) -> None:
    edits = knowledge("app.actions.declarative_edits")
    ontology = knowledge("app.ontology")
    serving_store = knowledge("app.serving_store")
    monkeypatch.setattr(ontology, "get_object_type_by_name", AsyncMock(return_value=None))
    row = {"meta": '{"a": 1}', "broken": "{", "plain": {"b": 2}}
    monkeypatch.setattr(serving_store, "get_instance", AsyncMock(return_value=row))

    def value(name):
        return asyncio.run(edits._materialized_property(_Conn(), "acme", "Order", "42", name))

    assert value("meta") == {"a": 1}
    assert value("broken") is None
    assert value("plain") == {"b": 2}
    monkeypatch.setattr(serving_store, "get_instance", AsyncMock(return_value=None))
    assert value("meta") is None


# --- revert under the instance lock -----------------------------------------


def _invocation(**overrides):
    row = {
        "id": 10, "edits": json.dumps({"status": "closed"}),
        "prior_values": json.dumps({"status": {"existed": True, "value": "open"}}),
        "reverted_at": None, "actor_urn": "hl:acme:global:user:jdoe", "action_name": "close",
        "instance_urn": "hl:acme:main:instance:Order/42",
    }
    row.update(overrides)
    return row


def _revert(knowledge, monkeypatch, pool):
    edits = knowledge("app.actions.declarative_edits")
    actions = knowledge("app.actions")
    monkeypatch.setattr(actions, "_get_action_definition", AsyncMock(return_value={}))
    monkeypatch.setattr(edits.outbox, "enqueue", AsyncMock())
    return asyncio.run(edits.revert_declarative_action(
        pool, invocation_id=10, tenant_id="acme", workspace_id="main", actor=_principal(),
    ))


def test_revert_checks_again_under_the_action_lock(knowledge, monkeypatch) -> None:
    pool = _Pool({"SELECT * FROM action_invocation": _invocation(), "FOR UPDATE": {"reverted_at": None}})
    assert _revert(knowledge, monkeypatch, pool)["status"] == "reverted"
    statements = [entry[0] for entry in pool.sql]
    lock = next(i for i, sql in enumerate(statements) if "pg_advisory_xact_lock" in sql)
    assert pool.sql[lock][1] == "action-instance:acme:Order:42"
    later = next(i for i, sql in enumerate(statements) if "id > $3" in sql)
    write = next(i for i, sql in enumerate(statements) if sql.startswith("UPDATE object_instance_edit"))
    assert lock < later < write


def test_revert_loses_to_a_concurrent_action_or_revert(knowledge, monkeypatch) -> None:
    pool = _Pool({"SELECT * FROM action_invocation": _invocation(), "FOR UPDATE": {"reverted_at": None}, "id > $3": 1})
    with pytest.raises(ValueError, match="later action"):
        _revert(knowledge, monkeypatch, pool)
    pool = _Pool({"SELECT * FROM action_invocation": _invocation(), "FOR UPDATE": {"reverted_at": "t"}})
    with pytest.raises(ValueError, match="already reverted"):
        _revert(knowledge, monkeypatch, pool)
    pool = _Pool({"SELECT * FROM action_invocation": _invocation()})
    with pytest.raises(LookupError):
        _revert(knowledge, monkeypatch, pool)
    assert not any(entry[0].startswith("UPDATE object_instance_edit") for entry in pool.sql)


# --- approve errors -----------------------------------------------------------


def test_approving_for_a_vanished_instance_is_a_404(knowledge, monkeypatch) -> None:
    router = knowledge("app.routers.actions")
    holon_common = knowledge("holon_common")
    approval = {"id": 7, "tenant_id": "acme", "instance_urn": "hl:acme:main:instance:Order/42"}
    monkeypatch.setattr(router.actions, "get_approval", AsyncMock(return_value=approval))
    monkeypatch.setattr(router, "_require_approval_access", AsyncMock())
    request = router.ApprovalDecisionRequest()

    monkeypatch.setattr(router.actions, "approve_action", AsyncMock(side_effect=LookupError("Order/42 not found")))
    with pytest.raises(holon_common.HolonError) as raised:
        asyncio.run(router.approve_approval(7, request, principal=_principal()))
    assert raised.value.status_code == 404

    invalid = router.actions.ActionValidationError({"result": "INVALID", "messages": ["no longer cancellable"]})
    monkeypatch.setattr(router.actions, "approve_action", AsyncMock(side_effect=invalid))
    with pytest.raises(holon_common.HolonError) as raised:
        asyncio.run(router.approve_approval(7, request, principal=_principal()))
    assert raised.value.status_code == 400


# --- join links -----------------------------------------------------------------


def test_changed_join_columns_rematerialize_the_same_snapshot(knowledge, monkeypatch) -> None:
    links = knowledge("app.catalog_join_links")
    relation = {
        "urn": "hl:acme:main:relation-type:order_products", "tenant_id": "acme", "storage_kind": "join_dataset",
        "join_dataset_urn": "hl:acme:main:dataset:join_order_product",
        "join_source_column": "order_id", "join_target_column": "sku_id",
    }
    previous = {**relation, "join_target_column": "product_id"}
    monkeypatch.setattr(links, "_latest_snapshot_id", AsyncMock(return_value=5))
    monkeypatch.setattr(links.relation_links, "get_sync_snapshot", AsyncMock(return_value=5))
    fetch = AsyncMock(return_value=[{"order_id": 1, "sku_id": 9}])
    replace = AsyncMock()
    monkeypatch.setattr(links, "_fetch_dataset_rows", fetch)
    monkeypatch.setattr(links, "_replace_join_pairs_for_relations", replace)

    asyncio.run(links.refresh_join_links_for_relation(None, relation, {}))
    replace.assert_not_awaited()

    asyncio.run(links.sync_join_links_after_relation_change(None, relation, {}, previous=previous))
    replace.assert_awaited_once()
    assert fetch.await_args.kwargs["columns"] == ["order_id", "sku_id"]


# --- /execute ---------------------------------------------------------------------


def test_execute_reads_the_snapshot_it_pins(knowledge, monkeypatch) -> None:
    execution = knowledge("app.execution")
    versions = {
        "hl:acme:main:dataset-version:orders@1": {"snapshot_id": 111},
    }
    monkeypatch.setattr(execution.ontology, "get_object_type", AsyncMock(return_value={
        "source_dataset_urn": "hl:acme:main:dataset:orders",
    }))
    monkeypatch.setattr(execution.catalog, "latest_dataset_version_urn", AsyncMock(
        return_value="hl:acme:main:dataset-version:orders@1"
    ))
    monkeypatch.setattr(execution.catalog, "get_dataset_version_by_urn", AsyncMock(side_effect=lambda pool, urn: versions.get(urn)))
    monkeypatch.setattr(execution.execution_adapter_registry, "find_active_adapter_for_object_type", AsyncMock(return_value=None))
    scans = []
    monkeypatch.setattr(execution, "_execute_duckdb_operation", lambda *a, **k: scans.append(k) or {"count": 3})
    pool = _Pool()
    result = asyncio.run(execution.get_or_execute(
        pool, {}, tenant_id="acme", object_type_name="Order", object_type_urn="hl:acme:main:object-type:Order",
        property_mapping={"status": "status"}, overlays={"source": None}, operation="count",
        filter_property="status", filter_value="open",
    ))
    assert result["count"] == 3
    assert scans[0]["snapshot_id"] == 111

    monkeypatch.setattr(execution.catalog, "get_dataset_version_by_urn", AsyncMock(return_value=None))
    with pytest.raises(ValueError, match="never been synced"):
        asyncio.run(execution._latest_version(pool, "hl:acme:main:dataset:orders", "Order"))


def test_overlay_loads_only_the_edits_an_operation_reads(knowledge) -> None:
    execution = knowledge("app.execution")
    pool = _Pool()
    definition = {"name": "Order", "urn": "hl:acme:main:object-type:Order", "property_mapping": {}, "primary_key": "id"}
    asyncio.run(execution.build_overlay(pool, _principal(), definition, properties=["status", None]))
    edit_query = next(entry for entry in pool.sql if "object_instance_edit" in entry[0])
    assert "ANY($3::text[])" in edit_query[0]
    assert edit_query[3] == ["status"]

    pool = _Pool()
    asyncio.run(execution.build_overlay(pool, _principal(), definition))
    edit_query = next(entry for entry in pool.sql if "object_instance_edit" in entry[0])
    assert len(edit_query) == 3


# --- Kafka ingest -----------------------------------------------------------------


class _Consumer:
    def __init__(self, events, commit_error=None):
        self.events = events
        self.commit_error = commit_error
        self.commits = 0
        self.starts = 0
        self.stops = 0

    async def start(self):
        self.starts += 1

    async def stop(self):
        self.stops += 1

    async def commit(self):
        self.commits += 1
        if self.commit_error:
            raise self.commit_error

    async def quarantine_envelope(self, event, exc):
        return True

    def __aiter__(self):
        async def iterate():
            for event in self.events:
                yield event

        return iterate()


def test_a_failed_commit_does_not_end_the_ingest_loop(knowledge, monkeypatch) -> None:
    catalog = knowledge("app.catalog")

    class CommitFailedError(Exception):
        pass

    processed = []
    monkeypatch.setattr(catalog, "_process_sync_completed", AsyncMock(side_effect=lambda pool, event, *a: processed.append(event)))
    events = [
        SimpleNamespace(event_type="identity.other", event_id="0"),
        SimpleNamespace(event_type="connectivity.sync.completed", event_id="1"),
        SimpleNamespace(event_type="connectivity.sync.completed", event_id="2"),
    ]
    consumer = _Consumer(events, CommitFailedError("rebalanced"))
    asyncio.run(catalog.consume_events(None, consumer, "main", {}, "", ""))
    assert [event.event_id for event in processed] == ["1", "2"]
    assert consumer.commits == 3


def test_ingest_restarts_after_an_unexpected_error(knowledge, monkeypatch) -> None:
    catalog = knowledge("app.catalog")
    monkeypatch.setattr(catalog, "_INGEST_RESTART_DELAY_SECONDS", 0)
    calls = []

    async def consume(*args):
        calls.append(args)
        if len(calls) == 1:
            raise RuntimeError("boom")

    monkeypatch.setattr(catalog, "consume_events", consume)
    consumer = _Consumer([])
    consumer.stop = AsyncMock(side_effect=RuntimeError("already closed"))
    asyncio.run(catalog.consume_events_forever(None, consumer, "main", {}, "", ""))
    assert len(calls) == 2
    assert catalog.ingest_status == "stopped"

    async def cancelled(*args):
        raise asyncio.CancelledError

    monkeypatch.setattr(catalog, "consume_events", cancelled)
    with pytest.raises(asyncio.CancelledError):
        asyncio.run(catalog.consume_events_forever(None, consumer, "main", {}, "", ""))


# --- public path ontology -------------------------------------------------------------


def test_the_path_ontology_is_the_workspace_fallback(knowledge) -> None:
    path_rewrite = knowledge("app.api.path_rewrite")
    core = knowledge("app.core")
    from starlette.requests import Request

    seen = []

    async def app(scope, receive, send):
        seen.append(scope)

    middleware = path_rewrite.ApiPathRewriteMiddleware(app, default_ontology="acme-main")
    for path in ("/api/ontologies/ws-finance/objectSets", "/api/ontologies/main/objectSets"):
        asyncio.run(middleware({"type": "http", "path": path, "query_string": b""}, None, None))
    assert [scope["state"]["api_ontology"] for scope in seen] == ["ws-finance", "acme-main"]
    assert seen[0]["path"] == "/object-sets"

    request = Request(seen[0])
    assert asyncio.run(core.current_workspace(request, None, None)) == "ws-finance"
    assert asyncio.run(core.current_workspace(request, None, "ws-header")) == "ws-header"
    assert asyncio.run(core.current_workspace(Request({"type": "http"}), None, None)) == core.WORKSPACE_ID


# --- lineage loading --------------------------------------------------------------------


def test_lineage_graph_loads_edges_of_current_versions_only(knowledge) -> None:
    lineage = knowledge("app.lineage")
    t0 = datetime(2026, 1, 1, tzinfo=timezone.utc)
    t1 = datetime(2026, 1, 2, tzinfo=timezone.utc)
    raw, clean = "hl:acme:main:dataset:raw", "hl:acme:main:dataset:clean"
    customer = "hl:acme:main:object-type:Customer"

    def version(urn, dataset, at):
        return {"urn": urn, "dataset_urn": dataset, "row_count": 1, "created_at": at, "producer": None}

    pool = _Pool({
        "row_number()": [version("ver-raw-2", raw, t1), version("ver-clean-1", clean, t1)],
        "FROM lineage_edge": [
            {"source_urn": "ver-raw-1", "target_urn": "ver-clean-1", "relation": "derived_from", "source_column": "", "target_property": "", "created_at": t1},
            {"source_urn": "ver-clean-1", "target_urn": customer, "relation": "maps_to", "source_column": "email", "target_property": "email", "created_at": t1},
        ],
        "urn = ANY($2::text[])\n": [version("ver-raw-1", raw, t0)],
        "FROM dataset WHERE": [{"urn": raw, "display_name": "raw"}, {"urn": clean, "display_name": "clean"}],
        "FROM object_type WHERE": [{"urn": customer, "name": "Customer"}],
    })
    result = asyncio.run(lineage.graph(pool, "acme", customer))
    assert {node["urn"] for node in result["nodes"]} == {customer, clean, raw}
    derived = next(edge for edge in result["edges"] if edge["relation"] == "derived_from")
    assert derived["stale"] is True
    edge_query = next(entry for entry in pool.sql if "FROM lineage_edge" in entry[0])
    assert edge_query[2] == ["ver-clean-1", "ver-raw-2"]
