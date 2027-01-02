"""Experience Platform — Serves the React SPA and Application Builder API."""

from __future__ import annotations

import os
from contextlib import asynccontextmanager
from pathlib import Path

import httpx
from fastapi import FastAPI, Request
from fastapi.responses import JSONResponse

from holon_common import (
    assert_production_posture,
    configure_json_logging,
    install_error_handlers,
    instrument_cors,
    instrument_metrics,
    instrument_tracing,
    retry_with_backoff,
)
from holon_common.auth import COOKIE_NAME
from holon_common.correlation import instrument_correlation
from holon_common.readiness import check_kafka_bootstrap, check_opa, check_postgres, check_spicedb, report_ready
from holon_common.service_runtime import (
    boot_postgres,
    flush_durable_audit,
    reset_durable_audit,
    start_principal_status,
    stop_principal_status,
    wire_authz,
)

from . import application_builder, deps
from .deps import (
    DB_URL,
    KAFKA_BOOTSTRAP,
    OPA_URL,
    OTLP_ENDPOINT,
    SERVICE_NAME,
    SPICEDB_PRESHARED_KEY,
    SPICEDB_URL,
    TENANT_ID,
    WORKSPACE_ID,
    WORKSPACE_URN,
    _TIMEOUT_SECONDS,
)
from .routers import router as api_router
from .routers import spa

configure_json_logging(SERVICE_NAME)


@asynccontextmanager
async def lifespan(app: FastAPI):
    assert_production_posture(service_name=SERVICE_NAME)
    app.state.client = httpx.AsyncClient(
        timeout=_TIMEOUT_SECONDS, limits=httpx.Limits(max_connections=20, max_keepalive_connections=10)
    )
    deps.client = app.state.client
    deps.breakers.clear()

    # Experience-owned tables live in app/migrations/0000_baseline.sql.
    await boot_postgres(
        app, db_url=DB_URL, migrations_dir=Path(__file__).parent / "migrations", deps_module=deps
    )
    reset_durable_audit(app.state.pool)
    wire_authz(
        app,
        spicedb_url=SPICEDB_URL,
        spicedb_preshared_key=SPICEDB_PRESHARED_KEY,
        opa_url=OPA_URL,
        deps_module=deps,
    )

    async def _seed_application_authz() -> None:
        backfilled = await application_builder.backfill_urns(
            app.state.pool, tenant_id=TENANT_ID, workspace_id=WORKSPACE_ID,
        )
        for name in backfilled:
            await app.state.authz.write_relationship(
                resource_type="application",
                resource_urn=application_builder.application_urn(TENANT_ID, WORKSPACE_ID, name),
                relation="parent_workspace",
                subject_type="workspace",
                subject_urn=WORKSPACE_URN,
            )

    await retry_with_backoff(_seed_application_authz, what="experience authz seed")

    status_handle = await start_principal_status(
        kafka_bootstrap=KAFKA_BOOTSTRAP,
        service_name=SERVICE_NAME,
        authz=app.state.authz,
    )

    yield
    await stop_principal_status(status_handle)
    await flush_durable_audit()
    await app.state.pool.close()
    await app.state.client.aclose()


app = FastAPI(title="Holon — Experience Platform", lifespan=lifespan)

_SAFE_METHODS = frozenset({"GET", "HEAD", "OPTIONS"})


@app.middleware("http")
async def csrf_and_security_headers(request: Request, call_next):
    # CSRF defense-in-depth for cookie-authenticated state-changing requests.
    if (
        request.method not in _SAFE_METHODS
        and request.cookies.get(COOKIE_NAME)
        and not (request.headers.get("authorization") or "").lower().startswith("bearer ")
    ):
        sec_fetch_site = (request.headers.get("sec-fetch-site") or "").strip().lower()
        if sec_fetch_site and sec_fetch_site not in ("same-origin", "same-site", "none"):
            return JSONResponse(status_code=403, content={"detail": "cross-site request blocked"})
        origin = (request.headers.get("origin") or "").strip().rstrip("/").lower()
        if origin:
            allowed_origins = {
                o.strip().rstrip("/").lower()
                for o in os.environ.get("HOLON_CORS_ORIGINS", "").split(",")
                if o.strip()
            }
            expected_origin = f"{request.url.scheme}://{request.url.netloc}".lower()
            if origin != expected_origin and origin not in allowed_origins:
                return JSONResponse(status_code=403, content={"detail": "origin mismatch"})

    response = await call_next(request)
    response.headers.setdefault(
        "Content-Security-Policy",
        "default-src 'self'; frame-ancestors 'none'; base-uri 'self'; object-src 'none'; "
        "frame-src https:; img-src 'self' https: data:; script-src 'self'; style-src 'self' 'unsafe-inline'",
    )
    response.headers.setdefault("X-Content-Type-Options", "nosniff")
    response.headers.setdefault("Referrer-Policy", "no-referrer")
    return response


instrument_cors(app)
instrument_metrics(app, service_name=SERVICE_NAME)
instrument_tracing(app, service_name=SERVICE_NAME, otlp_endpoint=OTLP_ENDPOINT)
instrument_correlation(app)
install_error_handlers(app, service_name=SERVICE_NAME)
app.include_router(api_router)


@app.get("/health")
async def health() -> dict:
    return {"status": "ok"}


@app.get("/live")
async def live() -> dict:
    return {"status": "ok"}


@app.get("/ready")
async def ready() -> dict:
    return await report_ready(
        [
            check_postgres(app.state.pool),
            check_spicedb(SPICEDB_URL, SPICEDB_PRESHARED_KEY),
            check_opa(OPA_URL),
            check_kafka_bootstrap(KAFKA_BOOTSTRAP),
        ]
    )


# Last: its catch-all must not shadow any API route above.
app.include_router(spa.router)
