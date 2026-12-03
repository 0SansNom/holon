"""The plugin host: runs Knowledge plugins in a container of their own.

It holds none of Knowledge's secrets (no database owner, signing or storage
credentials). Knowledge sends each operation with the tenant's short-lived
plugin token and, for an execution adapter, the tenant's read-only database
role; the host runs it with `plugin_sandbox.spawn`, the same per-call
process, limits and unprivileged user as in-service runs. Only a caller
holding `HOLON_PLUGIN_HOST_TOKEN` may ask it to run anything.
"""

from __future__ import annotations

import hmac
import os
from contextlib import asynccontextmanager

from fastapi import FastAPI, Header, HTTPException, Request

from . import plugin_sandbox

MAX_TIMEOUT_SECONDS = 300.0


def _expected_token() -> str:
    return (os.environ.get("HOLON_PLUGIN_HOST_TOKEN") or "").strip()


@asynccontextmanager
async def lifespan(app: FastAPI):
    if not _expected_token():
        raise RuntimeError("HOLON_PLUGIN_HOST_TOKEN must be set on the plugin host")
    plugin_sandbox.protect_service_process()
    yield


app = FastAPI(title="Knowledge plugin host", lifespan=lifespan, docs_url=None, redoc_url=None, openapi_url=None)


@app.get("/live")
@app.get("/ready")
async def health() -> dict:
    return {"status": "ok"}


@app.post("/run")
async def run(request: Request, authorization: str = Header("")) -> dict:
    expected = _expected_token()
    if not expected or not hmac.compare_digest(authorization.encode(), f"Bearer {expected}".encode()):
        raise HTTPException(401, "plugin host token required")
    try:
        body = await request.json()
        operation, tenant_id, token = body["request"], body["tenant_id"], body["token"]
        timeout = min(float(body.get("timeout") or plugin_sandbox.PLUGIN_TIMEOUT_SECONDS), MAX_TIMEOUT_SECONDS)
    except (KeyError, TypeError, ValueError) as exc:
        raise HTTPException(400, f"malformed plugin request: {type(exc).__name__}") from exc
    try:
        result = await plugin_sandbox.spawn(
            operation, tenant_id=tenant_id, token=token, timeout=timeout, database_url=body.get("database_url")
        )
    except TimeoutError as exc:
        raise HTTPException(504, str(exc)) from exc
    except plugin_sandbox.PluginError as exc:
        raise HTTPException(422, str(exc)) from exc
    return {"result": result}
