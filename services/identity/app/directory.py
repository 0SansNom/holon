"""Tenant, workspace, project, and principal registry.

SpiceDB links and outbox events are not written here. Callers that
provision a principal go through ``access_ops.provision_principal``.
"""

from __future__ import annotations

import asyncio
import secrets
from typing import Optional

import asyncpg

from holon_common import build_urn


def tenant_urn(tenant_id: str) -> str:
    return build_urn(tenant_id, "global", "tenant", tenant_id)


def workspace_urn(tenant_id: str, workspace_id: str) -> str:
    return build_urn(tenant_id, "global", "workspace", workspace_id)


def project_urn(tenant_id: str, workspace_id: str, name: str) -> str:
    return build_urn(tenant_id, workspace_id, "project", name)


VALID_WORKSPACE_RELATIONS = {"viewer", "editor", "admin"}
VALID_PROJECT_RELATIONS = {"viewer", "editor", "admin"}


async def create_project(pool: asyncpg.Pool, *, tenant_id: str, workspace_id: str, name: str) -> dict:
    urn = project_urn(tenant_id, workspace_id, name)
    await pool.execute(
        "INSERT INTO project (urn, tenant_id, workspace_id, name) VALUES ($1, $2, $3, $4)",
        urn, tenant_id, workspace_id, name,
    )
    return await get_project(pool, urn)


async def get_project(pool: asyncpg.Pool, urn: str) -> Optional[dict]:
    row = await pool.fetchrow("SELECT * FROM project WHERE urn = $1", urn)
    return dict(row) if row else None


async def list_projects(pool: asyncpg.Pool, tenant_id: str) -> list[dict]:
    rows = await pool.fetch("SELECT * FROM project WHERE tenant_id = $1 ORDER BY name", tenant_id)
    return [dict(row) for row in rows]


async def create_tenant(pool: asyncpg.Pool, *, tenant_id: str, display_name: str) -> dict:
    await pool.execute(
        """
        INSERT INTO tenant (tenant_id, display_name, status, admin_backfill_done)
        VALUES ($1, $2, 'active', true)
        """,
        tenant_id,
        display_name,
    )
    return await get_tenant(pool, tenant_id)


async def get_tenant(pool: asyncpg.Pool, tenant_id: str) -> Optional[dict]:
    row = await pool.fetchrow("SELECT * FROM tenant WHERE tenant_id = $1", tenant_id)
    return dict(row) if row else None


async def list_tenants(pool: asyncpg.Pool) -> list[dict]:
    rows = await pool.fetch("SELECT * FROM tenant ORDER BY tenant_id")
    return [dict(row) for row in rows]


async def set_tenant_status(pool: asyncpg.Pool, tenant_id: str, status: str) -> Optional[dict]:
    await pool.execute("UPDATE tenant SET status = $2 WHERE tenant_id = $1", tenant_id, status)
    return await get_tenant(pool, tenant_id)


async def create_workspace(
    pool: asyncpg.Pool, *, tenant_id: str, workspace_id: str, display_name: str
) -> dict:
    await pool.execute(
        """
        INSERT INTO workspace (workspace_id, tenant_id, display_name, status)
        VALUES ($1, $2, $3, 'active')
        """,
        workspace_id,
        tenant_id,
        display_name,
    )
    return await get_workspace(pool, tenant_id, workspace_id)


async def get_workspace(pool: asyncpg.Pool, tenant_id: str, workspace_id: str) -> Optional[dict]:
    """Return the workspace of this tenant. The same id may exist in another tenant."""
    row = await pool.fetchrow(
        "SELECT * FROM workspace WHERE tenant_id = $1 AND workspace_id = $2",
        tenant_id,
        workspace_id,
    )
    return dict(row) if row else None


async def list_workspaces_by_id(pool: asyncpg.Pool, workspace_id: str) -> list[dict]:
    rows = await pool.fetch(
        "SELECT * FROM workspace WHERE workspace_id = $1 ORDER BY tenant_id",
        workspace_id,
    )
    return [dict(row) for row in rows]


async def list_workspaces(pool: asyncpg.Pool, tenant_id: Optional[str] = None) -> list[dict]:
    if tenant_id is None:
        rows = await pool.fetch("SELECT * FROM workspace ORDER BY tenant_id, workspace_id")
    else:
        rows = await pool.fetch(
            "SELECT * FROM workspace WHERE tenant_id = $1 ORDER BY workspace_id", tenant_id
        )
    return [dict(row) for row in rows]


async def set_workspace_status(
    pool: asyncpg.Pool, tenant_id: str, workspace_id: str, status: str
) -> Optional[dict]:
    await pool.execute(
        "UPDATE workspace SET status = $3 WHERE tenant_id = $1 AND workspace_id = $2",
        tenant_id,
        workspace_id,
        status,
    )
    return await get_workspace(pool, tenant_id, workspace_id)


async def get_principal(pool: asyncpg.Pool, urn: str) -> Optional[dict]:
    row = await pool.fetchrow("SELECT * FROM principal WHERE urn = $1", urn)
    return dict(row) if row else None


async def insert_principal(
    pool: asyncpg.Pool,
    *,
    tenant_id: str,
    type: str,
    local_name: str,
    display_name: str,
    country: Optional[str] = None,
    on_behalf_of: Optional[str] = None,
    client_secret: Optional[str] = None,
    oidc_sub: Optional[str] = None,
    external_id: Optional[str] = None,
) -> dict:
    from .seed import hash_client_secret

    type_segment = {"service_account": "service-account", "service-account": "service-account"}.get(type, type)
    urn = build_urn(tenant_id, "global", type_segment, local_name)
    secret = client_secret if client_secret is not None else secrets.token_urlsafe(32)
    db_type = "service_account" if type in ("service_account", "service-account") else type
    secret_hash = await asyncio.to_thread(hash_client_secret, secret)
    await pool.execute(
        """
        INSERT INTO principal (urn, type, tenant_id, display_name, on_behalf_of, country, client_secret, client_secret_hash, status, oidc_sub, external_id)
        VALUES ($1, $2, $3, $4, $5, $6, NULL, $7, 'active', $8, $9)
        """,
        urn,
        db_type,
        tenant_id,
        display_name,
        on_behalf_of,
        country,
        secret_hash,
        oidc_sub,
        external_id,
    )
    row = await pool.fetchrow("SELECT * FROM principal WHERE urn = $1", urn)
    result = dict(row)
    result["client_secret"] = secret
    return result


async def write_principal_status(conn, urn: str, status: str) -> None:
    """The only principal-status UPDATE. Callers publish the outbox event in the same transaction."""
    await conn.execute("UPDATE principal SET status = $2 WHERE urn = $1", urn, status)
