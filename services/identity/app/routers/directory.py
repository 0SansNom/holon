"""Tenants, workspaces, principals, groups."""
from __future__ import annotations

import uuid

import asyncpg
from fastapi import APIRouter, Depends

from holon_common import EventActor, EventEnvelope, HolonError, Principal, outbox
from holon_common.audit import emit_audit
from holon_common.auth import mark_tenant_active, mark_tenant_disabled
from holon_common.correlation import current_correlation_id

from .. import deps
from ..access_ops import (
    _apply_access_change,
    _enqueue_principal_status_event,
    _require_grant_target,
    _require_group,
    provision_principal,
)
from ..deps import (
    CreatePrincipalRequest,
    CreateTenantRequest,
    CreateWorkspaceRequest,
    GroupMemberRequest,
    StatusRequest,
    _fetch_principal,
    _principal_from_row,
    current_principal,
)
from ..directory import (
    create_tenant,
    create_workspace,
    get_tenant,
    get_workspace,
    list_tenants,
    list_workspaces,
    list_workspaces_by_id,
    set_workspace_status,
    tenant_urn,
    workspace_urn,
)
from ..governance import (
    _access_listing,
    _authorize_bootstrap_governance,
    _authorize_principal_governance,
    _authorize_workspace_governance,
    _delete_relationship_or_reraise,
)


router = APIRouter()


@router.get("/principals", response_model=list[Principal])
async def list_principals(principal: Principal = Depends(current_principal)) -> list[Principal]:
    """List principals belonging to the caller's tenant."""
    rows = await deps.pool.fetch(
        "SELECT * FROM principal WHERE tenant_id = $1 ORDER BY urn", principal.tenant_id
    )
    return [_principal_from_row(row) for row in rows]



@router.get("/tenants")
async def tenants_list(principal: Principal = Depends(current_principal)) -> list[dict]:
    await _authorize_bootstrap_governance(principal)
    return await list_tenants(deps.pool)



@router.post("/tenants", status_code=201)
async def tenants_create(request: CreateTenantRequest, principal: Principal = Depends(current_principal)) -> dict:
    """Create a new tenant."""
    await _authorize_bootstrap_governance(principal)
    t_urn = tenant_urn(request.tenant_id)
    existing = await get_tenant(deps.pool, request.tenant_id)
    if existing is not None:
        admins = await deps.authz.read_relationships(
            resource_type="tenant", resource_urn=t_urn, relation="admin",
        )
        if admins:
            raise HolonError.conflict('TenantAlreadyExists', f"tenant already exists: {request.tenant_id}")
        await _grant_new_tenant(request.tenant_id, t_urn, principal)
        return existing
    created = await create_tenant(deps.pool, tenant_id=request.tenant_id, display_name=request.display_name)
    try:
        await _grant_new_tenant(request.tenant_id, t_urn, principal)
    except Exception:
        await deps.pool.execute("DELETE FROM tenant WHERE tenant_id = $1", request.tenant_id)
        raise
    return created



@router.post("/tenants/{tenant_id}/status")
async def tenants_set_status(
    tenant_id: str, request: StatusRequest, principal: Principal = Depends(current_principal)
) -> dict:
    await _authorize_bootstrap_governance(principal)
    if await get_tenant(deps.pool, tenant_id) is None:
        raise HolonError.not_found('TenantNotFound', f"unknown tenant: {tenant_id}")
    event_id = uuid.uuid4().hex
    event = EventEnvelope(
        event_id=event_id,
        event_type="identity.tenant.status_changed",
        tenant_id=tenant_id,
        workspace_id=deps.WORKSPACE_ID,
        aggregate_type="Tenant",
        aggregate_id=tenant_id,
        correlation_id=current_correlation_id() or event_id,
        partition_key=f"{tenant_id}/status",
        producer="identity-platform@0.1.0",
        actor=EventActor(type=principal.type, urn=principal.urn, on_behalf_of=principal.on_behalf_of),
        payload={"tenant_id": tenant_id, "status": request.status},
    )
    async with deps.pool.acquire() as conn:
        async with conn.transaction():
            updated = await conn.fetchrow(
                "UPDATE tenant SET status = $2 WHERE tenant_id = $1 "
                "RETURNING tenant_id, display_name, status",
                tenant_id,
                request.status,
            )
            await outbox.enqueue(conn, event)
    if request.status == "active":
        mark_tenant_active(tenant_id)
    else:
        mark_tenant_disabled(tenant_id)
    emit_audit(
        category="identity",
        action="identity.tenant.status_changed",
        outcome="success",
        tenant_id=tenant_id,
        actor_urn=principal.urn,
        actor_type=principal.type,
        resource_type="tenant",
        resource_urn=f"hl:{tenant_id}:global:tenant:{tenant_id}",
        extra={"status": request.status},
    )
    return dict(updated)  # type: ignore[arg-type]



@router.get("/workspaces")
async def workspaces_list(
    tenant_id: str | None = None, principal: Principal = Depends(current_principal)
) -> list[dict]:
    # Callers see workspaces in their own tenant unless bootstrap admin lists all.
    try:
        await _authorize_bootstrap_governance(principal)
    except HolonError as exc:
        if exc.status_code != 403:
            raise
        return await list_workspaces(deps.pool, principal.tenant_id)
    return await list_workspaces(deps.pool, tenant_id)



@router.post("/workspaces", status_code=201)
async def workspaces_create(
    request: CreateWorkspaceRequest, principal: Principal = Depends(current_principal)
) -> dict:
    tenant = await get_tenant(deps.pool, request.tenant_id)
    if tenant is None:
        raise HolonError.not_found('TenantNotFound', f"unknown tenant: {request.tenant_id}")
    if tenant["status"] != "active":
        raise HolonError.invalid_argument('TenantDisabled', "tenant is disabled")
    # Bootstrap admins may create the first workspace on a new filiale;
    # otherwise require approve on an existing workspace in that tenant.
    await _authorize_principal_governance(principal, request.tenant_id)
    if await get_workspace(deps.pool, request.tenant_id, request.workspace_id) is not None:
        raise HolonError.conflict('WorkspaceAlreadyExists', f"workspace already exists: {request.workspace_id}")

    # Never grant workspace admin to a principal from another tenant —
    # instance admins nominate a same-tenant `initial_admin_urn`.
    if principal.tenant_id == request.tenant_id:
        admin_urn = principal.urn
    else:
        if not request.initial_admin_urn:
            raise HolonError.invalid_argument('InitialAdminRequired', "initial_admin_urn is required when creating a workspace outside your tenant "
                "(create the filiale principal first, then pass their URN)",)
        admin = await _fetch_principal(deps.pool, request.initial_admin_urn)
        if admin is None:
            raise HolonError.not_found('PrincipalNotFound', f"unknown principal: {request.initial_admin_urn}")
        if admin.tenant_id != request.tenant_id:
            raise HolonError.invalid_argument('InitialAdminTenantMismatch', "initial_admin_urn must belong to the workspace's tenant")
        admin_urn = admin.urn

    workspace = await create_workspace(
        deps.pool,
        tenant_id=request.tenant_id,
        workspace_id=request.workspace_id,
        display_name=request.display_name,
    )
    await deps.authz.write_relationship(
        resource_type="workspace",
        resource_urn=workspace_urn(request.tenant_id, request.workspace_id),
        relation="parent_tenant",
        subject_type="tenant",
        subject_urn=tenant_urn(request.tenant_id),
    )
    await deps.authz.write_relationship(
        resource_type="workspace",
        resource_urn=workspace_urn(request.tenant_id, request.workspace_id),
        relation="admin",
        subject_urn=admin_urn,
    )
    return workspace



@router.post("/workspaces/{workspace_id}/status")
async def workspaces_set_status(
    workspace_id: str,
    request: StatusRequest,
    principal: Principal = Depends(current_principal),
    tenant_id: str | None = None,
) -> dict:
    if tenant_id is None:
        own = await get_workspace(deps.pool, principal.tenant_id, workspace_id)
        if own is not None:
            tenant_id = principal.tenant_id
        else:
            matches = await list_workspaces_by_id(deps.pool, workspace_id)
            if not matches:
                raise HolonError.not_found('WorkspaceNotFound', f"unknown workspace: {workspace_id}")
            if len(matches) > 1:
                raise HolonError.conflict(
                    "WorkspaceIdAmbiguous",
                    f"workspace {workspace_id!r} exists in several tenants; pass tenant_id",
                )
            tenant_id = matches[0]["tenant_id"]
    ws = await get_workspace(deps.pool, tenant_id, workspace_id)
    if ws is None:
        raise HolonError.not_found('WorkspaceNotFound', f"unknown workspace: {workspace_id}")
    await _authorize_workspace_governance(principal, tenant_id, workspace_id, allow_disabled=True)
    updated = await set_workspace_status(deps.pool, tenant_id, workspace_id, request.status)
    return updated  # type: ignore[return-value]


async def _grant_new_tenant(tenant_id: str, tenant_urn_value: str, principal: Principal) -> None:
    """Grant tenant admin and membership, with the permission event and audit.

    A failure revokes the relationships this call managed to write, with the
    matching permission event and audit. If that revoke cannot be recorded,
    the relationship is still removed.
    """
    granted: list[str] = []
    try:
        for relation in ("admin", "member"):
            await _apply_access_change(
                granted=True,
                target=principal,
                resource_type="tenant",
                resource_urn=tenant_urn_value,
                relation=relation,
                actor=principal,
                tenant_id=tenant_id,
                optional_subject_relation=None,
            )
            granted.append(relation)
    except Exception:
        for relation in granted:
            try:
                await _apply_access_change(
                    granted=False,
                    target=principal,
                    resource_type="tenant",
                    resource_urn=tenant_urn_value,
                    relation=relation,
                    actor=principal,
                    tenant_id=tenant_id,
                    optional_subject_relation=None,
                )
            except Exception:
                await _delete_relationship_or_reraise(
                    resource_type="tenant",
                    resource_urn=tenant_urn_value,
                    relation=relation,
                    subject_urn=principal.urn,
                )
        raise



@router.post("/principals", status_code=201)
async def principals_create(
    request: CreatePrincipalRequest, principal: Principal = Depends(current_principal)
) -> dict:
    tenant = await get_tenant(deps.pool, request.tenant_id)
    if tenant is None:
        raise HolonError.not_found('TenantNotFound', f"unknown tenant: {request.tenant_id}")
    await _authorize_principal_governance(principal, request.tenant_id)
    if request.type == "group" and request.on_behalf_of:
        raise HolonError.invalid_argument("GroupCannotDelegate", "a group cannot act on behalf of another principal")
    try:
        row = await provision_principal(
            tenant_id=request.tenant_id,
            type=request.type,
            local_name=request.local_name,
            display_name=request.display_name,
            country=request.country,
            on_behalf_of=request.on_behalf_of,
            client_secret=request.client_secret,
            actor=principal,
        )
    except asyncpg.UniqueViolationError as exc:
        raise HolonError.conflict('PrincipalAlreadyExists', "principal already exists") from exc
    # Never return client_secret in list form; include once at create for
    # service accounts / users. Groups cannot authenticate.
    payload = {
        "urn": row["urn"],
        "type": row["type"],
        "tenant_id": row["tenant_id"],
        "display_name": row["display_name"],
        "on_behalf_of": row["on_behalf_of"],
        "country": row["country"],
        "status": row["status"],
    }
    if request.type != "group":
        payload["client_secret"] = row["client_secret"]
    return payload



@router.post("/principals/{principal_urn:path}/status")
async def principals_set_status(
    principal_urn: str, request: StatusRequest, principal: Principal = Depends(current_principal)
) -> dict:
    target = await _fetch_principal(deps.pool, principal_urn)
    if target is None:
        raise HolonError.not_found('PrincipalNotFound', f"unknown principal: {principal_urn}")
    await _authorize_principal_governance(principal, target.tenant_id)
    updated = await _enqueue_principal_status_event(
        target_principal_urn=principal_urn,
        status=request.status,
        actor=principal,
        tenant_id=target.tenant_id,
    )
    if updated is None:
        raise HolonError.not_found('PrincipalNotFound', f"unknown principal: {principal_urn}")
    return {k: updated[k] for k in ("urn", "type", "tenant_id", "display_name", "status")}



@router.get("/principals/{group_urn:path}/members")
async def list_group_members(group_urn: str, principal: Principal = Depends(current_principal)) -> list[dict]:
    group = await _require_group(group_urn)
    if group.tenant_id != principal.tenant_id:
        raise HolonError.invalid_argument("CrossTenantPrincipal", "principal belongs to another tenant")
    return await _access_listing("principal", group_urn, {"member"})



@router.post("/principals/{group_urn:path}/members", status_code=201)
async def add_group_member(
    group_urn: str, request: GroupMemberRequest, principal: Principal = Depends(current_principal)
) -> dict:
    group = await _require_group(group_urn)
    await _authorize_principal_governance(principal, group.tenant_id)
    member = await _require_grant_target(request.principal_urn, tenant_id=group.tenant_id)
    if member.type == "group":
        raise HolonError.invalid_argument("NestedGroupForbidden", "group membership is one level only")
    if member.urn == group.urn:
        raise HolonError.invalid_argument("GroupCannotContainSelf", "a group cannot contain itself")
    await _apply_access_change(
        granted=True,
        target=member,
        resource_type="principal",
        resource_urn=group.urn,
        relation="member",
        actor=principal,
        tenant_id=group.tenant_id,
        audit_action="identity.group.member_added",
    )
    return {"status": "added", "groupUrn": group.urn, "memberUrn": member.urn}



@router.delete("/principals/{group_urn:path}/members/{member_urn:path}")
async def remove_group_member(
    group_urn: str, member_urn: str, principal: Principal = Depends(current_principal)
) -> dict:
    group = await _require_group(group_urn)
    await _authorize_principal_governance(principal, group.tenant_id)
    member = await _require_grant_target(member_urn, tenant_id=group.tenant_id)
    await _apply_access_change(
        granted=False,
        target=member,
        resource_type="principal",
        resource_urn=group.urn,
        relation="member",
        actor=principal,
        tenant_id=group.tenant_id,
        audit_action="identity.group.member_removed",
    )
    return {"status": "removed", "groupUrn": group.urn, "memberUrn": member.urn}

