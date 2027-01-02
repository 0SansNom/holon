"""Experience shared helpers and process-level runtime.

`client`, `breaker`, `pool`, and `authz` are set once by `main.py`'s
lifespan. Route handlers live in `routers/` and must read them as
attributes of this module: a `from .deps import pool` binds None.
"""

from __future__ import annotations

import json as json_module
import os
import re
from pathlib import Path
from typing import Any, Optional
from urllib.parse import quote, unquote

import httpx
from fastapi import Request, Response

from holon_common import (
    HolonError,
    CircuitBreaker,
    CircuitBreakerOpenError,
    InvalidURNError,
    Principal,
    active_jwt,
    build_urn,
    is_production,
    issue_token,
    make_principal_dependency,
    parse_urn,
)
from holon_common.auth import COOKIE_NAME

from . import application_builder

SERVICE_NAME = "experience-platform"

IDENTITY_URL = os.environ["HOLON_IDENTITY_URL"]
CONNECTIVITY_URL = os.environ["HOLON_CONNECTIVITY_URL"]
KNOWLEDGE_URL = os.environ["HOLON_KNOWLEDGE_URL"]
INTELLIGENCE_URL = os.environ["HOLON_INTELLIGENCE_URL"]
AUTOMATION_URL = os.environ.get("HOLON_AUTOMATION_URL", "")
TENANT_ID = os.environ["HOLON_TENANT_ID"]
WORKSPACE_ID = os.environ["HOLON_WORKSPACE_ID"]
JWT_SECRET, JWT_ACTIVE_KID, JWT_SECRETS = active_jwt()
DB_URL = os.environ["HOLON_DB_URL"]
KAFKA_BOOTSTRAP = os.environ["HOLON_KAFKA_BOOTSTRAP"]
OTLP_ENDPOINT = os.environ.get("HOLON_OTLP_ENDPOINT", "")

SPICEDB_URL = os.environ["HOLON_SPICEDB_URL"]
SPICEDB_PRESHARED_KEY = os.environ["HOLON_SPICEDB_PRESHARED_KEY"]
OPA_URL = os.environ["HOLON_OPA_URL"]

WORKSPACE_URN = build_urn(TENANT_ID, "global", "workspace", WORKSPACE_ID)

AGENT_URN = build_urn(TENANT_ID, "global", "agent", "ingest-bot")

_TIMEOUT_SECONDS = 5.0
# Upstream calls that stay synchronous for the whole operation: an agent
# turn waits on several LLM round-trips (30 s each upstream), a sync or a
# pipeline run reads the full source.
_LONG_TIMEOUT_SECONDS = 300.0
_LONG_RUNNING_POSTS = re.compile(
    r"^(sync|pipelines/[^/]+/run|ask|evaluate|semantic-index/rebuild|sessions/.+/(turns|replay))$"
)

STATIC_DIR = Path(__file__).parent / "static"

# Same objects as app.state.*; assigned in main.lifespan before serving.
client = None
pool = None
# One breaker per upstream origin: a slow Intelligence must not make login fail.
breakers: dict[str, CircuitBreaker] = {}
authz = None

current_principal = make_principal_dependency(JWT_SECRET, secrets=JWT_SECRETS)


def _intelligence_enabled() -> bool:
    default = "false" if is_production() else "true"
    return os.environ.get("HOLON_INTELLIGENCE_ENABLED", default).lower() in {"1", "true", "yes"}


def _agent_app_session_token(
    on_behalf_of_urn: str,
    *,
    tenant_id: Optional[str] = None,
    country: Optional[str] = None,
    on_behalf_of_country: Optional[str] = None,
) -> str:
    effective_tenant = tenant_id or TENANT_ID
    agent_urn = build_urn(effective_tenant, "global", "agent", "ingest-bot") if tenant_id else AGENT_URN
    principal = Principal(
        urn=agent_urn,
        type="agent",
        tenant_id=effective_tenant,
        display_name="Ingest Bot",
        on_behalf_of=on_behalf_of_urn,
        country=country,
        on_behalf_of_country=on_behalf_of_country,
    )
    return issue_token(
        principal, JWT_SECRET, ttl_seconds=300, kid=JWT_ACTIVE_KID, secrets=JWT_SECRETS
    )


def _upstream_authorization(request: Request) -> Optional[str]:
    """Forward the caller's JWT to Knowledge/Intelligence.

    HTTP tests mint a Bearer token. The SPA only has the HttpOnly
    `holon_session` cookie — without this rewrite, Application surfaces
    hit Knowledge unauthenticated while Object Explorer (generic `_relay`)
    still works.
    """
    authorization = request.headers.get("authorization")
    if authorization and authorization.lower().startswith("bearer "):
        token = authorization[7:].strip()
        if token:
            return f"Bearer {token}"
    cookie = request.cookies.get(COOKIE_NAME)
    if cookie:
        return f"Bearer {cookie}"
    return None


def _seg(value: Any) -> str:
    """One URL path segment, percent-encoded so `/`, `?`, `#` and `..` stay data."""
    return quote(str(value), safe="")


def _breaker_for(url: str) -> CircuitBreaker:
    parsed = httpx.URL(url)
    origin = f"{parsed.scheme}://{parsed.netloc.decode('ascii')}"
    found = breakers.get(origin)
    if found is None:
        found = breakers[origin] = CircuitBreaker(
            name=f"experience-proxy {origin}", failure_threshold=5, cooldown_seconds=30.0
        )
    return found


_UNAVAILABLE = (503, {"detail": "upstream temporarily unavailable"})


async def _send(method: str, url: str, **kwargs: Any) -> tuple[Optional[httpx.Response], tuple[int, dict]]:
    """Send through the upstream's breaker. Transport failures become a
    status and body instead of an unhandled exception (a 500)."""

    async def _do() -> httpx.Response:
        return await client.request(method, url, **kwargs)

    try:
        return await _breaker_for(url).call(_do), (0, {})
    except CircuitBreakerOpenError:
        return None, _UNAVAILABLE
    except httpx.TimeoutException:
        return None, (504, {"detail": "upstream timed out"})
    except httpx.HTTPError as exc:
        return None, (502, {"detail": f"upstream unreachable: {type(exc).__name__}"})


def _failure_response(failure: tuple[int, dict]) -> Response:
    status_code, body = failure
    return Response(content=json_module.dumps(body).encode(), status_code=status_code, media_type="application/json")


async def _proxy(
    method: str,
    url: str,
    *,
    authorization: Optional[str] = None,
    json: Optional[dict] = None,
    timeout: float = _TIMEOUT_SECONDS,
) -> Response:
    headers = {"Authorization": authorization} if authorization else {}
    upstream, failure = await _send(method, url, headers=headers, json=json, timeout=timeout)
    if upstream is None:
        return _failure_response(failure)
    return Response(content=upstream.content, status_code=upstream.status_code, media_type="application/json")


def _parsed(upstream: httpx.Response) -> tuple[int, Any]:
    try:
        return upstream.status_code, upstream.json()
    except ValueError:
        # An upstream error response isn't guaranteed to be JSON (e.g. a
        # plain-text 500 from an unhandled exception).
        return upstream.status_code, {"detail": upstream.text}


async def _get_json(
    url: str, *, authorization: Optional[str] = None, params: Optional[dict] = None
) -> tuple[int, Any]:
    """Same breaker/timeout discipline as `_proxy`, but returns the parsed
    body, for routes that read the upstream data instead of relaying it."""
    headers = {"Authorization": authorization} if authorization else {}
    upstream, failure = await _send("GET", url, headers=headers, params=params)
    return failure if upstream is None else _parsed(upstream)


async def _post_json(url: str, *, authorization: Optional[str] = None, json: Optional[dict] = None) -> tuple[int, Any]:
    """`_get_json`'s POST counterpart (agent-session creation needs the new
    session's `urn` back)."""
    headers = {"Authorization": authorization} if authorization else {}
    upstream, failure = await _send("POST", url, headers=headers, json=json)
    return failure if upstream is None else _parsed(upstream)


async def _json_object(request: Request) -> dict:
    try:
        body = await request.json()
    except ValueError as exc:
        raise HolonError.invalid_argument("InvalidRequestBody", "request body must be valid JSON") from exc
    if not isinstance(body, dict):
        raise HolonError.invalid_argument("InvalidRequestBody", "request body must be a JSON object")
    return body


# x-correlation-id: the validated id is re-added by holon_common.correlation, not copied from either side.
_HOP_BY_HOP = {
    "connection",
    "keep-alive",
    "transfer-encoding",
    "te",
    "trailer",
    "upgrade",
    "proxy-connection",
    "proxy-authenticate",
    "proxy-authorization",
    "host",
    "content-length",
    "date",
    "server",
    "x-correlation-id",
}
_BLOCKED_TOP_LEVEL_PATHS = frozenset({"metrics", "live", "ready"})


def _connection_header_tokens(headers) -> set[str]:
    tokens: set[str] = set()
    for raw in headers.getlist("connection") if hasattr(headers, "getlist") else [headers.get("connection", "")]:
        for part in str(raw).split(","):
            name = part.strip().lower()
            if name:
                tokens.add(name)
    return tokens


def _encoded_relay_path(request: Request, path: str) -> str:
    """The relayed suffix as the client encoded it.

    Starlette hands routes a decoded `path`; pasting it into the upstream
    URL would turn an encoded `%2F`, `%3F` or `%23` inside an identifier
    into a separator, and httpx would then collapse `..` segments.
    """
    decoded_full = request.scope.get("path") or ""
    raw = request.scope.get("raw_path")
    if raw is not None and decoded_full.endswith(path):
        prefix = decoded_full[: len(decoded_full) - len(path)]
        raw_text = raw.decode("latin-1").split("?", 1)[0]
        if raw_text.startswith(prefix):
            suffix = raw_text[len(prefix):]
        else:
            suffix = "/".join(_seg(part) for part in path.split("/"))
    else:
        suffix = "/".join(_seg(part) for part in path.split("/"))
    parts = [unquote(part) for part in suffix.split("/")]
    if any(part in (".", "..") for part in parts):
        raise HolonError.invalid_argument("InvalidPath", "relative path segments are not allowed")
    lowered = [part.lower() for part in parts if part]
    if lowered and (lowered[0] in _BLOCKED_TOP_LEVEL_PATHS or "internal" in lowered):
        raise HolonError.forbidden("PermissionDenied", "internal or operational endpoints cannot be relayed")
    return suffix


def _relay_timeout(method: str, path: str) -> float:
    if method == "POST" and _LONG_RUNNING_POSTS.match(path.strip("/")):
        return _LONG_TIMEOUT_SECONDS
    return _TIMEOUT_SECONDS


async def _relay(base_url: str, path: str, request: Request) -> Response:
    is_identity = base_url.rstrip("/") == IDENTITY_URL.rstrip("/")
    target = f"{base_url}/{_encoded_relay_path(request, path)}"
    req_skip = _HOP_BY_HOP | _connection_header_tokens(request.headers)
    headers: dict[str, str] = {}
    for k, v in request.headers.items():
        lk = k.lower()
        if lk in req_skip or lk.startswith("x-forwarded-"):
            continue
        if not is_identity and lk == "cookie":
            continue
        headers[k] = v
    # SPA sessions are cookie-only. Upstream services that re-forward the
    # caller's JWT (Intelligence → Knowledge for GET /tools) read
    # Authorization, not our HttpOnly cookie — rewrite here so those
    # hops stay authenticated (same as _proxy / agent-sessions).
    auth = _upstream_authorization(request)
    if auth:
        headers["authorization"] = auth
    body = await request.body()
    upstream, failure = await _send(
        request.method, target, params=request.query_params, headers=headers, content=body,
        follow_redirects=False, timeout=_relay_timeout(request.method, path),
    )
    if upstream is None:
        return _failure_response(failure)
    resp_skip = _HOP_BY_HOP | _connection_header_tokens(upstream.headers)
    response = Response(content=upstream.content, status_code=upstream.status_code)
    for k, v in upstream.headers.multi_items():
        lk = k.lower()
        if lk in resp_skip:
            continue
        if not is_identity and lk == "set-cookie":
            continue
        response.headers.append(k, v)
    return response


async def _authorize_resource(principal: Principal, resource_type: str, urn: str, permission: str) -> None:
    decision = await authz.authorize(
        principal, resource_type=resource_type, resource_urn=urn, permission=permission,
    )
    if not decision.allowed:
        raise HolonError.forbidden("PermissionDenied", decision.reason)


async def _authorize_application(principal: Principal, urn: str, permission: str) -> None:
    await _authorize_resource(principal, "application", urn, permission)


async def _link_application_to_project(application_urn: str, project_urn: Optional[str]) -> None:
    """Postgres's `application.project_urn` is single-valued; mirror it in SpiceDB.

    `set_single_subject` deletes any existing `parent_project` edge in the
    same write: SpiceDB `OPERATION_TOUCH` does not replace a relationship.
    """
    await authz.set_single_subject(
        resource_type="application",
        resource_urn=application_urn,
        relation="parent_project",
        subject_type="project",
        subject_urn=project_urn,
    )


# Resource tags/featured (`/api/resources/*`): which SpiceDB `resource_type`
# a URN's `hl:{tenant}:{workspace}:{type}:{id}` `type` segment maps to. Only
# resource kinds with real ReBAC enforcement can be tagged — deliberately not
# every URN type that merely exists (Sources/Connections have no SpiceDB
# definition yet; tagging them would have nothing real to check).
_RESOURCE_AUTHZ_TYPE = {
    "object-type": "object_type",
    "application": "application",
}


def _resource_authz_type(urn: str) -> str:
    try:
        parsed = parse_urn(urn)
    except InvalidURNError as exc:
        raise HolonError.invalid_argument('SourceValidationFailed', str(exc)) from exc
    resource_type = _RESOURCE_AUTHZ_TYPE.get(parsed.type)
    if resource_type is None:
        raise HolonError.invalid_argument('UnsupportedResourceType', f"tagging isn't supported for resource type {parsed.type!r}")
    return resource_type


async def _filter_readable_resource_urns(principal: Principal, resource_urns: list[str]) -> list[str]:
    """Return only resource references the principal may read.

    Collections are workspace-level containers, but their members can point
    to independently governed resources.  An URN is metadata that can itself
    reveal a sensitive resource name, so it receives the same per-resource
    filtering as ``GET /api/resources``.  Invalid or unsupported legacy
    members are withheld rather than turning a read into a 500.
    """
    readable = []
    for resource_urn in resource_urns:
        try:
            resource_type = _resource_authz_type(resource_urn)
        except HolonError:
            continue
        decision = await authz.authorize(
            principal, resource_type=resource_type, resource_urn=resource_urn, permission="read",
        )
        if decision.allowed:
            readable.append(resource_urn)
    return readable


async def _authorize_workspace(principal: Principal, permission: str) -> None:
    await _authorize_resource(principal, "workspace", WORKSPACE_URN, permission)


def _application_not_found(name: str) -> HolonError:
    return HolonError.not_found("ApplicationNotFound", f"no application named {name!r}", name=name)


async def _get_application_or_404(name: str, principal: Principal, *, permission: str = "read") -> dict:
    """Load an application only after enforcing its own ReBAC permission.

    Knowledge separately authorizes the data and actions behind an
    application.  This guard protects the application resource itself:
    its routes, form schema, dashboard layout, and agent configuration.
    Returns the latest version, draft included: for the builder only.
    """
    application = await application_builder.get_application(pool, tenant_id=principal.tenant_id, name=name)
    if application is None:
        raise _application_not_found(name)
    await _authorize_application(principal, application["urn"], permission)
    return application


async def _get_runtime_application_or_404(name: str, principal: Principal) -> dict:
    """The latest promoted version, for every route that runs the application.

    A draft has not passed promotion's re-validation; serving it would
    let an unpromoted edit (a new action, a broken widget) reach readers.
    """
    latest = await _get_application_or_404(name, principal)
    if latest["status"] == "promoted":
        return latest
    promoted = await application_builder.get_promoted_application(pool, tenant_id=principal.tenant_id, name=name)
    if promoted is None:
        raise HolonError.not_found(
            "ApplicationNotPromoted", f"application {name!r} has no promoted version", name=name
        )
    return promoted


def _upstream_detail(body: Any) -> str:
    if isinstance(body, dict) and "detail" in body:
        return str(body["detail"])
    return str(body)
