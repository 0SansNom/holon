"""ObjectType definition list/get plus ontology health-check."""

from __future__ import annotations

import logging

from typing import Optional

from fastapi import APIRouter, Depends

from holon_common import HolonError, Principal

from ... import catalog, ontology, ontology_health
from ... import core
from ._auth import _authorize_ontology_governance, _link_object_type_to_project, _link_relation_type_to_project
from ...ontology_http import ontology_http_error

router = APIRouter()
logger = logging.getLogger("knowledge.ontology_admin")


@router.get("/ontology")
async def list_ontology_definitions(principal: Principal = Depends(core.current_principal)) -> list[dict]:
    """A real, previously-missing gap: every other governed resource type
    (`RelationType`, `Action`) already had a list endpoint; `ObjectType`
    never did — every existing caller already knew the six hardcoded
    names. Same auth-only convention as `/relation-types`/`/actions`.
    """
    return await ontology.list_object_types(core.pool, principal.tenant_id)


@router.get("/ontology-versions")
async def list_ontology_versions(
    limit: int = 100, before: Optional[int] = None, principal: Principal = Depends(core.current_principal)
) -> list[dict]:
    """The tenant's whole-ontology history, newest first, with what changed.
    Page with `before` = the oldest version already shown."""
    return await ontology.list_ontology_versions(
        core.pool, principal.tenant_id, limit=max(1, min(limit, 500)), before=before
    )


def _home_workspaces(plan: dict) -> set[str]:
    """Workspaces owning an ObjectType or RelationType the restore touches."""
    homes: set[str] = set()
    for key in ("object_types", "relation_types"):
        delta = plan["changes"].get(key) or {}
        names = set(delta.get("added", [])) | set(delta.get("removed", [])) | set(delta.get("changed", {}))
        for name in names:
            body = plan["_target"][key].get(name) or plan["_live"][key].get(name)
            homes.add(ontology.workspace_of(body["urn"]))
    return homes


async def _restore_plan(principal: Principal, version: int, workspace_id: str) -> dict:
    try:
        plan = await ontology.plan_restore(core.pool, principal.tenant_id, version)
    except ontology.OntologyVersionNotFound as exc:
        raise HolonError.not_found('OntologyVersionNotFound', str(exc)) from exc
    for home in sorted(_home_workspaces(plan) | {workspace_id}):
        await _authorize_ontology_governance(principal, home)
    return plan


@router.get("/ontology-versions/{version}/restore-plan")
async def get_restore_plan(
    version: int, principal: Principal = Depends(core.current_principal), workspace_id: str = Depends(core.current_workspace)
) -> dict:
    """What restoring `version` would change, and what blocks it."""
    plan = await _restore_plan(principal, version, workspace_id)
    return {k: v for k, v in plan.items() if not k.startswith("_")}


@router.post("/ontology-versions/{version}/restore")
async def restore_ontology_version(
    version: int, principal: Principal = Depends(core.current_principal), workspace_id: str = Depends(core.current_workspace)
) -> dict:
    """Makes the live ontology equal to `version` in one transaction and
    records it as a new version. Approval is required on every workspace
    owning an ObjectType or RelationType it changes."""
    await _restore_plan(principal, version, workspace_id)

    async def authorize(plan: dict) -> None:
        for home in sorted(_home_workspaces(plan) | {workspace_id}):
            await _authorize_ontology_governance(principal, home)

    async def link_parents(db, result: dict) -> None:
        await ontology.ensure_authz_seeded_all(core.authz, db, principal.tenant_id, workspace_id)
        for restored in result["object_types"]:
            definition = await ontology.get_object_type(db, restored["urn"])
            await _link_object_type_to_project(restored["urn"], (definition or {}).get("project_urn"))
        for relation in result["relation_types"]:
            current = await ontology.get_relation_type(db, relation["urn"])
            if current is not None:
                await _link_relation_type_to_project(current["urn"], current.get("project_urn"))

    try:
        result = await ontology.restore_ontology_version(
            core.pool, principal.tenant_id, version, authorize=authorize, before_commit=link_parents,
        )
    except ontology.OntologyVersionNotFound as exc:
        raise HolonError.not_found('OntologyVersionNotFound', str(exc)) from exc
    except ValueError as exc:
        raise ontology_http_error(exc, "OntologyRestoreBlocked") from exc
    for relation in result["relation_types"]:
        current = await ontology.get_relation_type(core.pool, relation["urn"])
        if current is not None:
            await catalog.sync_join_links_after_relation_change(core.pool, current, core.ICEBERG_CONFIG)
    return result


@router.get("/ontology-versions/{version}")
async def get_ontology_version(version: int, principal: Principal = Depends(core.current_principal)) -> dict:
    found = await ontology.get_ontology_version(core.pool, principal.tenant_id, version)
    if found is None:
        raise HolonError.not_found('OntologyVersionNotFound', f"unknown ontology version: {version}")
    return found


@router.get("/ontology-versions/{from_version}/diff/{to_version}")
async def diff_ontology_versions(
    from_version: int, to_version: int, principal: Principal = Depends(core.current_principal)
) -> dict:
    try:
        return await ontology.diff_ontology_versions(core.pool, principal.tenant_id, from_version, to_version)
    except ontology.OntologyVersionNotFound as exc:
        raise HolonError.not_found('OntologyVersionNotFound', str(exc)) from exc


@router.get("/ontology/health-check")
async def get_ontology_health_check(principal: Principal = Depends(core.current_principal)) -> list[dict]:
    """Structural anti-pattern detection (`ontology_health.py`) — registered
    *before* `/ontology/{name}` below, or that path-param route would
    swallow the literal `health-check` segment as an ObjectType name (the
    same route-ordering discipline `routers/objects/object_reads.py`'s module
    docstring already documents for its own literal-vs-templated routes).
    Same auth-only tier as `/ontology` — aggregated metadata and null-rate
    percentages only, never raw instance values.
    """
    return await ontology_health.run_health_check(principal)


@router.get("/ontology/{name}")
async def get_ontology_definition(name: str, principal: Principal = Depends(core.current_principal), workspace_id: str = Depends(core.current_workspace)) -> dict:
    """Inspects an ObjectType *definition* — property mapping, computed
    classification — as opposed to `/objects/{name}` which resolves its
    *instances*. Metadata, not data: gated by authentication only, like
    `/catalog/datasets`, not by the PDP (row/column security has
    nothing to enforce on a definition with no rows).
    """
    object_type = await ontology.get_object_type_by_name(core.pool, principal.tenant_id, name)
    if object_type is None:
        raise HolonError.not_found('ObjectTypeNotFound', f"unknown ObjectType: {name}")
    return object_type
