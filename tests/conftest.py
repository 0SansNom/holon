"""Shared pytest fixtures for Holon.

Stack helpers (`jdoe_token`, `ontology_url`, …) are for integration tests.
Unit tests under ``tests/unit/`` should not need the compose stack.

Markers (see ``pytest.ini``):
- ``unit`` — no live stack
- ``integration`` — compose HTTP / local infra
- ``llm`` — real LLM spend (optional nightly / local; excluded from PR CI)
- ``soak`` — concurrent / burst Intelligence suite (nightly; excluded from default)
"""

from __future__ import annotations

import json
import os
import sys
import time
import urllib.error
import urllib.request
from pathlib import Path

import pytest

# Unit/integration helpers that call issue_token for users (walking_skeleton,
# auth unit tests) need this; production services must not set it.
os.environ.setdefault("HOLON_ALLOW_LOCAL_USER_MINT", "1")

IDENTITY = "http://localhost:8001"
CONNECTIVITY = "http://localhost:8002"
KNOWLEDGE = "http://localhost:8003"
EXPERIENCE = "http://localhost:8004"
AUTOMATION = "http://localhost:8005"
INTELLIGENCE = "http://localhost:8006"
OPENSEARCH = "http://localhost:9200"

TENANT_ID = "acme"
WORKSPACE_ID = "main"


def pytest_collection_modifyitems(config, items) -> None:
    """Auto-mark by path: ``tests/unit/`` → unit, ``tests/soak/`` → soak, else integration."""
    for item in items:
        path = Path(str(getattr(item, "path", item.fspath)))
        if "unit" in path.parts:
            item.add_marker(pytest.mark.unit)
            continue
        if "soak" in path.parts:
            item.add_marker(pytest.mark.soak)
            item.add_marker(pytest.mark.integration)
            continue
        markers = {m.name for m in item.iter_markers()}
        if "llm" in markers:
            # LLM suite is its own slice; still integration in practice.
            item.add_marker(pytest.mark.integration)
            continue
        if "unit" not in markers:
            item.add_marker(pytest.mark.integration)


def ontology_url(path: str = "") -> str:
    """Knowledge Ontology surface: `/api/ontologies/{workspace}/…`."""
    suffix = path if path.startswith("/") else f"/{path}" if path else ""
    return f"{KNOWLEDGE}/api/ontologies/{WORKSPACE_ID}{suffix}"


def holon_url(path: str = "") -> str:
    """Knowledge Holon-native surface: `/api/holon/…`."""
    suffix = path if path.startswith("/") else f"/{path}" if path else ""
    return f"{KNOWLEDGE}/api/holon{suffix}"


def resync_and_wait_for_instance(
    *,
    token: str,
    dataset: str,
    object_type: str,
    instance_id: str = "1",
    timeout: float = 30,
) -> dict:
    """Re-sync so catalog materializes the ObjectType, then wait for a serving-store row."""
    status, result = _request("POST", f"{CONNECTIVITY}/sync", token=token, body={"dataset": dataset})
    assert status == 200, result
    deadline = time.monotonic() + timeout
    last = None
    while time.monotonic() < deadline:
        status, body = _request("GET", ontology_url(f"/objects/{object_type}/{instance_id}"), token=token)
        last = (status, body)
        if status == 200:
            return body
        time.sleep(1)
    pytest.fail(f"serving store never materialized {object_type}/{instance_id}: {last}")


def as_items(body):
    """Normalize collection responses to a list of instances."""
    if isinstance(body, list):
        return body
    if isinstance(body, dict):
        if "data" in body and isinstance(body["data"], list):
            return body["data"]
        if "items" in body:
            return body["items"]
    return body


def _is_pure_object_page(body) -> bool:
    return (
        isinstance(body, dict)
        and "data" in body
        and "nextPageToken" in body
        and "pageSize" in body
        and "relation" not in body
    )


def _request(
    method: str,
    url: str,
    *,
    token: str | None = None,
    body: dict | None = None,
    timeout: float = 30,
    unwrap_pages: bool = True,
    raw: bool = False,
):
    """HTTP helper. ``raw`` returns the body bytes (export downloads).

    ``unwrap_pages`` collapses an object page to its ``data`` list. Callers
    that assert on the page envelope pass ``unwrap_pages=False``.
    """
    data = json.dumps(body).encode() if body is not None else None
    req = urllib.request.Request(url, data=data, method=method)
    req.add_header("Content-Type", "application/json")
    if token:
        req.add_header("Authorization", f"Bearer {token}")
    try:
        with urllib.request.urlopen(req, timeout=timeout) as response:
            status, content = response.status, response.read()
    except urllib.error.HTTPError as exc:
        status, content = exc.code, exc.read()
    if raw:
        return status, content
    payload = json.loads(content)
    if unwrap_pages and _is_pure_object_page(payload):
        return status, payload["data"]
    return status, payload


def _dotenv(name: str) -> str:
    value = os.environ.get(name, "").strip()
    if value:
        return value
    env_path = Path(__file__).resolve().parents[1] / ".env"
    if not env_path.exists():
        return ""
    prefix = f"{name}="
    for line in env_path.read_text().splitlines():
        if line.startswith(prefix):
            return line.split("=", 1)[1].strip().strip('"').strip("'")
    return ""


def _token_for(principal_urn: str, *, deadline_seconds: float = 60, client_secret: str | None = None) -> str:
    deadline = time.monotonic() + deadline_seconds
    local_name = principal_urn.rsplit(":", 1)[-1]
    secret = client_secret if client_secret is not None else f"{local_name}-dev-secret"
    while time.monotonic() < deadline:
        status, body = _request(
            "POST", f"{IDENTITY}/token",
            body={"principal_urn": principal_urn, "client_secret": secret},
        )
        if status == 200:
            return body["access_token"]
        time.sleep(1.5)
    pytest.fail(f"could not mint a token for {principal_urn}")


def _unique_name(prefix: str) -> str:
    return f"{prefix}_{int(time.time() * 1000)}"


def _clear_app_modules() -> None:
    for key in [key for key in sys.modules if key == "app" or key.startswith("app.")]:
        del sys.modules[key]


def _clear_magicmock_third_party() -> None:
    """Drop stand-in modules so a later file can import the real package.

    White-box tests plant ``MagicMock()`` or empty ``types.ModuleType`` under
    names like ``httpx``. Those survive across collection and break FastAPI
    TestClient (needs a real ``httpx.Response``).
    """
    from unittest.mock import MagicMock

    for name in ("httpx", "asyncpg", "anthropic", "joblib", "httpcore"):
        mod = sys.modules.get(name)
        if mod is None:
            continue
        if isinstance(mod, MagicMock) or getattr(mod, "__file__", None) is None:
            del sys.modules[name]


# Per-file snapshot of whatever `app`/`app.*` stubs that file's own module-level
# code left in `sys.modules` right after it was imported/collected.
_app_module_snapshots: dict = {}


def pytest_collectstart(collector) -> None:
    """Several test files stub `sys.modules["app"...]` with lightweight fakes."""
    _clear_app_modules()
    _clear_magicmock_third_party()


def pytest_itemcollected(item) -> None:
    """Collection fully finishes for every file before any test runs."""
    path = item.path
    if path not in _app_module_snapshots:
        _app_module_snapshots[path] = {
            key: module for key, module in sys.modules.items() if key == "app" or key.startswith("app.")
        }


def pytest_runtest_setup(item) -> None:
    snapshot = _app_module_snapshots.get(item.path)
    if snapshot is not None:
        _clear_app_modules()
        sys.modules.update(snapshot)


_DB_PASSWORD = os.environ.get("POSTGRES_PASSWORD", "holon12345")
_ACTION_FIXTURE_PROPERTIES = ["account_closed", "account_closed_reason"]


async def _reopen_fixture_customers() -> None:
    import asyncpg

    source = await asyncpg.connect(f"postgresql://holon:{_DB_PASSWORD}@localhost:5432/source_erp")
    try:
        await source.execute("UPDATE customers SET account_closed = false WHERE account_closed")
    finally:
        await source.close()
    knowledge = await asyncpg.connect(f"postgresql://holon:{_DB_PASSWORD}@localhost:5432/holon_knowledge")
    try:
        async with knowledge.transaction():
            await knowledge.execute(
                "DELETE FROM object_instance_edit WHERE tenant_id = $1 AND object_type = 'Customer' "
                "AND property_name = ANY($2::text[])",
                TENANT_ID, _ACTION_FIXTURE_PROPERTIES,
            )
            await knowledge.execute(
                "UPDATE object_instance SET data = jsonb_set(data, '{account_closed}', 'false') "
                "WHERE tenant_id = $1 AND object_type = 'Customer' AND data->'account_closed' = 'true'::jsonb",
                TENANT_ID,
            )
    finally:
        await knowledge.close()


@pytest.fixture(scope="session", autouse=True)
def reopen_fixture_customers(request) -> None:
    """closeAccount tests close fixed seed customers for good, in Knowledge
    and in the source ERP. Reopen them first, so the suite also passes on a
    stack it has already run against."""
    if not any("integration" in item.path.parts for item in request.session.items):
        return
    import asyncio

    asyncio.run(_reopen_fixture_customers())


@pytest.fixture(scope="session")
def jdoe_token() -> str:
    return _token_for(f"hl:{TENANT_ID}:global:user:jdoe")


@pytest.fixture(scope="session")
def msmith_token() -> str:
    return _token_for(f"hl:{TENANT_ID}:global:user:msmith")


@pytest.fixture(scope="session")
def tenant_admin_token() -> str:
    """Bootstrap principal. Creating people requires tenant#approve, which this account holds."""
    local = _dotenv("HOLON_BOOTSTRAP_ADMIN_LOCAL_NAME") or "admin"
    secret = _dotenv("HOLON_BOOTSTRAP_ADMIN_SECRET")
    if not secret:
        pytest.fail("HOLON_BOOTSTRAP_ADMIN_SECRET is required to act as tenant admin")
    return _token_for(f"hl:{TENANT_ID}:global:user:{local}", client_secret=secret)


@pytest.fixture(scope="session")
def kenji_token() -> str:
    return _token_for(f"hl:{TENANT_ID}:global:user:kenji")


@pytest.fixture(scope="session")
def alice_token() -> str:
    return _token_for(f"hl:{TENANT_ID}:global:user:alice")


def _sync_dataset(token: str, dataset: str) -> dict:
    """Sync one seeded dataset and require the catalog urn Connectivity returns."""
    status, result = _request(
        "POST",
        f"{CONNECTIVITY}/sync",
        token=token,
        body={"dataset": dataset},
        timeout=60,
        unwrap_pages=False,
    )
    assert status == 200, result
    assert result["dataset_urn"] == f"hl:{TENANT_ID}:{WORKSPACE_ID}:dataset:{dataset}"
    return result


@pytest.fixture(scope="session")
def orders_synced(jdoe_token: str) -> dict:
    return _sync_dataset(jdoe_token, "orders")


@pytest.fixture(scope="session")
def customers_synced(jdoe_token: str) -> dict:
    return _sync_dataset(jdoe_token, "customers")
