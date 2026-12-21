"""Experience BFF relay: encoded paths, per-upstream breakers, timeouts, JSON bodies."""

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

from starlette.requests import Request  # noqa: E402

from holon_common import HolonError, Principal  # noqa: E402

from app import application_builder, deps  # noqa: E402


def _request(method: str, raw_path: bytes, *, body: bytes = b"", with_raw: bool = True) -> Request:
    from urllib.parse import unquote

    scope = {
        "type": "http",
        "method": method,
        "path": unquote(raw_path.decode()),
        "query_string": b"",
        "headers": [(b"content-type", b"application/json")],
    }
    if with_raw:
        scope["raw_path"] = raw_path
    sent = False

    async def receive() -> dict:
        nonlocal sent
        if sent:
            return {"type": "http.disconnect"}
        sent = True
        return {"type": "http.request", "body": body, "more_body": False}

    return Request(scope, receive)


@pytest.fixture
def upstream():
    """Route every upstream call to a recorder; tests set `.reply`."""
    calls: list[httpx.Request] = []
    state = SimpleNamespace(calls=calls, reply=lambda request: httpx.Response(200, json={"ok": True}))

    def handler(request: httpx.Request) -> httpx.Response:
        calls.append(request)
        return state.reply(request)

    deps.client = httpx.AsyncClient(transport=httpx.MockTransport(handler))
    deps.breakers.clear()
    yield state
    asyncio.run(deps.client.aclose())
    deps.breakers.clear()


def test_relay_keeps_encoded_identifier_segments(upstream) -> None:
    request = _request("POST", b"/api/knowledge/objects/Customer/x%2F..%2F9/actions/A")
    response = asyncio.run(deps._relay(deps.KNOWLEDGE_URL, "objects/Customer/x/../9/actions/A", request))
    assert response.status_code == 200
    assert upstream.calls[0].url.raw_path == b"/objects/Customer/x%2F..%2F9/actions/A"


def test_relay_keeps_encoded_question_mark(upstream) -> None:
    request = _request("POST", b"/api/connectivity/sources/prod%3Fx/disable")
    asyncio.run(deps._relay(deps.CONNECTIVITY_URL, "sources/prod?x/disable", request))
    assert upstream.calls[0].url.raw_path == b"/sources/prod%3Fx/disable"


def test_relay_without_raw_path_encodes_each_decoded_segment(upstream) -> None:
    request = _request("GET", b"/api/connectivity/sources/prod%3Fx", with_raw=False)
    asyncio.run(deps._relay(deps.CONNECTIVITY_URL, "sources/prod?x", request))
    assert upstream.calls[0].url.raw_path == b"/sources/prod%3Fx"


def test_relay_rejects_dot_segments(upstream) -> None:
    request = _request("GET", b"/api/knowledge/objects/../admin")
    with pytest.raises(HolonError) as exc:
        asyncio.run(deps._relay(deps.KNOWLEDGE_URL, "objects/../admin", request))
    assert exc.value.status_code == 400
    assert upstream.calls == []


def test_relay_maps_timeout_to_504_and_transport_error_to_502(upstream) -> None:
    def timeout(request: httpx.Request) -> httpx.Response:
        raise httpx.ReadTimeout("slow", request=request)

    upstream.reply = timeout
    response = asyncio.run(deps._relay(deps.KNOWLEDGE_URL, "objects/Customer", _request("GET", b"/api/knowledge/objects/Customer")))
    assert response.status_code == 504

    def refused(request: httpx.Request) -> httpx.Response:
        raise httpx.ConnectError("refused", request=request)

    upstream.reply = refused
    response = asyncio.run(deps._relay(deps.KNOWLEDGE_URL, "objects/Customer", _request("GET", b"/api/knowledge/objects/Customer")))
    assert response.status_code == 502
    assert json.loads(response.body)["detail"].startswith("upstream unreachable")


def test_one_failing_upstream_does_not_open_the_breaker_of_another(upstream) -> None:
    def reply(request: httpx.Request) -> httpx.Response:
        if request.url.port == 8004:
            raise httpx.ConnectError("down", request=request)
        return httpx.Response(200, json={"ok": True})

    upstream.reply = reply
    for _ in range(5):
        asyncio.run(deps._relay(deps.INTELLIGENCE_URL, "tools", _request("GET", b"/api/intelligence/tools")))
    blocked = asyncio.run(deps._relay(deps.INTELLIGENCE_URL, "tools", _request("GET", b"/api/intelligence/tools")))
    assert blocked.status_code == 503
    login = asyncio.run(deps._relay(deps.IDENTITY_URL, "login", _request("POST", b"/api/identity/login")))
    assert login.status_code == 200


@pytest.mark.parametrize(
    ("method", "path", "long"),
    [
        ("POST", "sync", True),
        ("POST", "pipelines/orders/run", True),
        ("POST", "sessions/hl:acme:main:session:1/turns", True),
        ("POST", "ask", True),
        ("GET", "sync", False),
        ("POST", "sources/x/disable", False),
    ],
)
def test_relay_timeout_is_long_only_for_synchronous_operations(method: str, path: str, long: bool) -> None:
    expected = deps._LONG_TIMEOUT_SECONDS if long else deps._TIMEOUT_SECONDS
    assert deps._relay_timeout(method, path) == expected


def test_relay_passes_long_timeout_to_upstream_call(upstream) -> None:
    asyncio.run(deps._relay(deps.CONNECTIVITY_URL, "sync", _request("POST", b"/api/connectivity/sync")))
    assert upstream.calls[0].extensions["timeout"]["read"] == deps._LONG_TIMEOUT_SECONDS


def test_get_json_reports_timeout_as_504(upstream) -> None:
    def timeout(request: httpx.Request) -> httpx.Response:
        raise httpx.ReadTimeout("slow", request=request)

    upstream.reply = timeout
    status, body = asyncio.run(deps._get_json(f"{deps.KNOWLEDGE_URL}/x"))
    assert status == 504 and "timed out" in body["detail"]


@pytest.mark.parametrize("body", [b"[1, 2]", b"not json", b'"text"'])
def test_json_object_rejects_non_object_bodies(body: bytes) -> None:
    with pytest.raises(HolonError) as exc:
        asyncio.run(deps._json_object(_request("POST", b"/x", body=body)))
    assert exc.value.status_code == 400


def test_seg_encodes_separators() -> None:
    assert deps._seg("x/../9?a#b") == "x%2F..%2F9%3Fa%23b"
    assert deps._seg(12) == "12"


def _principal() -> Principal:
    return Principal(urn="hl:acme:global:user:jdoe", type="user", tenant_id="acme", display_name="Jane")


def _app(version: int, status: str) -> dict:
    return {"name": "crm", "urn": "hl:acme:main:application:crm", "version": version, "status": status, "definition": {}}


@pytest.fixture
def allow_all(monkeypatch):
    deps.authz = SimpleNamespace(authorize=AsyncMock(return_value=SimpleNamespace(allowed=True, reason="ok")))
    return monkeypatch


def test_runtime_application_serves_the_promoted_version_not_the_draft(allow_all) -> None:
    allow_all.setattr(application_builder, "get_application", AsyncMock(return_value=_app(2, "draft")))
    allow_all.setattr(application_builder, "get_promoted_application", AsyncMock(return_value=_app(1, "promoted")))
    served = asyncio.run(deps._get_runtime_application_or_404("crm", _principal()))
    assert served["version"] == 1


def test_runtime_application_without_promotion_is_404(allow_all) -> None:
    allow_all.setattr(application_builder, "get_application", AsyncMock(return_value=_app(1, "draft")))
    allow_all.setattr(application_builder, "get_promoted_application", AsyncMock(return_value=None))
    with pytest.raises(HolonError) as exc:
        asyncio.run(deps._get_runtime_application_or_404("crm", _principal()))
    assert exc.value.status_code == 404 and exc.value.error_name == "ApplicationNotPromoted"


def test_runtime_application_still_enforces_read_permission(allow_all) -> None:
    deps.authz = SimpleNamespace(authorize=AsyncMock(return_value=SimpleNamespace(allowed=False, reason="no")))
    allow_all.setattr(application_builder, "get_application", AsyncMock(return_value=_app(1, "promoted")))
    with pytest.raises(HolonError) as exc:
        asyncio.run(deps._get_runtime_application_or_404("crm", _principal()))
    assert exc.value.status_code == 403
