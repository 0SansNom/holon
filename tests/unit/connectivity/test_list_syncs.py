"""`GET /syncs` is bounded and pages by id."""

from __future__ import annotations

import os
import sys
from pathlib import Path

import pytest

os.environ.setdefault("HOLON_TENANT_ID", "acme")
os.environ.setdefault("HOLON_WORKSPACE_ID", "main")
os.environ.setdefault("HOLON_JWT_SECRET", "unit-test-secret")
os.environ.setdefault("HOLON_DB_URL", "postgresql://holon:holon@localhost:5432/holon_connectivity")
os.environ.setdefault("HOLON_KNOWLEDGE_URL", "http://localhost:8003")
os.environ.setdefault("HOLON_KAFKA_BOOTSTRAP", "localhost:9092")
os.environ.setdefault("HOLON_SPICEDB_URL", "http://localhost:8443")
os.environ.setdefault("HOLON_SPICEDB_PRESHARED_KEY", "change-me")
os.environ.setdefault("HOLON_OPA_URL", "http://localhost:8181")
os.environ.setdefault("HOLON_ICEBERG_CATALOG_URI", "http://localhost:8181")
os.environ.setdefault("HOLON_ICEBERG_WAREHOUSE", "s3://holon-warehouse/")
os.environ.setdefault("HOLON_S3_ENDPOINT", "http://localhost:9000")
os.environ.setdefault("AWS_ACCESS_KEY_ID", "holon")
os.environ.setdefault("AWS_SECRET_ACCESS_KEY", "holon")
os.environ.setdefault("AWS_REGION", "us-east-1")

ROOT = Path(__file__).resolve().parents[3]
sys.path.insert(0, str(ROOT / "libs"))
sys.path.insert(0, str(ROOT / "services" / "connectivity"))

from fastapi import FastAPI  # noqa: E402
from fastapi.testclient import TestClient  # noqa: E402

from app import deps  # noqa: E402
from app.routers import sync as sync_routes  # noqa: E402

pytestmark = pytest.mark.unit


class _Pool:
    def __init__(self) -> None:
        self.calls: list[tuple] = []

    async def fetch(self, sql: str, *args):
        self.calls.append((sql, args))
        return [{"id": 7}]


class _Principal:
    tenant_id = "acme"


@pytest.fixture
def client(monkeypatch):
    pool = _Pool()

    async def allow(*args, **kwargs):
        return None

    monkeypatch.setattr(deps, "pool", pool)
    monkeypatch.setattr(sync_routes, "_authorize_workspace", allow)
    app = FastAPI()
    app.include_router(sync_routes.router)
    app.dependency_overrides[deps.current_principal] = lambda: _Principal()
    return TestClient(app), pool


def test_default_page_is_bounded(client) -> None:
    http, pool = client
    assert http.get("/syncs").json() == [{"id": 7}]
    sql, args = pool.calls[0]
    assert "LIMIT $3" in sql and "ORDER BY id DESC" in sql
    assert args == ("acme", None, 100)


def test_next_page_starts_before_the_given_id(client) -> None:
    http, pool = client
    http.get("/syncs", params={"limit": 10, "beforeId": 500})
    assert pool.calls[0][1] == ("acme", 500, 10)


def test_limit_is_capped(client) -> None:
    http, _pool = client
    assert http.get("/syncs", params={"limit": 5000}).status_code == 422
