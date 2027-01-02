"""Security audit regression tests for Experience BFF and validators."""

from __future__ import annotations

import asyncio
import os
import sys
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch

import httpx
import pytest
from starlette.requests import Request
from starlette.responses import JSONResponse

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

from app import application_validate, deps, main, ui_component_registry  # noqa: E402
from holon_common import HolonError  # noqa: E402
from holon_common.auth import COOKIE_NAME  # noqa: E402

pytestmark = pytest.mark.unit


def _request(method: str, raw_path: bytes, headers: list[tuple[bytes, bytes]] | None = None) -> Request:
    from urllib.parse import unquote

    scope = {
        "type": "http",
        "method": method,
        "scheme": "https",
        "server": ("app.holon.example", 443),
        "path": unquote(raw_path.decode()),
        "raw_path": raw_path,
        "query_string": b"",
        "headers": headers or [],
    }

    async def receive() -> dict:
        return {"type": "http.request", "body": b"", "more_body": False}

    return Request(scope, receive)


def test_encoded_relay_path_blocks_traversal_and_internal_endpoints() -> None:
    for blocked in (
        (b"/api/knowledge/objects/%2e%2e/admin", "objects/../admin"),
        (b"/api/knowledge/internal/approvals/1/compensate", "internal/approvals/1/compensate"),
        (b"/api/knowledge/%69nternal/secret", "internal/secret"),
        (b"/api/knowledge/metrics", "metrics"),
        (b"/api/knowledge/live", "live"),
        (b"/api/knowledge/ready", "ready"),
    ):
        with pytest.raises(HolonError):
            deps._encoded_relay_path(_request("GET", blocked[0]), blocked[1])


def test_relay_strips_hop_and_forwarded_headers_and_isolates_cookies() -> None:
    seen: list[httpx.Request] = []

    def handler(request: httpx.Request) -> httpx.Response:
        seen.append(request)
        return httpx.Response(
            200,
            content=b"ok",
            headers=[("set-cookie", "a=1; Path=/"), ("set-cookie", "b=2; Path=/")],
        )

    deps.client = httpx.AsyncClient(transport=httpx.MockTransport(handler))
    deps.breakers.clear()
    try:
        req = _request(
            "GET",
            b"/api/knowledge/objects/Customer",
            headers=[
                (b"x-forwarded-for", b"1.2.3.4"),
                (b"connection", b"x-custom-hop"),
                (b"x-custom-hop", b"drop-me"),
                (b"cookie", f"{COOKIE_NAME}=jwt-tok; other=secret".encode()),
            ],
        )
        resp = asyncio.run(deps._relay(deps.KNOWLEDGE_URL, "objects/Customer", req))
        assert "x-forwarded-for" not in seen[0].headers
        assert "x-custom-hop" not in seen[0].headers
        assert "cookie" not in seen[0].headers
        assert seen[0].headers["authorization"] == "Bearer jwt-tok"
        assert resp.headers.getlist("set-cookie") == []

        id_req = _request(
            "POST",
            b"/api/identity/login",
            headers=[(b"cookie", b"holon_saml_state=xyz")],
        )
        id_resp = asyncio.run(deps._relay(deps.IDENTITY_URL, "login", id_req))
        assert id_resp.headers.getlist("set-cookie") == ["a=1; Path=/", "b=2; Path=/"]
    finally:
        asyncio.run(deps.client.aclose())
        deps.breakers.clear()


def test_application_validate_rejects_bad_identifiers() -> None:
    with pytest.raises(application_validate.InvalidApplicationDefinition):
        application_validate._require_identifier("../admin", what="ObjectType")
    assert application_validate._require_identifier("Customer_v1", what="ObjectType") == "Customer_v1"


def test_ui_component_registry_requires_https_iframe_url() -> None:
    captured = {}

    async def fake_register(pool, *, entry_point, expected_plugin_type, conflict_check):
        manifest = SimpleNamespace(
            name="evil",
            component_name="evil_widget",
            iframe_url="javascript:alert(1)",
        )
        captured["err"] = await conflict_check(pool, manifest)
        return {}

    with patch.object(ui_component_registry, "_shared_register", fake_register):
        asyncio.run(ui_component_registry.register_ui_component_plugin(object(), entry_point="x:Y"))
    assert captured["err"] and "https://" in captured["err"]


def test_ui_component_iframes_may_use_http_only_outside_production(monkeypatch) -> None:
    errors = []

    async def fake_register(pool, *, entry_point, expected_plugin_type, conflict_check):
        manifest = SimpleNamespace(name="map", component_name="map_widget", iframe_url="http://reviews-api:8000/map.html")
        errors.append(await conflict_check(pool, manifest))
        return {}

    async def no_existing(*args, **kwargs):
        return None

    monkeypatch.setattr(ui_component_registry, "find_active_by_manifest_field", no_existing)
    with patch.object(ui_component_registry, "_shared_register", fake_register):
        monkeypatch.delenv("HOLON_ENV", raising=False)
        asyncio.run(ui_component_registry.register_ui_component_plugin(object(), entry_point="x:Y"))
        monkeypatch.setenv("HOLON_ENV", "production")
        asyncio.run(ui_component_registry.register_ui_component_plugin(object(), entry_point="x:Y"))
    assert errors[0] is None
    assert errors[1] and "https://" in errors[1]


def test_csrf_and_security_headers_middleware(monkeypatch) -> None:
    monkeypatch.setenv("HOLON_CORS_ORIGINS", "https://trusted.holon.example")

    async def ok_call_next(_req):
        return JSONResponse({"ok": True})

    cross_site = _request(
        "POST",
        b"/api/knowledge/objects/Customer",
        headers=[
            (b"cookie", f"{COOKIE_NAME}=tok".encode()),
            (b"sec-fetch-site", b"cross-site"),
        ],
    )
    resp = asyncio.run(main.csrf_and_security_headers(cross_site, ok_call_next))
    assert resp.status_code == 403

    bad_origin = _request(
        "POST",
        b"/api/knowledge/objects/Customer",
        headers=[
            (b"cookie", f"{COOKIE_NAME}=tok".encode()),
            (b"origin", b"https://evil.example"),
        ],
    )
    resp2 = asyncio.run(main.csrf_and_security_headers(bad_origin, ok_call_next))
    assert resp2.status_code == 403

    bearer_req = _request(
        "POST",
        b"/api/knowledge/objects/Customer",
        headers=[
            (b"cookie", f"{COOKIE_NAME}=tok".encode()),
            (b"authorization", b"Bearer explicit-jwt"),
            (b"sec-fetch-site", b"cross-site"),
        ],
    )
    resp3 = asyncio.run(main.csrf_and_security_headers(bearer_req, ok_call_next))
    assert resp3.status_code == 200
    assert "frame-ancestors 'none'" in resp3.headers["content-security-policy"]
    assert "frame-src https:" in resp3.headers["content-security-policy"]
    assert resp3.headers["x-content-type-options"] == "nosniff"
    assert resp3.headers["referrer-policy"] == "no-referrer"


def test_agent_app_session_token_propagates_mandant_country() -> None:
    from holon_common.auth import decode_token

    token = deps._agent_app_session_token(
        "hl:acme:global:user:alice",
        tenant_id="acme",
        country="FR",
        on_behalf_of_country="DE",
    )
    principal = decode_token(token, deps.JWT_SECRET, secrets=deps.JWT_SECRETS)
    assert principal.on_behalf_of == "hl:acme:global:user:alice"
    assert principal.country == "FR"
    assert principal.on_behalf_of_country == "DE"


def test_resource_urns_are_checked_against_the_callers_tenant() -> None:
    from app.routers import resources
    from holon_common import Principal

    principal = Principal(urn="hl:acme:global:user:jdoe", type="user", tenant_id="acme", display_name="J")
    resources._check_urn_tenant(principal, "hl:acme:main:object-type:Customer")
    with pytest.raises(HolonError) as other:
        resources._check_urn_tenant(principal, "hl:globex:main:object-type:Customer")
    assert other.value.status_code == 403
    with pytest.raises(HolonError) as bad:
        resources._check_urn_tenant(principal, "not-a-urn")
    assert bad.value.status_code == 400
