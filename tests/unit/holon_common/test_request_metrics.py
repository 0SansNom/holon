"""Request metrics count unhandled 500s and keep unmatched paths in one series."""

from __future__ import annotations

import uuid

import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient
from prometheus_client import REGISTRY

from holon_common.errors import install_error_handlers
from holon_common.observability import UNMATCHED_PATH, instrument_metrics

pytestmark = pytest.mark.unit


def _count(service: str, path: str, status: str) -> float:
    value = REGISTRY.get_sample_value(
        "http_requests_total",
        {"service": service, "method": "GET", "path": path, "status": status},
    )
    return value or 0.0


def _app(service: str) -> FastAPI:
    app = FastAPI()
    install_error_handlers(app, service_name=service)
    instrument_metrics(app, service_name=service)

    @app.get("/boom/{item_id}")
    async def boom(item_id: str) -> dict:
        raise RuntimeError("unhandled")

    @app.get("/ok")
    async def ok() -> dict:
        return {"ok": True}

    return app


def test_unhandled_exception_is_counted_as_500() -> None:
    service = f"svc-{uuid.uuid4().hex[:8]}"
    client = TestClient(_app(service), raise_server_exceptions=False)
    response = client.get("/boom/1")
    assert response.status_code == 500
    assert _count(service, "/boom/{item_id}", "500") == 1.0


def test_unmatched_paths_share_one_label() -> None:
    service = f"svc-{uuid.uuid4().hex[:8]}"
    client = TestClient(_app(service))
    for _ in range(3):
        assert client.get(f"/x-{uuid.uuid4()}").status_code == 404
    assert _count(service, UNMATCHED_PATH, "404") == 3.0
    assert client.get("/ok").status_code == 200
    assert _count(service, "/ok", "200") == 1.0
