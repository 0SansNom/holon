"""Whole-ontology versions: every governed change is a numbered snapshot."""

from __future__ import annotations

import uuid

from conftest import _request, ontology_url


def _versions(token: str) -> list[dict]:
    status, versions = _request("GET", ontology_url("/versions"), token=token)
    assert status == 200, versions
    return versions


def _set_display_name(token: str, value: str) -> None:
    status, body = _request(
        "PUT", ontology_url("/linkTypes/SupportTicket.customer"), token=token,
        body={"source_display_name": value},
    )
    assert status == 200, body


def test_a_change_records_one_version_with_its_diff(jdoe_token: str, msmith_token: str) -> None:
    before = _versions(jdoe_token)
    assert before, "a baseline is recorded at startup"
    status, base = _request("GET", ontology_url(f"/versions/{before[0]['version']}"), token=jdoe_token)
    assert status == 200, base
    original = base["snapshot"]["relation_types"]["SupportTicket.customer"]["source_display_name"]
    label = f"Ticket {uuid.uuid4().hex[:6]}"

    _set_display_name(msmith_token, label)
    _set_display_name(msmith_token, label)  # no-op: same content, no new version

    after = _versions(jdoe_token)
    assert after[0]["version"] == before[0]["version"] + 1, after[:2]
    assert after[0]["changes"] == {
        "relation_types": {"added": [], "removed": [], "changed": {"SupportTicket.customer": ["source_display_name"]}},
    }

    new = after[0]["version"]
    status, snapshot = _request("GET", ontology_url(f"/versions/{new}"), token=jdoe_token)
    assert status == 200, snapshot
    assert snapshot["snapshot"]["relation_types"]["SupportTicket.customer"]["source_display_name"] == label
    assert "Customer" in snapshot["snapshot"]["object_types"]

    _set_display_name(msmith_token, original)
    status, diff = _request("GET", ontology_url(f"/versions/{before[0]['version']}/diff/{new + 1}"), token=jdoe_token)
    assert status == 200, diff
    assert "SupportTicket.customer" not in diff["changes"].get("relation_types", {}).get("changed", {}), diff


def test_unknown_version_is_404(jdoe_token: str) -> None:
    status, body = _request("GET", ontology_url("/versions/999999"), token=jdoe_token)
    assert status == 404, body
    status, body = _request("GET", ontology_url("/versions/1/diff/999999"), token=jdoe_token)
    assert status == 404, body
