"""Branching and review — governance workflow for ontology changes."""

from __future__ import annotations

from typing import Optional

import asyncpg

from .errors import AlreadyExists, InvalidDefinition, StateConflict, UnknownReference
from .governance import governed
from .publishing import (
    precheck_project_scope,
    propose_object_type_version,
    publish_checked_version,
    rebase_object_type_version,
)



async def get_branch(pool: asyncpg.Pool, object_type_urn: str, branch_name: str) -> Optional[dict]:
    row = await pool.fetchrow(
        "SELECT * FROM ontology_branch WHERE object_type_urn = $1 AND branch_name = $2", object_type_urn, branch_name
    )
    return dict(row) if row else None


async def list_branches(pool: asyncpg.Pool, object_type_urn: str) -> list[dict]:
    rows = await pool.fetch(
        "SELECT * FROM ontology_branch WHERE object_type_urn = $1 ORDER BY created_at DESC", object_type_urn
    )
    return [dict(row) for row in rows]


@governed
async def create_branch(
    pool: asyncpg.Pool,
    *,
    object_type_urn: str,
    branch_name: str,
    created_by_urn: str,
    property_mapping: Optional[dict] = None,
    description: Optional[str] = None,
    implements: Optional[list[str]] = None,
    derived_properties: Optional[dict[str, str]] = None,
    project_urn: Optional[str] = None,
    markings: Optional[list[str]] = None,
    property_formats: Optional[dict[str, dict]] = None,
    conditional_formats: Optional[dict[str, list]] = None,
    property_types: Optional[dict[str, dict]] = None,
) -> dict:
    """Wraps `propose_object_type_version` with a human-readable name and
    an owner. The review gate below relies on role separation (branch
    creation only needs workspace `write`/editor; review needs `approve`
    /admin — enforced by `routers/ontology_admin`'s two different
    authorize calls, not a same-URN check here) — the exact same shape
    Actions already use for `action_approval`, just applied to ontology
    changes.
    """
    if await get_branch(pool, object_type_urn, branch_name) is not None:
        raise AlreadyExists(f"branch already exists: {branch_name!r}")
    draft = await propose_object_type_version(
        pool,
        object_type_urn=object_type_urn,
        property_mapping=property_mapping,
        description=description,
        implements=implements,
        derived_properties=derived_properties,
        project_urn=project_urn,
        markings=markings,
        property_formats=property_formats,
        conditional_formats=conditional_formats,
        property_types=property_types,
    )
    await pool.execute(
        """
        INSERT INTO ontology_branch (object_type_urn, tenant_id, branch_name, version, created_by_urn, status)
        VALUES ($1, $2, $3, $4, $5, 'open')
        """,
        object_type_urn, draft["tenant_id"], branch_name, draft["version"], created_by_urn,
    )
    return await get_branch(pool, object_type_urn, branch_name)


@governed
async def update_branch_draft(
    pool: asyncpg.Pool,
    *,
    object_type_urn: str,
    branch_name: str,
    property_mapping: Optional[dict] = None,
    description: Optional[str] = None,
    implements: Optional[list[str]] = None,
    derived_properties: Optional[dict[str, str]] = None,
    project_urn: Optional[str] = None,
    markings: Optional[list[str]] = None,
    property_formats: Optional[dict[str, dict]] = None,
    conditional_formats: Optional[dict[str, list]] = None,
    property_types: Optional[dict[str, dict]] = None,
) -> dict:
    """After a review requests changes, the branch gets a *new* draft
    version and its pointer moves forward — the same "append-only
    history, live pointer moves" shape `publish_object_type_version`
    already uses for `object_type` itself, one level up.
    """
    branch = await get_branch(pool, object_type_urn, branch_name)
    if branch is None:
        raise UnknownReference(f"unknown branch: {branch_name!r}")
    if branch["status"] != "open":
        raise StateConflict(f"branch {branch_name!r} is {branch['status']}, not open")
    draft = await propose_object_type_version(
        pool,
        object_type_urn=object_type_urn,
        property_mapping=property_mapping,
        description=description,
        implements=implements,
        derived_properties=derived_properties,
        project_urn=project_urn,
        markings=markings,
        property_formats=property_formats,
        conditional_formats=conditional_formats,
        property_types=property_types,
        # Revise the branch's own draft — starting again from live would
        # drop every change the branch made that this call doesn't repeat.
        carry_from_version=branch["version"],
    )
    await pool.execute(
        "UPDATE ontology_branch SET version = $1 WHERE id = $2", draft["version"], branch["id"],
    )
    return await get_branch(pool, object_type_urn, branch_name)


@governed
async def rebase_branch(pool: asyncpg.Pool, *, object_type_urn: str, branch_name: str) -> dict:
    """Move an open branch's draft onto the current live version."""
    branch = await get_branch(pool, object_type_urn, branch_name)
    if branch is None:
        raise UnknownReference(f"unknown branch: {branch_name!r}")
    if branch["status"] != "open":
        raise StateConflict(f"branch {branch_name!r} is {branch['status']}, not open")
    draft = await rebase_object_type_version(pool, object_type_urn=object_type_urn, version=branch["version"])
    if draft["version"] != branch["version"]:
        await pool.execute(
            "UPDATE ontology_branch SET version = $1 WHERE id = $2", draft["version"], branch["id"],
        )
    return await get_branch(pool, object_type_urn, branch_name)


async def list_branch_reviews(pool: asyncpg.Pool, branch_id: int) -> list[dict]:
    rows = await pool.fetch("SELECT * FROM ontology_review WHERE branch_id = $1 ORDER BY decided_at", branch_id)
    return [dict(row) for row in rows]


async def review_branch(
    pool: asyncpg.Pool,
    *,
    object_type_urn: str,
    branch_name: str,
    reviewer_urn: str,
    decision: str,
    note: Optional[str] = None,
    identity_url: Optional[str] = None,
    identity_token: Optional[str] = None,
) -> dict:
    """The merge gate. `decision == "approved"` publishes the branch's
    current draft version and marks the branch `merged` **in the same
    transaction** — eliminating the previous split where a crash between
    `publish_object_type_version` and `UPDATE status = 'merged'` would
    leave the branch `open` despite the publish having already succeeded.
    Validations still run outside the transaction (some make HTTP calls).
    `"changes_requested"` just records the review and leaves the branch
    `open` for a follow-up `update_branch_draft`.
    """
    if decision not in ("approved", "changes_requested"):
        raise InvalidDefinition(f"invalid decision: {decision!r} (must be 'approved' or 'changes_requested')")
    branch = await get_branch(pool, object_type_urn, branch_name)
    if branch is None:
        raise UnknownReference(f"unknown branch: {branch_name!r}")
    if branch["status"] != "open":
        raise StateConflict(f"branch {branch_name!r} is {branch['status']}, not open")

    if decision == "approved":
        checked = await precheck_project_scope(
            pool, object_type_urn=object_type_urn, version=branch["version"],
            identity_url=identity_url, identity_token=identity_token,
        )
        await _merge_branch(
            pool, branch_name=branch_name, object_type_urn=object_type_urn, reviewer_urn=reviewer_urn,
            note=note, identity_url=identity_url, identity_token=identity_token,
            checked_project_urn=checked,
        )
    else:
        await pool.execute(
            "INSERT INTO ontology_review (branch_id, tenant_id, reviewer_urn, decision, note) VALUES ($1, $2, $3, $4, $5)",
            branch["id"], branch["tenant_id"], reviewer_urn, decision, note,
        )

    return await get_branch(pool, object_type_urn, branch_name)


@governed
async def _merge_branch(
    pool: asyncpg.Pool,
    *,
    branch_name: str,
    object_type_urn: str,
    reviewer_urn: str,
    note: Optional[str],
    identity_url: Optional[str],
    identity_token: Optional[str],
    checked_project_urn: Optional[str] = None,
) -> None:
    """A merge is a publication of the branch's draft plus the review record
    and the branch status, in one transaction."""
    branch = await get_branch(pool, object_type_urn, branch_name)
    if branch is None:
        raise UnknownReference(f"unknown branch: {branch_name!r}")
    if branch["status"] != "open":
        raise StateConflict(f"branch {branch_name!r} is {branch['status']}, not open")
    await publish_checked_version(
        pool,
        object_type_urn=object_type_urn,
        version=branch["version"],
        identity_url=identity_url,
        identity_token=identity_token,
        checked_project_urn=checked_project_urn,
    )
    await pool.execute(
        "INSERT INTO ontology_review (branch_id, tenant_id, reviewer_urn, decision, note) VALUES ($1, $2, $3, $4, $5)",
        branch["id"], branch["tenant_id"], reviewer_urn, "approved", note,
    )
    await pool.execute("UPDATE ontology_branch SET status = 'merged' WHERE id = $1", branch["id"])
