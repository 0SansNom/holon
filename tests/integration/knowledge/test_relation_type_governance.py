"""Tests for Relation Type Governance."""

from __future__ import annotations


from conftest import _request, ontology_url


def test_seeded_relation_types_are_listed(jdoe_token: str) -> None:
    status, relations = _request("GET", ontology_url("/linkTypes"), token=jdoe_token)
    assert status == 200, relations
    names = {r["name"] for r in relations}
    assert {"Order.customer", "SupportTicket.customer", "ProductReview.order"} <= names, relations


def test_get_single_relation_type_returns_full_detail(jdoe_token: str) -> None:
    status, relation = _request("GET", ontology_url("/linkTypes/Order.customer"), token=jdoe_token)
    assert status == 200, relation
    assert relation["cardinality"] == "many_to_one", relation
    assert relation["source_property"] == "customerId", relation
    assert relation["target_object_type_urn"].endswith(":object-type:Customer"), relation


def test_admin_can_register_a_new_relation_type(jdoe_token: str, msmith_token: str) -> None:
    """`create_relation_type` has no upsert semantics (unlike the."""
    status, created = _request(
        "POST",
        ontology_url("/linkTypes"),
        token=msmith_token,
        body={
            "name": "SupportTicket.requester",
            "source_object_type": "SupportTicket",
            "target_object_type": "Customer",
            "source_property": "customerId",
            "target_property": "requestedTickets",
            "cardinality": "many_to_one",
        },
    )
    assert status in (201, 409), created
    if status == 201:
        assert created["cardinality"] == "many_to_one", created

    status, relations = _request("GET", ontology_url("/linkTypes"), token=jdoe_token)
    assert status == 200
    assert any(r["name"] == "SupportTicket.requester" for r in relations), relations


def test_editor_cannot_register_a_relation_type(jdoe_token: str) -> None:
    """jdoe is editor-only (never admin, by construction."""
    status, body = _request(
        "POST",
        ontology_url("/linkTypes"),
        token=jdoe_token,
        body={
            "name": "ShouldNotExist.customer",
            "source_object_type": "Order",
            "target_object_type": "Customer",
            "source_property": "customerId",
            "target_property": "shouldNotExist",
            "cardinality": "many_to_one",
        },
    )
    assert status == 403, body


def test_nonexistent_target_object_type_is_rejected(msmith_token: str) -> None:
    """The actual enforcement of "extrémités existantes"."""
    status, body = _request(
        "POST",
        ontology_url("/linkTypes"),
        token=msmith_token,
        body={
            "name": "Order.nonexistent",
            "source_object_type": "Order",
            "target_object_type": "NoSuchObjectType",
            "source_property": "somePropertyId",
            "target_property": "orders",
            "cardinality": "many_to_one",
        },
    )
    assert status == 400, body
    assert "does not exist" in body["detail"], body


def test_invalid_cardinality_is_rejected(msmith_token: str) -> None:
    status, body = _request(
        "POST",
        ontology_url("/linkTypes"),
        token=msmith_token,
        body={
            "name": "Order.badCardinality",
            "source_object_type": "Order",
            "target_object_type": "Customer",
            "source_property": "customerId",
            "target_property": "orders",
            "cardinality": "sideways",
        },
    )
    assert status == 400, body
    assert "cardinality" in body["detail"], body


def test_duplicate_name_is_rejected(msmith_token: str) -> None:
    status, body = _request(
        "POST",
        ontology_url("/linkTypes"),
        token=msmith_token,
        body={
            "name": "Order.customer",  # already seeded at startup
            "source_object_type": "Order",
            "target_object_type": "Customer",
            "source_property": "customerId",
            "target_property": "orders",
            "cardinality": "many_to_one",
        },
    )
    assert status == 409, body
