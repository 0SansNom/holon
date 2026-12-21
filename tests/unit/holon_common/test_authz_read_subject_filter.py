"""read_relationships can filter on the subject instead of reading a whole resource."""

from __future__ import annotations

import asyncio
import json
import sys
from pathlib import Path

import httpx

sys.path.insert(0, str(Path(__file__).resolve().parents[3] / "libs"))

from holon_common.authz import PermissionClient  # noqa: E402
from holon_common.spicedb_id import spicedb_object_id  # noqa: E402


def _read(**kwargs) -> dict:
    seen: list[dict] = []

    def handle(request: httpx.Request) -> httpx.Response:
        seen.append(json.loads(request.content)["relationshipFilter"])
        return httpx.Response(200, text="")

    client = PermissionClient("http://spicedb", "key", "http://opa")
    client._client = httpx.AsyncClient(transport=httpx.MockTransport(handle))
    asyncio.run(client.read_relationships(**kwargs))
    return seen[0]


def test_subject_filter_without_resource_id() -> None:
    urn = "hl:acme:global:user:ada"
    flt = _read(resource_type="workspace", subject_urn=urn)
    assert flt == {
        "resourceType": "workspace",
        "optionalSubjectFilter": {"subjectType": "principal", "optionalSubjectId": spicedb_object_id(urn)},
    }


def test_resource_filter_is_unchanged() -> None:
    ws = "hl:acme:global:workspace:main"
    flt = _read(resource_type="workspace", resource_urn=ws, relation="viewer")
    assert flt == {"resourceType": "workspace", "optionalResourceId": spicedb_object_id(ws), "optionalRelation": "viewer"}
