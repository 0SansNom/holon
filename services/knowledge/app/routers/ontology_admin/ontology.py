"""ObjectType definition list/get plus ontology health-check."""

from __future__ import annotations

import logging

from fastapi import APIRouter, Depends

from holon_common import HolonError, Principal

from ... import ontology, ontology_health
from ... import core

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
    limit: int = 100, principal: Principal = Depends(core.current_principal)
) -> list[dict]:
    """The tenant's whole-ontology history, newest first, with what changed."""
    return await ontology.list_ontology_versions(core.pool, principal.tenant_id, limit=max(1, min(limit, 500)))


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
    except LookupError as exc:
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
