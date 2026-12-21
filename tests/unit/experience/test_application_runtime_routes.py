"""Application runtime routes against a mocked Knowledge: paging, encoding, bodies."""

from __future__ import annotations

import asyncio
import json
import os
import sys
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock

import httpx
import pytest

os.environ.setdefault("HOLON_TENANT_ID", "acme")
os.environ.setdefault("HOLON_WORKSPACE_ID", "main")
os.environ.setdefault("HOLON_JWT_SECRET", "unit-test-jwt-secret-must-be-long")
os.environ.setdefault("HOLON_DB_URL", "postgresql://holon:holon@localhost:5432/holon_experience")
os.environ.setdefault("HOLON_KAFKA_BOOTSTRAP", "localhost:9092")
os.environ.setdefault("HOLON_IDENTITY_URL", "http://localhost:8001")
os.environ.setdefault("HOLON_CONNECTIVITY_URL", "http://localhost:8002")
os.environ.setdefault("HOLON_KNOWLEDGE_URL", "http://localhost:8003")
os.environ.setdefault("HOLON_INTELLIGENCE_URL", "http://localhost:8004")
os.environ.setdefault("HOLON_AUTOMATION_URL", "http://localhost:8005")
os.environ.setdefault("HOLON_SPICEDB_URL", "http://localhost:8443")
os.environ.setdefault("HOLON_SPICEDB_PRESHARED_KEY", "change-me")
os.environ.setdefault("HOLON_OPA_URL", "http://localhost:8181")

REPO = Path(__file__).resolve().parents[3]
sys.path.insert(0, str(REPO / "libs"))
sys.path.insert(0, str(REPO / "services" / "experience"))

from fastapi import FastAPI  # noqa: E402
from fastapi.testclient import TestClient  # noqa: E402

from holon_common import Principal, install_error_handlers  # noqa: E402

from app import application_builder, deps  # noqa: E402
from app.routers import applications  # noqa: E402
from app.routers.applications import dashboard  # noqa: E402

DEFINITION = {
    "surfaces": [
        {"type": "objectApp", "objectType": "Customer", "route": "/apps/crm"},
        {
            "type": "dashboard",
            "route": "/apps/crm/dashboard",
            "widgets": [
                {"component": "kpi", "objectType": "Customer", "label": "Customers"},
                {"component": "table", "objectType": "Customer", "label": "Rows"},
            ],
        },
        {
            "type": "form",
            "route": "/apps/crm/limit",
            "action": "Customer.setLimit",
            "fields": [{"name": "limit", "type": "integer", "required": True}],
        },
    ],
    "actionRefs": [{"action": "Customer.setLimit", "riskClass": "low"}],
}


class Knowledge:
    """Customer list served in pages of two rows, keyed by pageToken."""

    def __init__(self, total: int = 5) -> None:
        self.calls: list[httpx.Request] = []
        self.total = total

    def __call__(self, request: httpx.Request) -> httpx.Response:
        self.calls.append(request)
        if request.method == "POST":
            return httpx.Response(200, json={"status": "applied"})
        if request.url.path.endswith("/objects/Customer"):
            start = int(request.url.params.get("pageToken") or 0)
            rows = [{"id": i} for i in range(start, min(start + 2, self.total))]
            token = str(start + 2) if start + 2 < self.total else None
            return httpx.Response(200, json={"data": rows, "nextPageToken": token, "pageSize": 2})
        return httpx.Response(200, json={"id": "x"})


@pytest.fixture
def knowledge(monkeypatch):
    upstream = Knowledge()
    deps.client = httpx.AsyncClient(transport=httpx.MockTransport(upstream))
    deps.breakers.clear()
    deps.authz = SimpleNamespace(authorize=AsyncMock(return_value=SimpleNamespace(allowed=True, reason="ok")))
    promoted = {"name": "crm", "urn": "hl:acme:main:application:crm", "version": 1, "status": "promoted",
                "definition": DEFINITION}
    monkeypatch.setattr(application_builder, "get_application", AsyncMock(return_value=promoted))
    yield upstream
    asyncio.run(deps.client.aclose())


@pytest.fixture
def client(knowledge) -> TestClient:
    app = FastAPI()
    install_error_handlers(app, service_name="experience-test")
    app.include_router(applications.router)
    app.dependency_overrides[deps.current_principal] = lambda: Principal(
        urn="hl:acme:global:user:jdoe", type="user", tenant_id="acme", display_name="Jane"
    )
    return TestClient(app)


def test_kpi_counts_every_page_and_table_flags_truncation(client, knowledge) -> None:
    widgets = client.get("/api/applications/crm/dashboard").json()["widgets"]
    assert widgets[0] == {"label": "Customers", "component": "kpi", "value": 5, "truncated": False, "objectSet": None}
    assert len(widgets[1]["rows"]) == 2 and widgets[1]["truncated"] is True


def test_kpi_says_when_it_stopped_before_the_last_page(client, knowledge, monkeypatch) -> None:
    monkeypatch.setattr(dashboard, "_KPI_MAX_PAGES", 2)
    kpi = client.get("/api/applications/crm/dashboard").json()["widgets"][0]
    assert kpi["value"] == 4 and kpi["truncated"] is True


def test_object_app_list_returns_a_page_and_forwards_the_token(client, knowledge) -> None:
    first = client.get("/api/applications/crm/data").json()
    assert first == {"data": [{"id": 0}, {"id": 1}], "nextPageToken": "2"}
    second = client.get("/api/applications/crm/data", params={"pageToken": first["nextPageToken"]}).json()
    assert second["data"] == [{"id": 2}, {"id": 3}]
    assert knowledge.calls[-1].url.params["pageToken"] == "2"


def test_detail_and_action_encode_the_instance_id(client, knowledge) -> None:
    client.get("/api/applications/crm/data/a%3Fb%23c")
    assert knowledge.calls[-1].url.raw_path == b"/api/ontologies/main/objects/Customer/a%3Fb%23c"
    client.post("/api/applications/crm/data/a%3Fb/actions/setLimit", json={"reason": "r", "parameters": {}})
    assert knowledge.calls[-1].url.raw_path == b"/api/ontologies/main/objects/Customer/a%3Fb/actions/Customer.setLimit"


def test_action_rejects_a_non_object_body(client, knowledge) -> None:
    response = client.post("/api/applications/crm/data/1/actions/setLimit", json=[1, 2])
    assert response.status_code == 400
    assert not any(call.method == "POST" for call in knowledge.calls)


def test_form_submission_is_sent_as_reason_and_parameters(client, knowledge) -> None:
    response = client.post("/api/applications/crm/form/7", json={"limit": 5})
    assert response.status_code == 200
    sent = json.loads(knowledge.calls[-1].content)
    assert sent == {"reason": "submitted from application 'crm' form", "parameters": {"limit": 5}}
    assert knowledge.calls[-1].url.raw_path == b"/api/ontologies/main/objects/Customer/7/actions/setLimit"


def test_form_rejects_boolean_for_integer_and_non_object_body(client, knowledge) -> None:
    assert client.post("/api/applications/crm/form/7", json={"limit": True}).status_code == 400
    assert client.post("/api/applications/crm/form/7", content=b"not json").status_code == 400
