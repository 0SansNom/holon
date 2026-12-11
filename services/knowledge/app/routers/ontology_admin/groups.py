"""ObjectType groups and object sets."""

from __future__ import annotations

import logging
from typing import Optional

from fastapi import APIRouter, Depends, Response
from pydantic import BaseModel

from holon_common import HolonError, Principal

from ... import ontology
from ... import core
from ...ontology_http import ontology_http_error
from ._auth import (
    _authorize_ontology_governance,
)

router = APIRouter()
logger = logging.getLogger("knowledge.ontology_admin")


class ObjectTypeGroupRequest(BaseModel):
    name: str
    description: str = ""
    object_types: list[str] = []


@router.post("/object-type-groups", status_code=201)
async def create_object_type_group(
    request: ObjectTypeGroupRequest, principal: Principal = Depends(core.current_principal), workspace_id: str = Depends(core.current_workspace)
) -> dict:
    """A purely navigational registry — same governance tier as
    Interfaces/Markings/Value Types, not its own permission concept.
    """
    await _authorize_ontology_governance(principal, workspace_id)
    try:
        return await ontology.create_object_type_group(
            core.pool,
            tenant_id=principal.tenant_id,
            workspace_id=workspace_id,
            name=request.name,
            description=request.description,
            object_types=request.object_types,
        )
    except ValueError as exc:
        raise ontology_http_error(exc, 'ObjectTypeValidationFailed') from exc


@router.get("/object-type-groups")
async def list_object_type_groups(principal: Principal = Depends(core.current_principal)) -> list[dict]:
    return await ontology.list_object_type_groups(core.pool, principal.tenant_id)


@router.put("/object-type-groups/{name}")
async def update_object_type_group(
    name: str,
    request: ObjectTypeGroupRequest,
    principal: Principal = Depends(core.current_principal),
    workspace_id: str = Depends(core.current_workspace),
) -> dict:
    await _authorize_ontology_governance(principal, workspace_id)
    try:
        return await ontology.update_object_type_group(
            core.pool,
            tenant_id=principal.tenant_id,
            workspace_id=workspace_id,
            name=name,
            description=request.description,
            object_types=request.object_types,
        )
    except ValueError as exc:
        raise ontology_http_error(exc, "ObjectTypeGroupValidationFailed") from exc


@router.delete("/object-type-groups/{name}", status_code=204)
async def delete_object_type_group(
    name: str,
    principal: Principal = Depends(core.current_principal),
    workspace_id: str = Depends(core.current_workspace),
) -> Response:
    await _authorize_ontology_governance(principal, workspace_id)
    try:
        await ontology.delete_object_type_group(core.pool, principal.tenant_id, name)
    except ValueError as exc:
        raise HolonError.not_found("ObjectTypeGroupNotFound", str(exc)) from exc
    return Response(status_code=204)


class ObjectSetRequest(BaseModel):
    name: str
    object_type: str
    definition: dict
    display_name: str = ""
    description: str = ""
    lifecycle_status: str = "experimental"
    visibility: str = "normal"


class UpdateObjectSetRequest(BaseModel):
    definition: Optional[dict] = None
    display_name: Optional[str] = None
    description: Optional[str] = None
    lifecycle_status: Optional[str] = None
    visibility: Optional[str] = None


async def _governs(principal: Principal, workspace_id: str) -> bool:
    try:
        await _authorize_ontology_governance(principal, workspace_id)
    except HolonError:
        return False
    return True


async def _visible_object_set(principal: Principal, obj_set: Optional[dict]) -> bool:
    """A hidden set exists only for its workspace's governors."""
    if obj_set is None:
        return False
    return obj_set.get("visibility") != "hidden" or await _governs(principal, obj_set["workspace_id"])


@router.get("/object-sets")
async def list_object_sets(principal: Principal = Depends(core.current_principal)) -> list[dict]:
    governs: dict[str, bool] = {}
    visible = []
    for obj_set in await ontology.list_object_sets(core.pool, principal.tenant_id):
        if obj_set.get("visibility") == "hidden":
            workspace = obj_set["workspace_id"]
            if workspace not in governs:
                governs[workspace] = await _governs(principal, workspace)
            if not governs[workspace]:
                continue
        visible.append(obj_set)
    return visible


@router.post("/object-sets", status_code=201)
async def create_object_set(request: ObjectSetRequest, principal: Principal = Depends(core.current_principal), workspace_id: str = Depends(core.current_workspace)) -> dict:
    await _authorize_ontology_governance(principal, workspace_id)
    try:
        return await ontology.create_object_set(
            core.pool,
            tenant_id=principal.tenant_id,
            workspace_id=workspace_id,
            name=request.name,
            object_type=request.object_type,
            definition=request.definition,
            display_name=request.display_name,
            description=request.description,
            lifecycle_status=request.lifecycle_status,
            visibility=request.visibility,
        )
    except ValueError as exc:
        raise ontology_http_error(exc, 'ObjectSetValidationFailed') from exc


@router.get("/object-sets/{name}")
async def get_object_set(name: str, principal: Principal = Depends(core.current_principal), workspace_id: str = Depends(core.current_workspace)) -> dict:
    row = await ontology.get_object_set_by_name(core.pool, principal.tenant_id, name)
    if not await _visible_object_set(principal, row):
        raise HolonError.not_found('ObjectSetNotFound', f"unknown object set: {name}")
    return row


@router.put("/object-sets/{name}")
async def update_object_set(
    name: str, request: UpdateObjectSetRequest, principal: Principal = Depends(core.current_principal), workspace_id: str = Depends(core.current_workspace)
) -> dict:
    current = await ontology.get_object_set_by_name(core.pool, principal.tenant_id, name)
    if current is None:
        raise HolonError.not_found('ObjectSetNotFound', f"unknown object set: {name}")
    await _authorize_ontology_governance(principal, current["workspace_id"])
    try:
        return await ontology.update_object_set(
            core.pool,
            tenant_id=principal.tenant_id,
            workspace_id=workspace_id,
            name=name,
            definition=request.definition,
            display_name=request.display_name,
            description=request.description,
            lifecycle_status=request.lifecycle_status,
            visibility=request.visibility,
        )
    except ValueError as exc:
        raise ontology_http_error(exc, "ObjectSetValidationFailed") from exc


@router.get("/object-sets/{name}/objects")
async def evaluate_object_set(name: str, principal: Principal = Depends(core.current_principal), workspace_id: str = Depends(core.current_workspace)) -> dict:
    """Evaluate the set filter against live instances — PDP-gated via `_resolve_many`."""
    obj_set = await ontology.get_object_set_by_name(core.pool, principal.tenant_id, name)
    if obj_set is None:
        raise HolonError.not_found('ObjectSetNotFound', f"unknown object set: {name}")
    if obj_set.get("visibility") == "hidden":
        try:
            await _authorize_ontology_governance(principal, obj_set["workspace_id"])
        except HolonError:
            # A hidden set stays absent. The governance denial must not remain
            # the cause, or a log of this 404 shows that the set exists.
            raise HolonError.not_found('ObjectSetNotFound', f"unknown object set: {name}") from None

    object_type = obj_set["object_type_urn"].rsplit(":", 1)[-1]
    handle = await core._type_handle(object_type, principal.tenant_id)
    if handle is None:
        raise HolonError.not_found('ObjectTypeNotFound', f"backing ObjectType {object_type!r} missing")
    await core._authorize_object_type(principal, handle["urn"], "read")
    ot = await ontology.get_object_type(core.pool, obj_set["object_type_urn"])
    rows = await core._resolve_many(
        object_type, principal.tenant_id, handle["fetch_fn"], principal=principal,
    )
    mapping = (ot or {}).get("property_mapping") or {}
    matched = [r for r in rows if ontology.matches_predicates(r, obj_set["definition"], mapping)]
    for row in matched:
        row["title"] = ontology.title_of(row, ot)
    return {"object_set": name, "object_type": object_type, "count": len(matched), "data": matched}
