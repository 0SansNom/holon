"""Search documents and queries: shared-property pins, structs, protected
facets, query clauses and post filters."""

from __future__ import annotations

import sys
import types
from pathlib import Path

import pytest

REPO_ROOT = Path(__file__).resolve().parents[3]
sys.path.insert(0, str(REPO_ROOT / "libs"))
sys.path.insert(0, str(REPO_ROOT / "services" / "knowledge"))

sys.modules.setdefault("httpx", types.ModuleType("httpx"))

from app import search_documents as documents  # noqa: E402
from app import search_query as query  # noqa: E402
from holon_common.auth import Principal  # noqa: E402

pytestmark = pytest.mark.unit

_ADDRESS = {
    "kind": "struct",
    "render_hints": ["searchable"],
    "properties": {"city": {"kind": "value_type"}, "zip": {"kind": "value_type"}, "legacy": "not-a-rule"},
}


def _principal() -> Principal:
    return Principal(urn="hl:acme:global:user:jdoe", type="user", tenant_id="acme", display_name="Jane")


def test_a_pinned_shared_property_wins_over_the_live_row() -> None:
    live = {"email": {"api_name": "email", "render_hints": ["searchable"], "aliases": ["mail"]}}
    pinned = {"kind": "shared_property_type", "shared_property_type": "email",
              "shared_property_pin": {"render_hints": [], "aliases": None}}
    view = documents._shared_property_view(pinned, live)
    assert view["render_hints"] == [] and view["aliases"] == ["mail"]
    assert documents._shared_property_view({"shared_property_type": "email"}, live) == live["email"]
    assert documents._shared_property_view({"shared_property_type": "gone"}, live) is None
    assert documents._shared_property_view({"shared_property_pin": {"api_name": "x"}}, None) == {"api_name": "x"}
    assert documents._is_property_searchable("contact", {"contact": pinned}, live) is False


def test_alias_terms_come_from_the_pin_once_each() -> None:
    rules = {
        "contact": {"kind": "shared_property_type", "shared_property_type": "email",
                    "shared_property_pin": {"api_name": "email", "display_name": "E-mail",
                                            "aliases": ["Contact", " ", 7, "mail"]}},
        "unmapped": {"kind": "shared_property_type", "shared_property_type": "email"},
        "plain": {"kind": "value_type"},
        "missing": {"kind": "shared_property_type", "shared_property_type": "gone"},
    }
    mapping = {"contact": "contact", "plain": "plain", "missing": "missing"}
    assert documents._ontology_alias_terms(mapping, rules, {}) == ["contact", "email", "E-mail", "mail"]


def test_struct_leaves_are_searchable_text_and_nested_facets() -> None:
    mapping = {"address": "address", "hidden": "hidden", "empty": "empty"}
    rules = {"address": _ADDRESS, "hidden": {**_ADDRESS, "render_hints": []}, "empty": _ADDRESS}
    row = {"address": {"city": "Paris", "zip": None}, "hidden": {"city": "Lyon"}, "empty": None}
    assert documents._struct_field_text_fragments(row, {**mapping, "name": "name"}, rules) == ["Paris"]
    assert documents._struct_fragments_for_property(row, "address", "address", rules, None) == ["Paris"]
    assert documents._struct_fragments_for_property(row, "hidden", "hidden", rules, None) == []
    assert documents._struct_fragments_for_property(row, "empty", "empty", rules, None) == []
    assert documents._keyword_prop_values(row, mapping, rules) == {
        "address": {"city": "Paris"}, "hidden": {"city": "Lyon"},
    }
    assert documents._keyword_prop_values({"address": {"zip": None}}, {"address": "address"}, rules) == {}


def test_protected_facets_go_to_their_level_only() -> None:
    document = documents.build_search_document(
        object_type_name="Customer", tenant_id="acme", classification="internal",
        property_mapping={"name": "name", "tier": "tier", "spend": "spend"},
        row={"__primaryKey": "1", "name": "Ada", "tier": "gold", "spend": None},
        property_types={"tier": {"render_hints": ["selectable"]}, "spend": {"render_hints": ["selectable"]},
                        "name": {"render_hints": ["searchable", "selectable"]}},
        property_classifications={"tier": "confidential"},
    )
    assert document["props"] == {"name": "Ada"}
    assert document["confidential_props"] == {"tier": "gold"}
    assert "restricted_props" not in document
    assert documents.confidential_property_names(
        {"tier": "tier"}, {"tier": "confidential"}
    ) == {"tier"}


def test_text_clause_regex_wildcard_and_plain() -> None:
    single = query._text_query_clause("/ac.*/", fields=["text"], allow_regex=True)
    assert single == {"regexp": {"text": {"value": "ac.*", "flags": "ALL"}}}
    several = query._text_query_clause("/ac.*/", fields=["text", "confidential_text"], allow_regex=True)
    assert several["bool"]["minimum_should_match"] == 1 and len(several["bool"]["should"]) == 2
    assert "query_string" in query._text_query_clause("*bot", allow_leading_wildcards=True)
    assert query._text_query_clause("acme") == {"simple_query_string": {"query": "acme", "fields": ["text"]}}


def test_post_filter_and_security_filters() -> None:
    assert query._build_post_filter() is None
    assert query._build_post_filter(object_types=["A", "B"]) == {"terms": {"object_type": ["A", "B"]}}
    combined = query._build_post_filter(
        object_type="A", property_filters={"tier": "gold", "": "x", "none": None}, visible_levels=("confidential",),
    )
    tier = combined["bool"]["filter"][1]["bool"]["should"]
    assert {"term": {"confidential_props.tier": "gold"}} in tier
    body = query.build_search_query(
        principal=_principal(), query_text="acme", allowed_object_types=["Customer"],
        selectable_props=["tier"], visible_levels=("confidential",),
    )
    assert {"terms": {"object_type": ["Customer"]}} in body["query"]["bool"]["filter"]
    assert set(body["aggs"]) == {"object_types", "prop_tier", "confidential_prop_tier"}


def test_property_facets_merge_the_visible_levels() -> None:
    aggregations = {
        "prop_tier": {"buckets": [{"key": "gold", "doc_count": 2}]},
        "confidential_prop_tier": {"buckets": [{"key": "gold", "doc_count": 1}, {"key": "silver", "doc_count": 4}]},
        "restricted_prop_tier": {"buckets": [{"key": "secret", "doc_count": 9}]},
    }
    merged = query._merge_property_facets(aggregations, ["tier", "none"], visible_levels=("confidential",))
    assert merged == {"tier": {"gold": 3, "silver": 4}}


def test_wildcard_text_cannot_address_another_field() -> None:
    clause = query._text_query_clause(
        "confidential_props.salary:[100000 TO *] OR (a && b) <x> *bot? \\", fields=["text"], allow_leading_wildcards=True
    )["query_string"]
    assert clause["fields"] == ["text"]
    assert clause["query"] == "confidential_props.salary\\:\\[100000 TO *\\] OR \\(a \\&\\& b\\) x *bot? \\\\"
    assert query._escape_query_string('a/b"c~d^e!f+g-h=i{j}k|l') == 'a\\/b\\"c\\~d\\^e\\!f\\+g\\-h\\=i\\{j\\}k\\|l'


def test_bulk_failures_are_the_refused_items() -> None:
    assert documents.bulk_failures({"errors": False, "items": [{"index": {"status": 201}}]}) == []
    assert documents.bulk_failures({"errors": True}) == []
    refused = {"_id": "Customer:acme:1", "status": 400, "error": {"type": "mapper_parsing_exception"}}
    response = {"errors": True, "items": [{"index": {"status": 201}}, {"index": refused}, {"index": "odd"}]}
    assert documents.bulk_failures(response) == [refused]


def test_struct_overlay_confidential_column_routed_out_of_public_text() -> None:
    doc = documents.build_search_document(
        object_type_name="Customer",
        tenant_id="acme",
        classification="internal",
        property_mapping={"id": "id", "profile": "profile_json"},
        property_types={
            "profile": {
                "kind": "struct",
                "properties": {
                    "city": {"column": "city"},
                    "ssn": {"column": "ssn_col"},
                    "note": "string",
                },
            }
        },
        property_classifications={"ssn_col": "confidential"},
        row={"__primaryKey": "1", "id": "1", "city": "Paris", "ssn_col": "999-00-1111", "profile_json": {}},
    )
    assert "999-00-1111" not in doc["text"]
    assert "999-00-1111" in doc.get("confidential_text", "")
    assert "Paris" in doc["text"]
    assert "ssn" not in doc.get("props", {}).get("profile", {})
    assert doc["props"]["profile"]["city"] == "Paris"
    assert doc["confidential_props"]["profile"]["ssn"] == "999-00-1111"
