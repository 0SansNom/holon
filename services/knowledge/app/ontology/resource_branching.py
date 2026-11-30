"""Branch and review for every registry the registry table marks as
branchable (`registry.BY_RESOURCE_TYPE`) — every one except ObjectType,
whose drafts have their own versioned workflow (`branching.py`).

A branch holds a `proposed_definition`. When proposed, it is checked
against the registry's definition document: the writer's own parameters,
so unknown keys are refused and the keys a creation needs are required.
Checks that depend on the rest of the ontology run at merge, by writing the
definition through the registry's own writer — the ontology may have
changed since the proposal. A merge writes the definition, the review and
the branch status in one governed transaction.
"""

from __future__ import annotations

import json
from typing import Optional

import asyncpg

from .errors import AlreadyExists, InvalidDefinition, StateConflict, UnknownReference
from .governance import governed
from .registry import BY_RESOURCE_TYPE, by_resource_type
from .urns import validate_definition_name

ALLOWED_RESOURCE_TYPES = set(BY_RESOURCE_TYPE)


async def validate_proposal(
    pool: asyncpg.Pool, *, resource_type: str, resource_name: str, tenant_id: str, definition: dict
) -> None:
    """The proposal against the registry's document: the update document
    when the resource exists, the creation document when it does not."""
    registry = by_resource_type(resource_type)
    validate_definition_name(resource_name, kind=resource_type)
    if not isinstance(definition, dict):
        raise InvalidDefinition("proposed_definition must be an object")
    if await registry.exists(pool, tenant_id, resource_name) and registry.update is not None:
        registry.checked_update(definition)
    else:
        registry.checked_create(definition)


async def get_resource_branch(
    pool: asyncpg.Pool, *, resource_type: str, resource_name: str, branch_name: str, tenant_id: str
) -> Optional[dict]:
    row = await pool.fetchrow(
        """
        SELECT * FROM ontology_branch
        WHERE tenant_id = $1 AND resource_type = $2 AND resource_name = $3 AND branch_name = $4
        """,
        tenant_id, resource_type, resource_name, branch_name,
    )
    return dict(row) if row else None


async def list_resource_branches(pool: asyncpg.Pool, *, resource_type: str, resource_name: str, tenant_id: str) -> list[dict]:
    rows = await pool.fetch(
        """
        SELECT * FROM ontology_branch
        WHERE tenant_id = $1 AND resource_type = $2 AND resource_name = $3
        ORDER BY created_at DESC
        """,
        tenant_id, resource_type, resource_name,
    )
    return [dict(row) for row in rows]


async def create_resource_branch(
    pool: asyncpg.Pool,
    *,
    resource_type: str,
    resource_name: str,
    branch_name: str,
    created_by_urn: str,
    tenant_id: str,
    proposed_definition: dict,
) -> dict:
    await validate_proposal(
        pool, resource_type=resource_type, resource_name=resource_name, tenant_id=tenant_id,
        definition=proposed_definition,
    )
    if await get_resource_branch(pool, resource_type=resource_type, resource_name=resource_name, branch_name=branch_name, tenant_id=tenant_id) is not None:
        raise AlreadyExists(f"branch already exists: {branch_name!r}")
    await pool.execute(
        """
        INSERT INTO ontology_branch
            (resource_type, resource_name, tenant_id, branch_name, created_by_urn, status, proposed_definition)
        VALUES ($1, $2, $3, $4, $5, 'open', $6::jsonb)
        """,
        resource_type, resource_name, tenant_id, branch_name, created_by_urn, json.dumps(proposed_definition),
    )
    return await get_resource_branch(pool, resource_type=resource_type, resource_name=resource_name, branch_name=branch_name, tenant_id=tenant_id)


async def update_resource_branch_draft(
    pool: asyncpg.Pool,
    *,
    resource_type: str,
    resource_name: str,
    branch_name: str,
    tenant_id: str,
    proposed_definition: dict,
) -> dict:
    branch = await get_resource_branch(pool, resource_type=resource_type, resource_name=resource_name, branch_name=branch_name, tenant_id=tenant_id)
    if branch is None:
        raise UnknownReference(f"unknown branch: {branch_name!r}")
    if branch["status"] != "open":
        raise StateConflict(f"branch {branch_name!r} is {branch['status']}, not open")
    await validate_proposal(
        pool, resource_type=resource_type, resource_name=resource_name, tenant_id=tenant_id,
        definition=proposed_definition,
    )

    await pool.execute(
        "UPDATE ontology_branch SET proposed_definition = $1::jsonb WHERE id = $2",
        json.dumps(proposed_definition), branch["id"],
    )
    return await get_resource_branch(pool, resource_type=resource_type, resource_name=resource_name, branch_name=branch_name, tenant_id=tenant_id)


async def list_resource_branch_reviews(pool: asyncpg.Pool, branch_id: int) -> list[dict]:
    rows = await pool.fetch("SELECT * FROM ontology_review WHERE branch_id = $1 ORDER BY decided_at", branch_id)
    return [dict(row) for row in rows]


@governed
async def review_resource_branch(
    pool: asyncpg.Pool,
    *,
    resource_type: str,
    resource_name: str,
    branch_name: str,
    reviewer_urn: str,
    decision: str,
    note: Optional[str] = None,
    tenant_id: str,
    workspace_id: str,
) -> dict:
    """The merge gate. An approval writes the definition through its
    registry, records the review and marks the branch merged, in one
    transaction: a merge the registry refuses leaves the branch open with
    no review recorded. `"changes_requested"` records the review only."""
    if decision not in ("approved", "changes_requested"):
        raise InvalidDefinition(f"invalid decision: {decision!r} (must be 'approved' or 'changes_requested')")
    registry = by_resource_type(resource_type)
    branch = await get_resource_branch(pool, resource_type=resource_type, resource_name=resource_name, branch_name=branch_name, tenant_id=tenant_id)
    if branch is None:
        raise UnknownReference(f"unknown branch: {branch_name!r}")
    if branch["status"] != "open":
        raise StateConflict(f"branch {branch_name!r} is {branch['status']}, not open")

    if decision == "approved":
        definition = branch["proposed_definition"]
        if isinstance(definition, str):
            definition = json.loads(definition)
        await registry.write(
            pool, tenant_id=tenant_id, workspace_id=workspace_id, name=resource_name, definition=definition,
        )
    await pool.execute(
        "INSERT INTO ontology_review (branch_id, tenant_id, reviewer_urn, decision, note) VALUES ($1, $2, $3, $4, $5)",
        branch["id"], tenant_id, reviewer_urn, decision, note,
    )
    if decision == "approved":
        await pool.execute("UPDATE ontology_branch SET status = 'merged' WHERE id = $1", branch["id"])
    return await get_resource_branch(pool, resource_type=resource_type, resource_name=resource_name, branch_name=branch_name, tenant_id=tenant_id)
