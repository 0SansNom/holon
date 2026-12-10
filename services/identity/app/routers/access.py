"""Workspace and project ReBAC grants."""
from __future__ import annotations

import os

from fastapi import APIRouter, Depends

from holon_common import HolonError, Principal, build_urn

from .. import deps
from ..access_ops import _apply_access_change, _require_grant_target
from ..deps import (
    AccessRequest,
    CreateProjectRequest,
    _fetch_principal,
    current_principal,
)
from ..directory import (
    VALID_PROJECT_RELATIONS,
    VALID_WORKSPACE_RELATIONS,
    create_project,
    get_project,
    list_projects,
    project_urn,
    workspace_urn,
)
from ..governance import (
    _access_listing,
    _authorize_project_governance,
    _resolve_workspace_governance,
    _select_project,
    _validate_project_relation,
    _validate_relation,
)


router = APIRouter()


@router.post("/principals/{principal_urn:path}/access/grant")
async def grant_access(
    principal_urn: str, request: AccessRequest, principal: Principal = Depends(current_principal)
) -> dict:
    _validate_relation(request.relation)
    target = await _fetch_principal(deps.pool, principal_urn)
    if target is None:
        raise HolonError.not_found('PrincipalNotFound', f"unknown principal: {principal_urn}")
    tid, wid = await _resolve_workspace_governance(
        principal, tenant_id=target.tenant_id, workspace_id=request.workspace_id
    )
    target = await _require_grant_target(principal_urn, tenant_id=tid)
    await _apply_access_change(
        granted=True,
        target=target,
        resource_type="workspace",
        resource_urn=workspace_urn(tid, wid),
        relation=request.relation,
        actor=principal,
        tenant_id=tid,
        workspace_id=wid,
    )
    return {"status": "granted", "principalUrn": principal_urn, "relation": request.relation, "workspace_id": wid}



@router.post("/principals/{principal_urn:path}/access/revoke")
async def revoke_access(
    principal_urn: str, request: AccessRequest, principal: Principal = Depends(current_principal)
) -> dict:
    """Revoke workspace access for a principal."""
    _validate_relation(request.relation)
    target = await _fetch_principal(deps.pool, principal_urn)
    if target is None:
        raise HolonError.not_found('PrincipalNotFound', f"unknown principal: {principal_urn}")
    tid, wid = await _resolve_workspace_governance(
        principal, tenant_id=target.tenant_id, workspace_id=request.workspace_id
    )
    await _apply_access_change(
        granted=False,
        target=target,
        resource_type="workspace",
        resource_urn=workspace_urn(tid, wid),
        relation=request.relation,
        actor=principal,
        tenant_id=tid,
        workspace_id=wid,
    )
    return {"status": "revoked", "principalUrn": principal_urn, "relation": request.relation, "workspace_id": wid}



@router.get("/access")
async def list_workspace_access(
    workspace_id: str | None = None, principal: Principal = Depends(current_principal)
) -> list[dict]:
    """List principals holding access relations on the workspace."""
    tid, wid = await _resolve_workspace_governance(
        principal, tenant_id=principal.tenant_id, workspace_id=workspace_id
    )
    return await _access_listing("workspace", workspace_urn(tid, wid), VALID_WORKSPACE_RELATIONS)



@router.post("/projects", status_code=201)
async def create_project_endpoint(request: CreateProjectRequest, principal: Principal = Depends(current_principal)) -> dict:
    """Create a project within a workspace."""
    tid, wid = await _resolve_workspace_governance(
        principal, tenant_id=principal.tenant_id, workspace_id=request.workspace_id
    )
    urn = project_urn(tid, wid, request.name)
    if await get_project(deps.pool, urn) is not None:
        raise HolonError.conflict('ProjectAlreadyExists', f"project already exists: {request.name}", name=request.name)
    project = await create_project(deps.pool, tenant_id=tid, workspace_id=wid, name=request.name)
    await deps.authz.write_relationship(
        resource_type="project",
        resource_urn=urn,
        relation="parent_workspace",
        subject_type="workspace",
        subject_urn=workspace_urn(tid, wid),
    )
    return project



@router.get("/projects")
async def list_projects_endpoint(principal: Principal = Depends(current_principal)) -> list[dict]:
    return await list_projects(deps.pool, principal.tenant_id)



def _project_lookup_principals() -> set[str]:
    configured = os.environ.get("HOLON_PROJECT_LOOKUP_PRINCIPALS")
    if configured is not None:
        return {urn.strip() for urn in configured.split(",") if urn.strip()}
    return {build_urn(deps.TENANT_ID, "global", "service-account", "knowledge-project-validator")}


@router.get("/internal/projects/{urn:path}")
async def get_project_by_urn(urn: str, principal: Principal = Depends(current_principal)) -> dict:
    """Exact-URN existence check for services validating a project
    reference in any tenant. Only the platform service accounts listed in
    `HOLON_PROJECT_LOOKUP_PRINCIPALS` may call it."""
    if principal.type != "service_account" or principal.urn not in _project_lookup_principals():
        raise HolonError.forbidden("ProjectLookupForbidden", "project lookup by URN is internal")
    project = await get_project(deps.pool, urn)
    if project is None:
        raise HolonError.not_found("ProjectNotFound", f"unknown project: {urn}")
    return {key: project[key] for key in ("urn", "tenant_id", "workspace_id", "name")}


@router.get("/projects/{name}")
async def get_project_endpoint(
    name: str, principal: Principal = Depends(current_principal), workspace_id: str | None = None
) -> dict:
    return await _select_project(principal, name, workspace_id)



@router.post("/projects/{name}/principals/{principal_urn:path}/access/grant")
async def grant_project_access(
    name: str,
    principal_urn: str,
    request: AccessRequest,
    principal: Principal = Depends(current_principal),
    workspace_id: str | None = None,
) -> dict:
    p_urn = await _authorize_project_governance(principal, name, workspace_id)
    _validate_project_relation(request.relation)
    target = await _require_grant_target(principal_urn, tenant_id=principal.tenant_id)
    await _apply_access_change(
        granted=True,
        target=target,
        resource_type="project",
        resource_urn=p_urn,
        relation=request.relation,
        actor=principal,
        tenant_id=principal.tenant_id,
    )
    return {"status": "granted", "principalUrn": principal_urn, "project": name, "relation": request.relation}



@router.post("/projects/{name}/principals/{principal_urn:path}/access/revoke")
async def revoke_project_access(
    name: str,
    principal_urn: str,
    request: AccessRequest,
    principal: Principal = Depends(current_principal),
    workspace_id: str | None = None,
) -> dict:
    p_urn = await _authorize_project_governance(principal, name, workspace_id)
    _validate_project_relation(request.relation)
    target = await _require_grant_target(principal_urn, tenant_id=principal.tenant_id)
    await _apply_access_change(
        granted=False,
        target=target,
        resource_type="project",
        resource_urn=p_urn,
        relation=request.relation,
        actor=principal,
        tenant_id=principal.tenant_id,
    )
    return {"status": "revoked", "principalUrn": principal_urn, "project": name, "relation": request.relation}



@router.get("/projects/{name}/access")
async def list_project_access(
    name: str, principal: Principal = Depends(current_principal), workspace_id: str | None = None
) -> list[dict]:
    """List principals with direct grants on the project."""
    p_urn = await _authorize_project_governance(principal, name, workspace_id)
    return await _access_listing("project", p_urn, VALID_PROJECT_RELATIONS)

