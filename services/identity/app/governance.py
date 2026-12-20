"""Identity workspace / project / bootstrap governance and listing."""
from __future__ import annotations

import httpx

from holon_common import HolonError, Principal

from . import deps
from .directory import (
    VALID_PROJECT_RELATIONS,
    VALID_WORKSPACE_RELATIONS,
    get_workspace,
    list_projects,
    list_workspaces,
    tenant_urn,
    workspace_urn,
)


async def _authorize_bootstrap_governance(principal: Principal) -> None:
    """Authorize tenant creation on the bootstrap workspace."""
    decision = await deps.authz.authorize(
        principal,
        resource_type="workspace",
        resource_urn=workspace_urn(deps.TENANT_ID, deps.WORKSPACE_ID),
        permission="approve",
    )
    if not decision.allowed:
        raise HolonError.forbidden("PermissionDenied", decision.reason)

async def _authorize_workspace_governance(
    principal: Principal, tenant_id: str, workspace_id: str, *, allow_disabled: bool = False
) -> str:
    """`allow_disabled`: only for changing the workspace's own status, so a
    disabled workspace can be enabled again."""
    ws = await get_workspace(deps.pool, tenant_id, workspace_id)
    if ws is None or ws["tenant_id"] != tenant_id:
        raise HolonError.not_found('WorkspaceNotFound', f"unknown workspace: {workspace_id}")
    if ws["status"] != "active" and not allow_disabled:
        raise HolonError.invalid_argument('WorkspaceDisabled', "workspace is disabled")
    w_urn = workspace_urn(tenant_id, workspace_id)
    decision = await deps.authz.authorize(
        principal, resource_type="workspace", resource_urn=w_urn, permission="approve"
    )
    if not decision.allowed:
        raise HolonError.forbidden("PermissionDenied", decision.reason)
    return w_urn

async def _delete_relationship_or_reraise(
    *,
    resource_type: str,
    resource_urn: str,
    relation: str,
    subject_urn: str,
    optional_subject_relation: str | None = None,
) -> None:
    """Idempotently delete SpiceDB relationship, erroring on store unavailability."""
    try:
        await deps.authz.delete_relationship(
            resource_type=resource_type,
            resource_urn=resource_urn,
            relation=relation,
            subject_urn=subject_urn,
            optional_subject_relation=optional_subject_relation,
        )
    except httpx.HTTPStatusError as exc:
        if exc.response is not None and exc.response.status_code == 404:
            return
        raise HolonError.unavailable("SpiceDbUnavailable", "authorization service error during grant sync") from exc
    except httpx.RequestError as exc:
        raise HolonError.unavailable("SpiceDbUnavailable", "authorization service unreachable during grant sync") from exc

async def _authorize_principal_governance(principal: Principal, tenant_id: str) -> None:
    """Creating people is a right on the tenant, not on whichever workspace comes first."""
    decision = await deps.authz.authorize(
        principal,
        resource_type="tenant",
        resource_urn=tenant_urn(tenant_id),
        permission="approve",
    )
    if not decision.allowed:
        raise HolonError.forbidden("PermissionDenied", decision.reason)

async def _authorize_tenant_audit(principal: Principal, tenant_id: str) -> None:
    """The audit trail spans every workspace of the tenant: tenant ``approve``,
    or ``approve`` on the tenant's only workspace (it then governs it all)."""
    try:
        await _authorize_principal_governance(principal, tenant_id)
        return
    except HolonError:
        workspaces = await list_workspaces(deps.pool, tenant_id)
        if len(workspaces) != 1:
            raise
    await _authorize_workspace_governance(principal, tenant_id, workspaces[0]["workspace_id"])

async def _resolve_workspace_governance(
    principal: Principal, *, tenant_id: str, workspace_id: str | None
) -> tuple[str, str]:
    """Authorize workspace governance permissions for a tenant."""
    if workspace_id:
        await _authorize_workspace_governance(principal, tenant_id, workspace_id)
        return tenant_id, workspace_id
    if tenant_id == deps.TENANT_ID:
        await _authorize_workspace_governance(principal, deps.TENANT_ID, deps.WORKSPACE_ID)
        return deps.TENANT_ID, deps.WORKSPACE_ID
    workspaces = await list_workspaces(deps.pool, tenant_id)
    if not workspaces:
        raise HolonError.invalid_argument('TenantHasNoWorkspace', f"tenant {tenant_id!r} has no workspace", tenant_id=tenant_id)
    if len(workspaces) == 1:
        await _authorize_workspace_governance(principal, tenant_id, workspaces[0]["workspace_id"])
        return tenant_id, workspaces[0]["workspace_id"]
    raise HolonError.invalid_argument(
        "WorkspaceRequired",
        f"tenant {tenant_id!r} has several workspaces; pass workspace_id",
        tenant_id=tenant_id,
    )

async def _access_listing(resource_type: str, resource_urn: str, valid_relations: set[str]) -> list[dict]:
    """Enumerate direct ReBAC grants on a resource."""
    from holon_common.spicedb_id import urn_from_spicedb_object_id

    relationships = await deps.authz.read_relationships(resource_type=resource_type, resource_urn=resource_urn)
    subjects: list[tuple[str, str]] = []
    for rel in relationships:
        relation = rel.get("relation", "")
        subject = rel.get("subject", {}).get("object", {})
        if relation not in valid_relations or subject.get("objectType") != "principal":
            continue
        subjects.append((relation, urn_from_spicedb_object_id(subject.get("objectId", ""))))
    urns = [urn for _relation, urn in subjects]
    rows = (
        await deps.pool.fetch("SELECT * FROM principal WHERE urn = ANY($1::text[])", urns)
        if urns
        else []
    )
    by_urn = {row["urn"]: row for row in rows}
    grants = []
    for relation, urn in subjects:
        row = by_urn.get(urn)
        grants.append(
            {
                "principal_urn": row["urn"] if row else urn,
                "display_name": row["display_name"] if row else None,
                "type": row["type"] if row else None,
                "relation": relation,
            }
        )
    return sorted(grants, key=lambda g: (g["principal_urn"], g["relation"]))

def _validate_relation(relation: str) -> None:
    if relation not in VALID_WORKSPACE_RELATIONS:
        raise HolonError.invalid_argument('InvalidWorkspaceRelation', f"invalid relation: {relation!r} (must be one of {sorted(VALID_WORKSPACE_RELATIONS)})",
        )

async def _select_project(principal: Principal, project_name: str, workspace_id: str | None = None) -> dict:
    """Pick the tenant project with this name. Several workspaces require workspace_id."""
    projects = await list_projects(deps.pool, principal.tenant_id)
    matches = [p for p in projects if p["name"] == project_name]
    if workspace_id is not None:
        matches = [p for p in matches if p["workspace_id"] == workspace_id]
    if not matches:
        raise HolonError.not_found('ProjectNotFound', f"unknown project: {project_name}")
    if len(matches) > 1:
        raise HolonError.conflict(
            "ProjectNameAmbiguous",
            f"project {project_name!r} exists in several workspaces; pass workspace_id",
        )
    return matches[0]


async def _authorize_project_governance(
    principal: Principal, project_name: str, workspace_id: str | None = None
) -> str:
    """Authorize project governance permissions."""
    project = await _select_project(principal, project_name, workspace_id)
    urn = project["urn"]
    decision = await deps.authz.authorize(principal, resource_type="project", resource_urn=urn, permission="approve")
    if not decision.allowed:
        raise HolonError.forbidden("PermissionDenied", decision.reason)
    return urn

def _validate_project_relation(relation: str) -> None:
    if relation not in VALID_PROJECT_RELATIONS:
        raise HolonError.invalid_argument('InvalidProjectRelation', f"invalid relation: {relation!r} (must be one of {sorted(VALID_PROJECT_RELATIONS)})",
        )