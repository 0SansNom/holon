"""Home-workspace authorization, definition names, and renames that follow
the property everywhere it is used."""

from __future__ import annotations

import uuid

from conftest import _request, ontology_url


def _publish(token: str, object_type: str, version: int) -> tuple[int, dict]:
    return _request("POST", ontology_url(f"/objectTypes/{object_type}/versions/{version}/publish"), token=token)


def test_governance_is_authorized_on_the_type_s_own_workspace(jdoe_token: str) -> None:
    """jdoe edits workspace `main`, which owns SupportTicket. Naming another
    workspace in the request neither blocks nor grants anything."""
    url = ontology_url("/objectTypes/SupportTicket/versions") + "?workspaceId=somewhere-else"
    status, draft = _request("POST", url, token=jdoe_token, body={"description": "home workspace check"})
    assert status == 201, draft
    status, body = _publish(jdoe_token, "SupportTicket", draft["version"])
    assert status == 403, body


def test_definition_names_must_survive_urns(msmith_token: str) -> None:
    status, body = _request(
        "POST", ontology_url("/interfaceTypes"), token=msmith_token,
        body={"name": "Has Spaces", "required_properties": []},
    )
    assert status == 400, body
    assert "invalid interface name" in body["detail"], body


def test_rename_follows_the_property_into_links_and_object_sets(msmith_token: str) -> None:
    set_name = f"TicketsOfOne{uuid.uuid4().hex[:6]}"
    status, created = _request(
        "POST", ontology_url("/objectSets"), token=msmith_token,
        body={
            "name": set_name, "object_type": "SupportTicket",
            "definition": {"all": [{"property": "customerId", "op": "eq", "value": 1}]},
        },
    )
    assert status == 201, created
    any_set = f"TicketsOfAny{uuid.uuid4().hex[:6]}"
    status, created = _request(
        "POST", ontology_url("/objectSets"), token=msmith_token,
        body={
            "name": any_set, "object_type": "SupportTicket",
            "definition": {"any": [{"property": "customerId", "op": "eq", "value": 1}]},
        },
    )
    assert status == 201, created
    action_name = f"SupportTicket.guarded{uuid.uuid4().hex[:6]}"
    status, created = _request(
        "POST", ontology_url("/actionTypes"), token=msmith_token,
        body={
            "name": action_name, "target_object_type": "SupportTicket", "required_permission": "write",
            "risk_level": "low", "description": "criterion follows renames",
            "edits": [{"property": "touched", "source": "literal", "value": True}],
            "submission_criteria": [{"any": [{"property": "customerId", "operator": "gt", "value": 0}]}],
        },
    )
    assert status == 201, created

    def _rename(old: str, new: str) -> None:
        status, draft = _request(
            "POST", ontology_url(f"/objectTypes/SupportTicket/properties/{old}/rename"),
            token=msmith_token, body={"new_name": new},
        )
        assert status == 200, draft
        assert draft["renamed_properties"] == {old: new}, draft
        status, published = _publish(msmith_token, "SupportTicket", draft["version"])
        assert status == 200, published

    _rename("customerId", "clientId")
    try:
        status, relation = _request("GET", ontology_url("/linkTypes/SupportTicket.customer"), token=msmith_token)
        assert relation["source_property"] == "clientId", relation
        status, obj_set = _request("GET", ontology_url(f"/objectSets/{set_name}"), token=msmith_token)
        assert obj_set["definition"]["all"][0]["property"] == "clientId", obj_set
        status, obj_set = _request("GET", ontology_url(f"/objectSets/{any_set}"), token=msmith_token)
        assert obj_set["definition"] == {"any": [{"property": "clientId", "op": "eq", "value": 1}]}, obj_set
        status, action = _request("GET", ontology_url(f"/actionTypes/{action_name}"), token=msmith_token)
        assert status == 200, action
        assert action["submission_criteria"] == [
            {"any": [{"property": "clientId", "operator": "gt", "value": 0}]}
        ], action
        status, linked = _request("GET", ontology_url("/objects/SupportTicket"), token=msmith_token)
        assert status == 200, linked
    finally:
        _rename("clientId", "customerId")
    status, relation = _request("GET", ontology_url("/linkTypes/SupportTicket.customer"), token=msmith_token)
    assert relation["source_property"] == "customerId", relation
