"""Bootstrap of the instance tenant and client-secret hashing.

The registry (tenants, workspaces, projects, principals) lives in ``directory``.
"""

from __future__ import annotations

import asyncio
import base64
import hashlib
import os
import secrets

import asyncpg

from holon_common import build_urn
from holon_common.audit import emit_audit
from holon_common.spicedb_id import index_by_spicedb_object_id, urn_from_spicedb_object_id

from .directory import (
    VALID_PROJECT_RELATIONS,
    VALID_WORKSPACE_RELATIONS,
    create_project,
    create_tenant,
    create_workspace,
    get_principal,
    get_project,
    get_tenant,
    get_workspace,
    insert_principal,
    list_projects,
    list_tenants,
    list_workspaces,
    project_urn,
    set_tenant_status,
    set_workspace_status,
    tenant_urn,
    workspace_urn,
    write_principal_status,
)

__all__ = [
    "VALID_PROJECT_RELATIONS",
    "VALID_WORKSPACE_RELATIONS",
    "create_project",
    "create_tenant",
    "create_workspace",
    "get_principal",
    "get_project",
    "get_tenant",
    "get_workspace",
    "insert_principal",
    "list_projects",
    "list_tenants",
    "list_workspaces",
    "project_urn",
    "set_tenant_status",
    "set_workspace_status",
    "tenant_urn",
    "workspace_urn",
    "write_principal_status",
    "ensure_instance_bootstrap",
    "hash_client_secret",
    "verify_and_migrate_secret",
]

# hashlib.scrypt needs an OpenSSL build with scrypt support — absent on
# e.g. macOS's LibreSSL-linked system Python. pbkdf2_hmac has no such gap
# (pure-Python fallback built into hashlib itself) and is still a NIST-
# approved KDF (SP 800-132), so it's the portable stdlib-only choice here.
_PBKDF2_ITERATIONS = 600_000


def hash_client_secret(secret: str) -> str:
    """Compute PBKDF2-HMAC-SHA256 hash string."""
    salt = secrets.token_bytes(16)
    derived = hashlib.pbkdf2_hmac("sha256", secret.encode(), salt, _PBKDF2_ITERATIONS, dklen=32)
    salt_b64 = base64.urlsafe_b64encode(salt).decode()
    hash_b64 = base64.urlsafe_b64encode(derived).decode()
    return f"pbkdf2${_PBKDF2_ITERATIONS}${salt_b64}${hash_b64}"


def _verify_client_secret_hash(candidate: str, stored: str) -> bool:
    try:
        scheme, iterations, salt_b64, hash_b64 = stored.split("$")
        if scheme != "pbkdf2":
            return False
        salt = base64.urlsafe_b64decode(salt_b64)
        expected = base64.urlsafe_b64decode(hash_b64)
        rounds = int(iterations)
    except (ValueError, base64.binascii.Error):
        return False
    if rounds < 1 or not expected:
        return False
    derived = hashlib.pbkdf2_hmac("sha256", candidate.encode(), salt, rounds, dklen=len(expected))
    return secrets.compare_digest(derived, expected)


async def verify_and_migrate_secret(pool: asyncpg.Pool, row: asyncpg.Record, candidate: str) -> bool:
    """Verify secret against stored hash, migrating legacy plaintext if needed."""
    stored_hash = row["client_secret_hash"]
    if stored_hash:
        return await asyncio.to_thread(_verify_client_secret_hash, candidate, stored_hash)
    legacy = row["client_secret"]
    if legacy is None or not secrets.compare_digest(legacy, candidate):
        return False
    await pool.execute(
        "UPDATE principal SET client_secret_hash = $1, client_secret = NULL WHERE urn = $2",
        await asyncio.to_thread(hash_client_secret, candidate),
        row["urn"],
    )
    return True


async def ensure_instance_bootstrap(
    pool: asyncpg.Pool,
    authz,
    *,
    tenant_id: str,
    workspace_id: str,
) -> None:
    """Ensure bootstrap tenant, workspace, and admin principal exist."""
    admin_local = (os.environ.get("HOLON_BOOTSTRAP_ADMIN_LOCAL_NAME") or "admin").strip() or "admin"
    admin_urn = build_urn(tenant_id, "global", "user", admin_local)
    t_urn = tenant_urn(tenant_id)
    w_urn = workspace_urn(tenant_id, workspace_id)

    await _ensure_bootstrap_tenant_row(pool, tenant_id)
    await _ensure_bootstrap_workspace_row(pool, tenant_id, workspace_id)

    # Hierarchy edge is cheap and idempotent (OPERATION_TOUCH).
    await authz.write_relationship(
        resource_type="workspace",
        resource_urn=w_urn,
        relation="parent_tenant",
        subject_type="tenant",
        subject_urn=t_urn,
    )

    needs_admin = not await _has_usable_workspace_admin(pool, authz, w_urn)
    if needs_admin:
        secret = _require_bootstrap_admin_secret()
        await _ensure_bootstrap_admin_principal(pool, tenant_id=tenant_id, admin_urn=admin_urn, secret=secret)
        await authz.write_relationship(
            resource_type="tenant", resource_urn=t_urn, relation="member", subject_urn=admin_urn,
        )
        await authz.write_relationship(
            resource_type="workspace", resource_urn=w_urn, relation="admin", subject_urn=admin_urn,
        )
        await _grant_tenant_admin(authz, tenant_urn_value=t_urn, subject_urn=admin_urn)
    elif _truthy("HOLON_BOOTSTRAP_ADMIN_RESET_SECRET"):
        secret = _require_bootstrap_admin_secret()
        updated = await pool.execute(
            "UPDATE principal SET client_secret = NULL, client_secret_hash = $1, status = 'active' WHERE urn = $2",
            hash_client_secret(secret),
            admin_urn,
        )
        if updated == "UPDATE 0":
            await _ensure_bootstrap_admin_principal(pool, tenant_id=tenant_id, admin_urn=admin_urn, secret=secret)
            await authz.write_relationship(
                resource_type="tenant", resource_urn=t_urn, relation="member", subject_urn=admin_urn,
            )
            await authz.write_relationship(
                resource_type="workspace", resource_urn=w_urn, relation="admin", subject_urn=admin_urn,
            )
            await _grant_tenant_admin(authz, tenant_urn_value=t_urn, subject_urn=admin_urn)

    await _backfill_tenant_admins(pool, authz)
    admin_row = await pool.fetchrow(
        "SELECT urn FROM principal WHERE urn = $1 AND status = 'active'", admin_urn
    )
    if admin_row is not None:
        await _grant_tenant_admin(authz, tenant_urn_value=t_urn, subject_urn=admin_urn)


def _truthy(name: str) -> bool:
    return os.environ.get(name, "").strip().lower() in {"1", "true", "yes"}


def _require_bootstrap_admin_secret() -> str:
    """Retrieve HOLON_BOOTSTRAP_ADMIN_SECRET from environment."""
    secret = (os.environ.get("HOLON_BOOTSTRAP_ADMIN_SECRET") or "").strip()
    if secret:
        return secret
    raise RuntimeError(
        "empty / unrepaired Identity bootstrap (or HOLON_BOOTSTRAP_ADMIN_RESET_SECRET) "
        "requires HOLON_BOOTSTRAP_ADMIN_SECRET to be set"
    )


async def _ensure_bootstrap_tenant_row(pool: asyncpg.Pool, tenant_id: str) -> None:
    existing = await pool.fetchrow("SELECT tenant_id FROM tenant WHERE tenant_id = $1", tenant_id)
    if existing is not None:
        return
    await pool.execute(
        "INSERT INTO tenant (tenant_id, display_name, status, admin_backfill_done) VALUES ($1, $2, 'active', true)",
        tenant_id,
        os.environ.get("HOLON_BOOTSTRAP_TENANT_DISPLAY_NAME", tenant_id),
    )


async def _ensure_bootstrap_workspace_row(
    pool: asyncpg.Pool, tenant_id: str, workspace_id: str
) -> None:
    existing = await get_workspace(pool, tenant_id, workspace_id)
    if existing is not None:
        return
    await pool.execute(
        "INSERT INTO workspace (workspace_id, tenant_id, display_name, status) VALUES ($1, $2, $3, 'active')",
        workspace_id,
        tenant_id,
        os.environ.get("HOLON_BOOTSTRAP_WORKSPACE_DISPLAY_NAME", workspace_id),
    )


async def _has_usable_workspace_admin(pool: asyncpg.Pool, authz, workspace_urn_value: str) -> bool:
    """True when at least one SpiceDB workspace.admin maps to an active principal."""
    relationships = await authz.read_relationships(
        resource_type="workspace",
        resource_urn=workspace_urn_value,
        relation="admin",
    )
    if not relationships:
        return False
    rows = await pool.fetch("SELECT urn, status FROM principal")
    by_object_id = index_by_spicedb_object_id(rows)
    for rel in relationships:
        subject = rel.get("subject", {}).get("object", {})
        if subject.get("objectType") != "principal":
            continue
        row = by_object_id.get(subject.get("objectId", ""))
        if row is not None and row["status"] == "active":
            return True
    return False


async def _ensure_bootstrap_admin_principal(
    pool: asyncpg.Pool,
    *,
    tenant_id: str,
    admin_urn: str,
    secret: str,
) -> None:
    existing = await pool.fetchrow("SELECT urn, status FROM principal WHERE urn = $1", admin_urn)
    if existing is None:
        await pool.execute(
            """
            INSERT INTO principal (urn, type, tenant_id, display_name, on_behalf_of, country, client_secret, client_secret_hash, status)
            VALUES ($1, 'user', $2, $3, NULL, $4, NULL, $5, 'active')
            """,
            admin_urn,
            tenant_id,
            os.environ.get("HOLON_BOOTSTRAP_ADMIN_DISPLAY_NAME", "Instance Admin"),
            os.environ.get("HOLON_BOOTSTRAP_ADMIN_COUNTRY", "FR"),
            hash_client_secret(secret),
        )
        return
    await pool.execute(
        "UPDATE principal SET client_secret = NULL, client_secret_hash = $1, status = 'active' WHERE urn = $2",
        hash_client_secret(secret),
        admin_urn,
    )


async def _grant_tenant_admin(authz, *, tenant_urn_value: str, subject_urn: str) -> None:
    await authz.write_relationship(
        resource_type="tenant",
        resource_urn=tenant_urn_value,
        relation="admin",
        subject_urn=subject_urn,
    )


async def _backfill_tenant_admins(pool: asyncpg.Pool, authz) -> None:
    """Copy first-workspace admins once, for tenants that predate tenant admin.

    The marker is set after the tenant has been considered, including when it
    already has an admin or has nothing to copy. Removing every tenant admin
    afterwards stays removed. A group admin is stored as principal#member, so
    leaving the group drops the right. A direct workspace admin is copied once.
    """
    pending = await pool.fetch("SELECT tenant_id FROM tenant WHERE admin_backfill_done = false")
    for tenant in pending:
        t_urn = tenant_urn(tenant["tenant_id"])
        existing = await authz.read_relationships(
            resource_type="tenant", resource_urn=t_urn, relation="admin",
        )
        if not existing:
            workspaces = await list_workspaces(pool, tenant["tenant_id"])
            if workspaces:
                await _copy_workspace_admins(authz, tenant["tenant_id"], t_urn, workspaces[0]["workspace_id"])
        await pool.execute(
            "UPDATE tenant SET admin_backfill_done = true WHERE tenant_id = $1",
            tenant["tenant_id"],
        )


async def _copy_workspace_admins(authz, tenant_id: str, t_urn: str, workspace_id: str) -> None:
    w_urn = workspace_urn(tenant_id, workspace_id)
    admins = await authz.read_relationships(
        resource_type="workspace", resource_urn=w_urn, relation="admin",
    )
    for rel in admins:
        subject = rel.get("subject") or {}
        obj = subject.get("object") or {}
        if obj.get("objectType") != "principal":
            continue
        object_id = obj.get("objectId") or ""
        if not object_id:
            continue
        subject_urn = urn_from_spicedb_object_id(object_id)
        # A group admin stays a userset. Removing a member drops tenant
        # approve immediately. A direct workspace admin is copied once:
        # tenant admin is then its own right, not the first workspace.
        optional = subject.get("optionalRelation")
        if optional not in (None, "member"):
            continue
        await authz.write_relationship(
            resource_type="tenant",
            resource_urn=t_urn,
            relation="admin",
            subject_urn=subject_urn,
            optional_subject_relation=optional,
        )
        emit_audit(
            category="identity",
            action="identity.permission.granted",
            outcome="success",
            tenant_id=tenant_id,
            actor_urn="system:bootstrap",
            actor_type="service_account",
            resource_type="tenant",
            resource_urn=t_urn,
            permission="admin",
            reason="backfill tenant admin from the first workspace",
            extra={"subjectUrn": subject_urn, "subjectRelation": optional},
        )
