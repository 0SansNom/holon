"""Unit tests for holon_osdk schema parsing (no HTTP)."""

from __future__ import annotations

import pytest

from holon_osdk.schema import PropertyType, _parse_property_type


def test_parse_value_type() -> None:
    pt = _parse_property_type({"kind": "value_type", "value_type": "String"})
    assert pt == PropertyType(kind="value_type", value_type="String")


def test_parse_shared_property_type() -> None:
    pt = _parse_property_type({"kind": "shared_property_type", "shared_property_type": "Email"})
    assert pt.kind == "shared_property_type"
    assert pt.shared_property_type == "Email"


def test_parse_struct_and_array() -> None:
    pt = _parse_property_type(
        {
            "kind": "array",
            "element": {
                "kind": "struct",
                "properties": {
                    "label": {"kind": "value_type", "value_type": "String"},
                    "score": {"kind": "value_type", "value_type": "Double"},
                },
            },
        }
    )
    assert pt.kind == "array"
    assert pt.element is not None
    assert pt.element.kind == "struct"
    assert set(pt.element.properties) == {"label", "score"}
    assert pt.element.properties["label"].value_type == "String"


def test_parse_unknown_kind_raises() -> None:
    with pytest.raises(ValueError, match="unknown property_types kind"):
        _parse_property_type({"kind": "map"})


def test_fetch_schema_skips_actions_declared_on_an_interface(monkeypatch) -> None:
    from holon_osdk import schema

    responses = {
        "/objectTypes": [],
        "/valueTypes": [],
        "/sharedPropertyTypes": [],
        "/linkTypes": [],
        "/interfaceTypes": [],
        "/api/holon/actions": [{"name": "Customer.hold"}, {"name": "Holdable.release"}],
        "/api/holon/actions/Customer.hold": {
            "name": "Customer.hold", "target_object_type": "Customer", "description": "", "parameters": [],
        },
        "/api/holon/actions/Holdable.release": {
            "name": "Holdable.release", "target_object_type": None, "description": "", "parameters": [],
        },
    }

    class FakeClient:
        def __init__(self, **_: object) -> None:
            pass

        def request(self, method: str, url: str, token: str):
            path = url.removeprefix("http://k")
            key = path if path.startswith("/api/holon/") else path.rsplit("/", 1)[-1].join(["/", ""])
            return 200, responses[key]

    monkeypatch.setattr(schema, "HolonClient", FakeClient)
    result = schema.fetch_schema(knowledge_url="http://k", token="t")

    assert [a.name for a in result.action_types] == ["Customer.hold"]
    schema.validate_identifiers(result)
