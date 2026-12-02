"""Analytics see what reads see, protected levels, instance identity and
concurrent Actions."""

from __future__ import annotations

import time
import uuid
from concurrent.futures import ThreadPoolExecutor

from conftest import CONNECTIVITY, TENANT_ID, _request, holon_url, ontology_url

REVIEWS_API = "http://reviews-api:8000/reviews.json"


def _connect_and_sync_source(token: str, name: str) -> dict:
    status, registration = _request(
        "POST", f"{CONNECTIVITY}/sources", token=token, body={"name": name, "base_url": REVIEWS_API}
    )
    assert status == 200, registration
    status, result = _request("POST", f"{CONNECTIVITY}/sync", token=token, body={"dataset": name})
    assert status == 200, result
    return result


def _unique(prefix: str) -> str:
    return f"{prefix}{uuid.uuid4().hex[:8]}"


def _execute(token: str, body: dict) -> tuple[int, dict]:
    return _request("POST", holon_url("/execute"), token=token, body=body, unwrap_pages=False)


def _wait_for_object(token: str, object_type: str, instance_id) -> dict:
    deadline = time.monotonic() + 30
    while time.monotonic() < deadline:
        status, row = _request("GET", ontology_url(f"/objects/{object_type}/{instance_id}"), token=token)
        if status == 200:
            return row
        time.sleep(1)
    raise AssertionError(f"{object_type}/{instance_id} never became readable")


def test_execute_leaves_out_instances_the_caller_cannot_see(msmith_token: str, jdoe_token: str) -> None:
    status, marking = _request("POST", holon_url("/markings"), token=msmith_token, body={"name": _unique("exec-")})
    assert status == 201, marking
    status, granted = _request(
        "POST", holon_url(f"/markings/{marking['name']}/principals/hl:{TENANT_ID}:global:user:msmith/access/grant"),
        token=msmith_token,
    )
    assert status == 200, granted
    status, suppliers = _request("GET", ontology_url("/objects/Supplier"), token=jdoe_token)
    assert status == 200, suppliers
    target = suppliers[0]
    query = {"object_type": "Supplier", "filter_property": "country", "filter_value": target["country"]}

    status, body = _request(
        "POST", ontology_url(f"/objects/Supplier/{target['id']}/markings"), token=msmith_token,
        body={"markings": [marking["name"]]},
    )
    assert status == 200, body
    try:
        status, seen_by_jdoe = _execute(jdoe_token, query)
        assert status == 200, seen_by_jdoe
        assert target["id"] not in [row["id"] for row in seen_by_jdoe["results"]], seen_by_jdoe

        status, count = _execute(jdoe_token, {**query, "operation": "count"})
        assert status == 200, count
        assert count["count"] == seen_by_jdoe["rowCount"], count

        status, seen_by_admin = _execute(msmith_token, query)
        assert status == 200, seen_by_admin
        assert target["id"] in [row["id"] for row in seen_by_admin["results"]], seen_by_admin

        status, replay = _request(
            "POST", holon_url(f"/execute/{seen_by_admin['planHash']}/replay"), token=jdoe_token
        )
        assert status == 403, replay
        assert replay["errorName"] == "ReplayNotPermitted", replay
    finally:
        _request(
            "POST", ontology_url(f"/objects/Supplier/{target['id']}/markings"), token=msmith_token,
            body={"markings": []},
        )


def test_restricted_values_are_masked_by_their_own_level(
    jdoe_token: str, msmith_token: str, kenji_token: str
) -> None:
    dataset_name = f"restricted_{uuid.uuid4().hex[:8]}"
    sync_result = _connect_and_sync_source(jdoe_token, dataset_name)
    type_name = _unique("RestrictedReview")
    status, created = _request(
        "POST", holon_url("/object-types"), token=msmith_token,
        body={
            "name": type_name,
            "source_dataset_urn": sync_result["dataset_urn"],
            "property_mapping": {"id": "id", "comment": "comment", "rating": "rating"},
            "column_classification": {"comment": "restricted"},
        },
    )
    assert status == 201, created
    assert created["classification"] == "restricted", created
    status, resynced = _request("POST", f"{CONNECTIVITY}/sync", token=jdoe_token, body={"dataset": dataset_name})
    assert status == 200, resynced

    cleared = _wait_for_object(jdoe_token, type_name, 1)
    assert cleared["comment"] is not None, cleared

    status, masked = _request("GET", ontology_url(f"/objects/{type_name}/1"), token=kenji_token)
    assert status == 200, masked
    assert masked["comment"] is None and "comment" in masked["_maskedFields"], masked

    status, probe = _execute(
        kenji_token, {"object_type": type_name, "filter_property": "comment", "filter_value": cleared["comment"]}
    )
    assert status == 403, probe
    assert probe["errorName"] == "PropertyNotReadable", probe


def test_the_primary_key_column_is_the_instance_id(jdoe_token: str, msmith_token: str) -> None:
    dataset_name = f"pk_{uuid.uuid4().hex[:8]}"
    sync_result = _connect_and_sync_source(jdoe_token, dataset_name)
    type_name = _unique("ReviewByOrder")
    status, created = _request(
        "POST", holon_url("/object-types"), token=msmith_token,
        body={
            "name": type_name,
            "source_dataset_urn": sync_result["dataset_urn"],
            "property_mapping": {"orderRef": "order_id", "rating": "rating"},
            "primary_key": "orderRef",
        },
    )
    assert status == 201, created
    status, resynced = _request("POST", f"{CONNECTIVITY}/sync", token=jdoe_token, body={"dataset": dataset_name})
    assert status == 200, resynced

    deadline = time.monotonic() + 30
    rows: list = []
    while time.monotonic() < deadline and not rows:
        status, rows = _request("GET", ontology_url(f"/objects/{type_name}"), token=jdoe_token)
        assert status == 200, rows
        if not rows:
            time.sleep(1)
    assert rows, "type never materialized"
    assert all(str(row["__primaryKey"]) == str(row["order_id"]) for row in rows), rows
    one = rows[0]
    status, fetched = _request("GET", ontology_url(f"/objects/{type_name}/{one['order_id']}"), token=jdoe_token)
    assert status == 200, fetched
    assert fetched["__rid"].endswith(f"/{one['order_id']}"), fetched


def _cancellable_order(jdoe_token: str) -> int:
    status, orders = _request("GET", ontology_url("/objects/Order"), token=jdoe_token)
    assert status == 200, orders
    for row in orders:
        if row.get("status") == "pending" and row.get("cancelled") is not True:
            return int(row["id"])
    for row in orders:
        if row.get("status") == "pending":
            status, body = _request(
                "POST", ontology_url(f"/objects/Order/{row['id']}/actions/uncancel"), token=jdoe_token,
                body={"reason": "reset for the concurrency test"},
            )
            assert status == 200, body
            return int(row["id"])
    raise AssertionError("fixtures need a pending Order")


def test_concurrent_actions_on_one_instance_recheck_its_criteria(jdoe_token: str) -> None:
    order_id = _cancellable_order(jdoe_token)

    def cancel(_):
        return _request(
            "POST", ontology_url(f"/objects/Order/{order_id}/actions/cancelPending"), token=jdoe_token,
            body={"reason": "concurrent cancel"},
        )

    with ThreadPoolExecutor(max_workers=5) as pool:
        results = list(pool.map(cancel, range(5)))
    try:
        statuses = sorted(status for status, _ in results)
        assert statuses == [200, 400, 400, 400, 400], results
        assert all(
            body["errorName"] == "ActionValidationFailed" for status, body in results if status == 400
        ), results
    finally:
        _request(
            "POST", ontology_url(f"/objects/Order/{order_id}/actions/uncancel"), token=jdoe_token,
            body={"reason": "restore after the concurrency test"},
        )


def test_dataset_versions_are_authorized_and_found_by_name(jdoe_token: str, customers_synced: dict) -> None:
    status, versions = _request("GET", holon_url("/catalog/datasets/customers/versions"), token=jdoe_token)
    assert status == 200, versions
    assert versions and versions[0]["dataset_urn"] == customers_synced["dataset_urn"], versions
    status, missing = _request("GET", holon_url("/catalog/datasets/never_synced_anywhere/versions"), token=jdoe_token)
    assert status == 200 and missing == [], missing


def test_lineage_is_authorized_on_the_urn_s_own_workspace(jdoe_token: str) -> None:
    urn = f"hl:{TENANT_ID}:main:object-type:Customer"
    status, edges = _request("GET", holon_url(f"/lineage/{urn}"), token=jdoe_token, unwrap_pages=False)
    assert status == 200, edges
    status, foreign = _request(
        "GET", holon_url("/lineage/hl:another-tenant:main:object-type:Customer"), token=jdoe_token,
        unwrap_pages=False,
    )
    assert status in (403, 404), foreign


def test_an_execution_adapter_only_reads_its_tenant_s_instances(msmith_token: str, jdoe_token: str) -> None:
    import asyncio
    import os

    import asyncpg

    db_url = f"postgresql://holon:{os.environ.get('POSTGRES_PASSWORD', 'holon12345')}@localhost:5432/holon_knowledge"

    async def intruder(sql: str) -> None:
        conn = await asyncpg.connect(db_url)
        try:
            await conn.execute(sql)
        finally:
            await conn.close()

    asyncio.run(intruder(
        "INSERT INTO object_instance (object_type, tenant_id, instance_id, data, source_snapshot_id) "
        "VALUES ('InventoryLevel', 'intruder', '1', '{\"id\": 1, \"warehouse\": \"Lyon\"}', 0) ON CONFLICT DO NOTHING"
    ))
    status, registration = _request(
        "POST", holon_url("/execution-adapter-plugins"), token=msmith_token,
        body={"entry_point": "holon_test_plugins.probing_adapter_plugin:ProbingAdapterPlugin"},
        unwrap_pages=False,
    )
    assert status == 200, registration
    try:
        status, rows = _request("GET", ontology_url("/objects/InventoryLevel"), token=jdoe_token)
        assert status == 200 and rows, rows
        warehouse = rows[0]["warehouse"]
        status, result = _execute(
            jdoe_token, {"object_type": "InventoryLevel", "filter_property": "warehouse", "filter_value": warehouse}
        )
        assert status == 200, result
        assert result["rowCount"] >= 1, result
        assert all(row["warehouse"] == warehouse for row in result["results"]), result
    finally:
        _request("POST", holon_url("/execution-adapter-plugins/probing-adapter/disable"), token=msmith_token)
        asyncio.run(intruder("DELETE FROM object_instance WHERE tenant_id = 'intruder'"))
