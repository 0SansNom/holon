"""Every registry is written one way: through its own writer, inside one
governed transaction, with the same reactions whether the change came from
a route, a branch merge or a restore."""

from __future__ import annotations

import asyncio
import json
import os
import uuid

import asyncpg
from conftest import TENANT_ID, _request, holon_url, ontology_url

KNOWLEDGE_DB_URL = (
    f"postgresql://holon:{os.environ.get('POSTGRES_PASSWORD', 'holon12345')}@localhost:5432/holon_knowledge"
)


def _db(query: str, *args):
    async def run():
        conn = await asyncpg.connect(KNOWLEDGE_DB_URL)
        try:
            return await conn.fetchval(query, *args)
        finally:
            await conn.close()

    return asyncio.run(run())


def _merge(token: str, resource_type: str, name: str, definition: dict) -> dict:
    branch = f"b{uuid.uuid4().hex[:6]}"
    base = holon_url(f"/ontology-resources/{resource_type}/{name}/branches")
    status, body = _request("POST", base, token=token, body={"branch_name": branch, "proposed_definition": definition})
    assert status == 201, body
    status, body = _request("POST", f"{base}/{branch}/review", token=token, body={"decision": "approved"})
    assert status == 200, body
    assert body["status"] == "merged", body
    return body


def test_a_relation_merged_from_a_branch_gets_its_authorization_parent(msmith_token: str, jdoe_token: str) -> None:
    suffix = uuid.uuid4().hex[:6]
    name = f"Order.buyer{suffix}"
    _merge(msmith_token, "relation_type", name, {
        "source_object_type": "Order",
        "target_object_type": "Customer",
        "source_property": "customerId",
        "target_property": f"purchases{suffix}",
        "cardinality": "many_to_one",
    })
    try:
        # Readable by an editor only through SpiceDB parent_workspace, which
        # the route used to write and a branch merge did not.
        status, relation = _request("GET", holon_url(f"/relation-types/{name}"), token=jdoe_token)
        assert status == 200, relation
        assert relation["name"] == name
    finally:
        status, body = _request("DELETE", holon_url(f"/relation-types/{name}"), token=msmith_token)
        assert status == 200, body


def test_groups_go_through_branches_like_every_other_registry(msmith_token: str) -> None:
    name = f"Branched{uuid.uuid4().hex[:6]}"
    status, body = _request(
        "POST", holon_url(f"/ontology-resources/object_type_group/{name}/branches"), token=msmith_token,
        body={"branch_name": "bad", "proposed_definition": {"object_types": ["Customer"], "colour": "red"}},
    )
    assert status == 400, body
    assert body["parameters"]["reason"] == "InvalidDefinition" and "colour" in body["detail"], body

    _merge(msmith_token, "object_type_group", name, {"description": "branched", "object_types": ["Customer"]})
    try:
        status, groups = _request("GET", holon_url("/object-type-groups"), token=msmith_token)
        assert status == 200, groups
        assert [g["object_types"] for g in groups if g["name"] == name] == [["Customer"]], groups
    finally:
        status, body = _request("DELETE", holon_url(f"/object-type-groups/{name}"), token=msmith_token, raw=True)
        assert status == 204, body


def test_a_restore_replays_the_creation_checks_and_changes_nothing_when_they_fail(msmith_token: str) -> None:
    def set_display_name(value: str) -> None:
        status, body = _request(
            "PUT", ontology_url("/linkTypes/SupportTicket.customer"), token=msmith_token,
            body={"source_display_name": value},
        )
        assert status == 200, body

    set_display_name(f"Ticket {uuid.uuid4().hex[:6]}")
    status, versions = _request("GET", ontology_url("/versions"), token=msmith_token)
    target = versions[0]["version"]
    current = f"Ticket {uuid.uuid4().hex[:6]}"
    set_display_name(current)

    content_hash = _db(
        "SELECT manifest->'relation_types'->>'SupportTicket.customer' FROM ontology_version "
        "WHERE tenant_id = $1 AND version = $2",
        TENANT_ID, target,
    )
    original = _db("SELECT body::text FROM ontology_definition WHERE tenant_id = $1 AND content_hash = $2", TENANT_ID, content_hash)
    # A stored definition the relation writer refuses and no table constraint does.
    tampered = {**json.loads(original), "source_visibility": "spotlight"}
    _db(
        "UPDATE ontology_definition SET body = $3::jsonb WHERE tenant_id = $1 AND content_hash = $2",
        TENANT_ID, content_hash, json.dumps(tampered),
    )
    latest_before = versions[0]["version"] + 1
    try:
        status, body = _request("POST", ontology_url(f"/versions/{target}/restore"), token=msmith_token)
        assert status == 409, body
        assert body["parameters"]["reason"] == "RestoreBlocked", body
        assert "relation_types SupportTicket.customer" in body["detail"], body
    finally:
        _db(
            "UPDATE ontology_definition SET body = $3::jsonb WHERE tenant_id = $1 AND content_hash = $2",
            TENANT_ID, content_hash, original,
        )
    status, relation = _request("GET", ontology_url("/linkTypes/SupportTicket.customer"), token=msmith_token)
    assert relation["source_display_name"] == current and relation["source_visibility"] != "spotlight", relation
    status, versions = _request("GET", ontology_url("/versions"), token=msmith_token)
    assert versions[0]["version"] == latest_before, versions[0]


def test_a_type_that_implements_an_interface_can_be_restored(msmith_token: str) -> None:
    interface_name = f"HasCountry{uuid.uuid4().hex[:6]}"
    status, body = _request(
        "POST", ontology_url("/interfaceTypes"), token=msmith_token,
        body={"name": interface_name, "required_properties": ["country"]},
    )
    assert status == 201, body

    def publish(fields: dict) -> None:
        status, draft = _request("POST", ontology_url("/objectTypes/Supplier/versions"), token=msmith_token, body=fields)
        assert status == 201, draft
        status, published = _request(
            "POST", ontology_url(f"/objectTypes/Supplier/versions/{draft['version']}/publish"), token=msmith_token
        )
        assert status == 200, published

    publish({"implements": [interface_name], "description": "restorable implementer"})
    status, versions = _request("GET", ontology_url("/versions"), token=msmith_token)
    target = versions[0]["version"]
    publish({"description": f"changed {uuid.uuid4().hex[:6]}"})

    status, body = _request("POST", ontology_url(f"/versions/{target}/restore"), token=msmith_token)
    assert status == 200, body
    status, live = _request("GET", ontology_url("/objectTypes/Supplier"), token=msmith_token)
    assert live["description"] == "restorable implementer" and interface_name in live["implements"], live
