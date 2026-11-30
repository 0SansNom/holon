"""Branches on non-ObjectType ontology resources."""

from __future__ import annotations

import json
import logging
from typing import Optional

from fastapi import APIRouter, Depends, Header
from pydantic import BaseModel

from holon_common import HolonError, Principal

from ... import ontology
from ... import core
from ._auth import (
    _authorize_ontology_governance,
    _authorize_ontology_write,
    _validate_resource_type,
)

router = APIRouter()
logger = logging.getLogger("knowledge.ontology_admin")


class CreateResourceBranchRequest(BaseModel):
    branch_name: str
    proposed_definition: dict


class UpdateResourceBranchDraftRequest(BaseModel):
    proposed_definition: dict


class ReviewBranchRequest(BaseModel):
    decision: str  # "approved" | "changes_requested"
    note: Optional[str] = None


async def _governing_workspace(principal: Principal, resource_type: str, resource_name: str, requested: str) -> str:
    """A RelationType is governed by the workspace it belongs to; the other
    registries are tenant-wide and governed from the requesting workspace."""
    if resource_type == "relation_type":
        urn = await ontology.resolve_relation_type_urn(core.pool, principal.tenant_id, resource_name)
        if urn is not None:
            return ontology.workspace_of(urn)
    return requested


@router.post("/ontology-resources/{resource_type}/{resource_name}/branches", status_code=201)
async def create_resource_branch(
    resource_type: str, resource_name: str, request: CreateResourceBranchRequest, principal: Principal = Depends(core.current_principal), workspace_id: str = Depends(core.current_workspace)
) -> dict:
    """Generic branch/review for the 4 registries that aren't ObjectType
    (`ontology/resource_branching.py`) — same `write`-tier gate
    `create_branch` (ObjectType's own version) already uses. Unlike
    ObjectType, there's no structural validation of `proposed_definition`
    at this point — it's a freeform dict until review time, when it's
    validated for real by calling straight through to the target
    registry's `create_*`/`update_*`.
    """
    _validate_resource_type(resource_type)
    workspace_id = await _governing_workspace(principal, resource_type, resource_name, workspace_id)
    await _authorize_ontology_write(principal, workspace_id)
    try:
        return await ontology.create_resource_branch(
            core.pool,
            resource_type=resource_type,
            resource_name=resource_name,
            branch_name=request.branch_name,
            created_by_urn=principal.urn,
            tenant_id=principal.tenant_id,
            proposed_definition=request.proposed_definition,
        )
    except ValueError as exc:
        raise HolonError.invalid_argument('BranchValidationFailed', str(exc)) from exc


@router.get("/ontology-resources/{resource_type}/{resource_name}/branches")
async def list_resource_branches(
    resource_type: str, resource_name: str, principal: Principal = Depends(core.current_principal)
) -> list[dict]:
    _validate_resource_type(resource_type)
    return await ontology.list_resource_branches(
        core.pool, resource_type=resource_type, resource_name=resource_name, tenant_id=principal.tenant_id
    )


@router.get("/ontology-resources/{resource_type}/{resource_name}/branches/{branch_name}")
async def get_resource_branch(
    resource_type: str, resource_name: str, branch_name: str, principal: Principal = Depends(core.current_principal)
) -> dict:
    _validate_resource_type(resource_type)
    branch = await ontology.get_resource_branch(
        core.pool, resource_type=resource_type, resource_name=resource_name, branch_name=branch_name, tenant_id=principal.tenant_id
    )
    if branch is None:
        raise HolonError.not_found('BranchNotFound', f"unknown branch: {branch_name}")
    return branch


@router.post("/ontology-resources/{resource_type}/{resource_name}/branches/{branch_name}/draft")
async def update_resource_branch_draft(
    resource_type: str,
    resource_name: str,
    branch_name: str,
    request: UpdateResourceBranchDraftRequest,
    principal: Principal = Depends(core.current_principal), workspace_id: str = Depends(core.current_workspace),
) -> dict:
    _validate_resource_type(resource_type)
    workspace_id = await _governing_workspace(principal, resource_type, resource_name, workspace_id)
    await _authorize_ontology_write(principal, workspace_id)
    try:
        return await ontology.update_resource_branch_draft(
            core.pool,
            resource_type=resource_type,
            resource_name=resource_name,
            branch_name=branch_name,
            tenant_id=principal.tenant_id,
            proposed_definition=request.proposed_definition,
        )
    except ValueError as exc:
        raise HolonError.invalid_argument('BranchValidationFailed', str(exc)) from exc


async def _check_proposed_writeback(
    tenant_id: str, resource_name: str, branch_name: str, authorization: Optional[str]
) -> None:
    from ... import writeback_targets

    branch = await ontology.get_resource_branch(
        core.pool, resource_type="action_type", resource_name=resource_name, branch_name=branch_name, tenant_id=tenant_id,
    )
    definition = (branch or {}).get("proposed_definition") or {}
    if isinstance(definition, str):
        definition = json.loads(definition)
    try:
        await writeback_targets.check_writeback_target(
            definition.get("writeback_dataset"), definition.get("edits") or [],
            writeback_targets.bearer_token(authorization),
        )
    except ValueError as exc:
        raise HolonError.invalid_argument('BranchValidationFailed', str(exc)) from exc
    except ConnectionError as exc:
        raise HolonError.unavailable('ConnectivityUnavailable', str(exc)) from exc


@router.post("/ontology-resources/{resource_type}/{resource_name}/branches/{branch_name}/review")
async def review_resource_branch(
    resource_type: str,
    resource_name: str,
    branch_name: str,
    request: ReviewBranchRequest,
    principal: Principal = Depends(core.current_principal), workspace_id: str = Depends(core.current_workspace),
    authorization: Optional[str] = Header(None),
) -> dict:
    """The merge gate — workspace `approve` (admin-only), same tier as
    `review_branch` (ObjectType's own version). `decision == "approved"`
    calls straight through to the target registry's real `create_*`/
    `update_*`, so every existing structural validation those functions
    already do still applies unchanged.
    """
    _validate_resource_type(resource_type)
    workspace_id = await _governing_workspace(principal, resource_type, resource_name, workspace_id)
    await _authorize_ontology_governance(principal, workspace_id)
    if resource_type == "action_type" and request.decision == "approved":
        await _check_proposed_writeback(principal.tenant_id, resource_name, branch_name, authorization)
    try:
        return await ontology.review_resource_branch(
            core.pool,
            resource_type=resource_type,
            resource_name=resource_name,
            branch_name=branch_name,
            reviewer_urn=principal.urn,
            decision=request.decision,
            note=request.note,
            tenant_id=principal.tenant_id,
            workspace_id=workspace_id,
        )
    except ValueError as exc:
        raise HolonError.invalid_argument('BranchValidationFailed', str(exc)) from exc


@router.get("/ontology-resources/{resource_type}/{resource_name}/branches/{branch_name}/reviews")
async def list_resource_branch_reviews(
    resource_type: str, resource_name: str, branch_name: str, principal: Principal = Depends(core.current_principal)
) -> list[dict]:
    _validate_resource_type(resource_type)
    branch = await ontology.get_resource_branch(
        core.pool, resource_type=resource_type, resource_name=resource_name, branch_name=branch_name, tenant_id=principal.tenant_id
    )
    if branch is None:
        raise HolonError.not_found('BranchNotFound', f"unknown branch: {branch_name}")
    return await ontology.list_resource_branch_reviews(core.pool, branch["id"])
