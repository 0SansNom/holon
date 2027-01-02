"""Shared authz helpers for the ontology governance surface."""

from __future__ import annotations

import logging
import os
from typing import Optional

from holon_common import HolonError, Principal, build_urn, issue_token

from ... import core, ontology
from ...ontology_http import ontology_http_error

logger = logging.getLogger("knowledge.ontology_admin")

IDENTITY_URL = os.environ["HOLON_IDENTITY_URL"]
IDENTITY_VALIDATOR_URN = build_urn(core.TENANT_ID, "global", "service-account", "knowledge-project-validator")

_ALLOWED_CLASSIFICATIONS = {"public", "internal", "confidential", "restricted"}


def _identity_validation_token() -> str:
    """Mints a short-lived service-account token directly (same trust
    level already extended to every service holding `HOLON_JWT_SECRET`,
    e.g. Intelligence's `_indexer_token`) rather than round-tripping
    through Identity's `/token` — this is an internal existence-check
    call (`GET /projects/{name}`), not a client-facing sign-in.
    """
    principal = Principal(
        urn=IDENTITY_VALIDATOR_URN,
        type="service_account",
        tenant_id=core.TENANT_ID,
        display_name="Knowledge Project Validator",
    )
    return issue_token(
        principal, core.JWT_SECRET, ttl_seconds=60, kid=core.JWT_ACTIVE_KID, secrets=core.JWT_SECRETS
    )

async def _authorize_ontology_governance(principal: Principal, workspace_id: str) -> None:
    """Ontology lifecycle changes (versioning/publication) are a
    governance action, same tier as `create_relation_type` — the
    workspace's own `approve` permission (admin-only), not
    `_authorize_object_type` (there's no read/write of instance data
    happening here). `workspace_id` comes from `core.current_workspace` —
    the caller-specified workspace, never the bootstrap constant, so this
    check means something for a non-bootstrap tenant too.
    """
    decision = await core.authz.authorize(
        principal,
        resource_type="workspace",
        resource_urn=ontology.workspace_urn(principal.tenant_id, workspace_id),
        permission="approve",
    )
    if not decision.allowed:
        raise HolonError.forbidden("PermissionDenied", decision.reason)


async def _authorize_workspace_read(principal: Principal, workspace_id: str) -> None:
    decision = await core.authz.authorize(
        principal,
        resource_type="workspace",
        resource_urn=ontology.workspace_urn(principal.tenant_id, workspace_id),
        permission="read",
    )
    if not decision.allowed:
        raise HolonError.forbidden("PermissionDenied", decision.reason)


async def _authorize_marking_administer(
    principal: Principal, workspace_id: str, marking_name: str
) -> None:
    """Grant/revoke clearance: marking `administer`, tenant `admin`, or
    default/bootstrap workspace `approve` — never an arbitrary caller-supplied
    workspace."""
    marking_urn = build_urn(principal.tenant_id, "global", "marking", marking_name)
    agent_administers = await core.authz.check_rebac(principal.urn, "marking", marking_urn, "administer")
    if agent_administers and principal.on_behalf_of:
        agent_administers = await core.authz.check_rebac(
            principal.on_behalf_of, "marking", marking_urn, "administer"
        )
    if agent_administers:
        return
    tenant_urn = build_urn(principal.tenant_id, "global", "tenant", principal.tenant_id)
    tenant_admin = await core.authz.check_rebac(principal.urn, "tenant", tenant_urn, "admin")
    if tenant_admin and principal.on_behalf_of:
        tenant_admin = await core.authz.check_rebac(principal.on_behalf_of, "tenant", tenant_urn, "admin")
    if tenant_admin:
        return
    await _authorize_ontology_governance(principal, core.WORKSPACE_ID)


async def _object_type_for_governance(principal: Principal, name: str, permission: str) -> str:
    """Resolves an ObjectType by its tenant-wide name and authorizes
    `permission` on the workspace it belongs to (its URN's workspace), not on
    whichever workspace the request names — otherwise an admin of one
    workspace could govern another workspace's types."""
    try:
        urn = await core._object_type_urn_for(name, tenant_id=principal.tenant_id)
    except KeyError as exc:
        raise HolonError.not_found('ObjectTypeNotFound', f"unknown ObjectType: {name}") from exc
    home = ontology.workspace_of(urn)
    if permission == "approve":
        await _authorize_ontology_governance(principal, home)
    else:
        await _authorize_ontology_write(principal, home)
    return urn


async def _authorize_ontology_write(principal: Principal, workspace_id: str) -> None:
    """Branch creation is a lighter-weight governance action than
    publishing — workspace `write` (editor+), not `approve` (admin-only).
    This is what makes review meaningful: the same role separation
    Actions already rely on for `action_approval` (an editor can request,
    only an admin can decide), not a same-URN check.
    """
    decision = await core.authz.authorize(
        principal,
        resource_type="workspace",
        resource_urn=ontology.workspace_urn(principal.tenant_id, workspace_id),
        permission="write",
    )
    if not decision.allowed:
        raise HolonError.forbidden("PermissionDenied", decision.reason)


async def _authorize_shared_property_type(principal: Principal, urn: str, permission: str) -> None:
    """Per-URN ReBAC for Shared Property Types (parent_workspace cascade)."""
    decision = await core.authz.authorize(
        principal,
        resource_type="shared_property_type",
        resource_urn=urn,
        permission=permission,
    )
    if not decision.allowed:
        raise HolonError.forbidden("PermissionDenied", decision.reason)


async def _authorize_relation_type(principal: Principal, urn: str, permission: str) -> None:
    """Per-URN ReBAC for RelationTypes / Link Types."""
    decision = await core.authz.authorize(
        principal,
        resource_type="relation_type",
        resource_urn=urn,
        permission=permission,
    )
    if not decision.allowed:
        raise HolonError.forbidden("PermissionDenied", decision.reason)


async def _authorize_value_type(principal: Principal, urn: str, permission: str) -> None:
    """Per-URN ReBAC for Value Types (parent_workspace + optional project)."""
    decision = await core.authz.authorize(
        principal,
        resource_type="value_type",
        resource_urn=urn,
        permission=permission,
    )
    if not decision.allowed:
        raise HolonError.forbidden("PermissionDenied", decision.reason)


async def _link_relation_type_to_project(relation_urn: str, project_urn: Optional[str]) -> None:
    await _link_resource_to_project(
        resource_type="relation_type", resource_urn=relation_urn, project_urn=project_urn
    )


async def _link_resource_to_project(
    *, resource_type: str, resource_urn: str, project_urn: Optional[str]
) -> None:
    """Reconcile SpiceDB `parent_project` for a single-valued Postgres
    `project_urn` (ObjectType publish path and Shared Property Type CRUD).
    """
    await core.authz.set_single_subject(
        resource_type=resource_type,
        resource_urn=resource_urn,
        relation="parent_project",
        subject_type="project",
        subject_urn=project_urn,
    )


async def _link_object_type_to_project(object_type_urn: str, project_urn: Optional[str]) -> None:
    """ObjectType publish/merge → SpiceDB parent_project reconcile."""
    await _link_resource_to_project(
        resource_type="object_type", resource_urn=object_type_urn, project_urn=project_urn
    )


async def _validate_optional_project_urn(project_urn: Optional[str], tenant_id: str) -> Optional[str]:
    if project_urn is None:
        return None
    cleaned = project_urn.strip() if isinstance(project_urn, str) else ""
    if not cleaned:
        return None
    from ...ontology.publishing import _validate_project_scope

    try:
        await _validate_project_scope(
            identity_url=IDENTITY_URL,
            project_urn=cleaned,
            identity_token=_identity_validation_token(),
            tenant_id=tenant_id,
        )
    except ValueError as exc:
        raise ontology_http_error(exc, 'InvalidProjectScope') from exc
    return cleaned


def _validate_resource_type(resource_type: str) -> None:
    if resource_type not in ontology.ALLOWED_RESOURCE_TYPES:
        raise HolonError.invalid_argument('InvalidResourceType', f"unknown resource_type: {resource_type!r} (expected one of {sorted(ontology.ALLOWED_RESOURCE_TYPES)})",
        )

