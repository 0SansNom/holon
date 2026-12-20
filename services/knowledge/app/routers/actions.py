"""The Action approval workflow — approve/reject/compensate lifecycle for
high-risk Actions, and the internal saga-compensation endpoint Automation's
Workflow Engine calls on Step-2 failure. Actual Action invocation is
generic over any ObjectType (`routers/objects/generic.py`).
"""

from __future__ import annotations

import logging
from typing import Optional

from fastapi import APIRouter, Depends
from pydantic import BaseModel

from holon_common import HolonError, Principal, build_urn, require_tenant_match

from .. import actions, ontology
from .. import core

router = APIRouter()
logger = logging.getLogger("knowledge.approvals")


async def _approval_object_type_urn(approval: dict) -> Optional[str]:
    """Target ObjectType URN, or None when the action type is gone."""
    definition = await actions._get_action_definition(core.pool, approval["tenant_id"], approval["action_name"])
    if definition is None:
        return None
    return await core._object_type_urn_for(definition["target_object_type"], tenant_id=approval["tenant_id"])


async def _readable_object_type_urn(approval: dict) -> Optional[str]:
    """Target ObjectType URN, or None when it cannot be resolved. Never raises."""
    try:
        return await _approval_object_type_urn(approval)
    except Exception:
        logger.exception("approval %s: could not resolve its object type", approval.get("id"))
        return None


async def _require_approval_access(approval: dict, principal: Principal, permission: str) -> str:
    """Tenant fence, then permission on the target type. An unresolvable type is a 404."""
    require_tenant_match(principal, approval["tenant_id"])
    object_type_urn = await _readable_object_type_urn(approval)
    if object_type_urn is None:
        raise HolonError.not_found(
            "ApprovalNotFound",
            f"approval {approval['id']} not found",
            approval_id=approval["id"],
        )
    await core._authorize_object_type(principal, object_type_urn, permission)
    return object_type_urn


class ApprovalDecisionRequest(BaseModel):
    note: Optional[str] = None


class CompensationRequest(BaseModel):
    error: str


def _require_workflow_engine(principal: Principal) -> None:
    """Verify that the principal is the internal Workflow Engine service account."""
    expected_urn = build_urn(core.TENANT_ID, "global", "service-account", actions.WORKFLOW_ENGINE_URN_NAME)
    if principal.type != "service_account" or principal.urn != expected_urn:
        raise HolonError.forbidden(
            "AutomationOnlyEndpoint",
            "compensate is restricted to Automation's Workflow Engine — it is not a client-facing endpoint",
        )


async def _approval_workspace(approval_id: int) -> str:
    approval = await actions.get_approval(core.pool, approval_id)
    if approval is None:
        raise HolonError.not_found("ApprovalNotFound", f"approval {approval_id} not found", approval_id=approval_id)
    return ontology.workspace_of(approval["instance_urn"])


@router.post("/internal/approvals/{approval_id}/compensate")
async def compensate_approval(
    approval_id: int, request: CompensationRequest, principal: Principal = Depends(core.current_principal)
) -> dict:
    """Compensate/revert an approval step invoked by Workflow Engine."""
    _require_workflow_engine(principal)
    try:
        return await actions.compensate_from_workflow_engine(
            core.pool, approval_id=approval_id, workspace_id=await _approval_workspace(approval_id), error=request.error
        )
    except LookupError as exc:
        raise HolonError.not_found('ActionNotFound', str(exc)) from exc
    except ValueError as exc:
        raise HolonError.conflict('ApprovalConflict', str(exc)) from exc


@router.post("/approvals/{approval_id}/approve")
async def approve_approval(
    approval_id: int, request: ApprovalDecisionRequest, principal: Principal = Depends(core.current_principal)
) -> dict:
    approval = await actions.get_approval(core.pool, approval_id)
    if approval is None:
        raise HolonError.not_found('ApprovalNotFound', f"approval {approval_id} not found", approval_id=approval_id)
    await _require_approval_access(approval, principal, "approve")
    try:
        return await actions.approve_action(
            core.pool,
            approval_id=approval_id,
            workspace_id=ontology.workspace_of(approval["instance_urn"]),
            decider=principal,
            note=request.note,
        )
    except actions.ActionValidationError as exc:
        raise exc.to_holon_error() from exc
    except LookupError as exc:
        raise HolonError.not_found('ApprovalTargetNotFound', str(exc), approval_id=approval_id) from exc
    except ValueError as exc:
        raise HolonError.conflict('ApprovalConflict', str(exc)) from exc


@router.post("/approvals/{approval_id}/reject")
async def reject_approval(
    approval_id: int, request: ApprovalDecisionRequest, principal: Principal = Depends(core.current_principal)
) -> dict:
    approval = await actions.get_approval(core.pool, approval_id)
    if approval is None:
        raise HolonError.not_found('ApprovalNotFound', f"approval {approval_id} not found", approval_id=approval_id)
    await _require_approval_access(approval, principal, "approve")
    try:
        return await actions.reject_action(
            core.pool, approval_id=approval_id, workspace_id=ontology.workspace_of(approval["instance_urn"]),
            decider=principal, note=request.note,
        )
    except ValueError as exc:
        raise HolonError.conflict('ApprovalConflict', str(exc)) from exc


@router.get("/approvals/{approval_id}")
async def get_approval_by_id(approval_id: int, principal: Principal = Depends(core.current_principal)) -> dict:
    approval = await actions.get_approval(core.pool, approval_id)
    if approval is None:
        raise HolonError.not_found('ApprovalNotFound', f"approval {approval_id} not found", approval_id=approval_id)
    await _require_approval_access(approval, principal, "read")
    return approval


@router.get("/approvals")
async def list_pending_approvals(
    status: Optional[str] = None, principal: Principal = Depends(core.current_principal)
) -> list[dict]:
    """List approvals the caller is authorized to read on the target ObjectType."""
    rows = await actions.list_approvals(core.pool, principal.tenant_id, status=status)
    visible: list[dict] = []
    for row in rows:
        object_type_urn = await _readable_object_type_urn(row)
        if object_type_urn is None:
            continue
        if await core._is_authorized_read(principal, object_type_urn):
            visible.append(row)
    return visible
