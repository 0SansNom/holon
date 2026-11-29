"""Generic branch/review for the 4 governed registries that aren't
ObjectType (RelationType, ValueType, SharedPropertyType, ActionType —
matching branching scope minus Type groups/Rule sets).

Deliberately kept separate from `branching.py`, whose functions are
tightly coupled to `propose_object_type_version`/`publish_object_type_version`
and stay untouched. A branch holds a `proposed_definition`, checked
for shape when proposed (known keys only, the keys creation needs, a valid
name) so a reviewer never approves something that cannot apply. Checks
that depend on the rest of the ontology run at merge, by calling straight
through to the real registry's `create_*` (if the resource doesn't exist
yet) or `update_*` (if it does) — the ontology may have changed since the
proposal.
"""

from __future__ import annotations

import json
from typing import Optional

import asyncpg

from . import interfaces as interfaces_module
from . import relation_types as relation_types_module
from . import shared_property_types as shared_property_types_module
from . import action_types as action_types_module
from . import value_types as value_types_module
from .urns import local_name

ALLOWED_RESOURCE_TYPES = {"interface_type", "relation_type", "value_type", "shared_property_type", "action_type"}

_KNOWN_KEYS = {
    "interface_type": {
        "deprecation_deadline", "deprecation_reason", "description", "lifecycle_status", "link_constraints",
        "parent_interfaces", "property_types", "replacement_urn", "required_actions", "required_properties",
    },
    "relation_type": {
        "cardinality", "clear_project_urn", "join_dataset_urn", "join_source_column", "join_target_column",
        "lifecycle_status", "mid_object_type", "mid_object_type_urn", "mid_source_property", "mid_target_property",
        "project_urn", "source_api_name", "source_display_name", "source_object_type", "source_object_type_urn",
        "source_plural_display_name", "source_property", "source_visibility", "storage_kind", "target_api_name",
        "target_display_name", "target_object_type", "target_object_type_urn", "target_plural_display_name",
        "target_property", "target_visibility", "type_classes",
    },
    "value_type": {
        "api_name", "base_type", "clear_example_value", "clear_project_urn", "constraints", "description",
        "display_name", "example_value", "format_regex", "format_regex_match", "lifecycle_status", "project_urn",
    },
    "shared_property_type": {"description", "display_name", "struct_properties", "value_type"},
    "action_type": {
        "deprecation_deadline", "deprecation_reason", "description", "edit_function", "edits",
        "function_side_effect", "lifecycle_status", "notify_webhook", "parameters", "replacement_urn",
        "required_permission", "risk_level", "sections", "submission_criteria", "target_interface",
        "target_object_type", "type_classes", "writeback_dataset",
    },
}
_REQUIRED_TO_CREATE = {
    "interface_type": set(),
    "relation_type": {"target_property", "cardinality"},
    "value_type": {"base_type"},
    "shared_property_type": {"display_name"},
    "action_type": {"required_permission", "risk_level"},
}


async def validate_proposal(
    pool: asyncpg.Pool, *, resource_type: str, resource_name: str, tenant_id: str, definition: dict
) -> None:
    """The proposal's shape: known keys only, and the keys creating the
    resource needs when it does not exist yet."""
    from .urns import validate_definition_name

    if resource_type not in ALLOWED_RESOURCE_TYPES:
        raise ValueError(f"unknown resource_type: {resource_type!r} (expected one of {sorted(ALLOWED_RESOURCE_TYPES)})")
    validate_definition_name(resource_name, kind=resource_type)
    if not isinstance(definition, dict):
        raise ValueError("proposed_definition must be an object")
    unknown = sorted(set(definition) - _KNOWN_KEYS[resource_type])
    if unknown:
        raise ValueError(f"proposed_definition has unknown key(s) for a {resource_type}: {unknown}")
    existing = await _get_resource(
        pool, resource_type=resource_type, resource_name=resource_name, tenant_id=tenant_id, workspace_id=""
    )
    if existing is None:
        missing = sorted(_REQUIRED_TO_CREATE[resource_type] - set(definition))
        if missing:
            raise ValueError(f"creating {resource_type} {resource_name!r} needs {missing}")


async def _get_resource(
    pool: asyncpg.Pool, *, resource_type: str, resource_name: str, tenant_id: str, workspace_id: str
) -> Optional[dict]:
    if resource_type == "interface_type":
        return await interfaces_module.get_interface_type(pool, tenant_id, resource_name)
    if resource_type == "relation_type":
        return await relation_types_module.get_relation_type_by_name(pool, tenant_id, resource_name)
    if resource_type == "value_type":
        return await value_types_module.get_value_type(pool, tenant_id, resource_name)
    if resource_type == "shared_property_type":
        return await shared_property_types_module.get_shared_property_type(pool, tenant_id, resource_name)
    if resource_type == "action_type":
        return await action_types_module.get_action_type(pool, tenant_id, resource_name)
    raise ValueError(f"unknown resource_type: {resource_type!r} (expected one of {sorted(ALLOWED_RESOURCE_TYPES)})")


async def _create_resource(
    pool: asyncpg.Pool, *, resource_type: str, resource_name: str, tenant_id: str, workspace_id: str, definition: dict
) -> dict:
    if resource_type == "interface_type":
        return await interfaces_module.create_interface_type(
            pool,
            tenant_id=tenant_id,
            name=resource_name,
            required_properties=definition.get("required_properties", []),
            required_actions=definition.get("required_actions", []),
            description=definition.get("description", ""),
            lifecycle_status=definition.get("lifecycle_status", "experimental"),
            deprecation_reason=definition.get("deprecation_reason"),
            deprecation_deadline=definition.get("deprecation_deadline"),
            replacement_urn=definition.get("replacement_urn"),
            property_types=definition.get("property_types"),
            link_constraints=definition.get("link_constraints"),
            parent_interfaces=definition.get("parent_interfaces"),
        )
    if resource_type == "relation_type":
        mid_ot = definition.get("mid_object_type")
        if mid_ot is None and definition.get("mid_object_type_urn"):
            mid_ot = local_name(str(definition["mid_object_type_urn"]))
        source_ot = definition.get("source_object_type")
        if source_ot is None and definition.get("source_object_type_urn"):
            source_ot = str(definition["source_object_type_urn"]).rsplit(":", 1)[-1]
        target_ot = definition.get("target_object_type")
        if target_ot is None and definition.get("target_object_type_urn"):
            target_ot = str(definition["target_object_type_urn"]).rsplit(":", 1)[-1]
        created = await relation_types_module.create_relation_type(
            pool,
            tenant_id=tenant_id,
            workspace_id=workspace_id,
            name=resource_name,
            source_object_type=source_ot,
            target_object_type=target_ot,
            source_property=definition.get("source_property", ""),
            target_property=definition["target_property"],
            cardinality=definition["cardinality"],
            storage_kind=definition.get("storage_kind", "foreign_key"),
            join_dataset_urn=definition.get("join_dataset_urn"),
            join_source_column=definition.get("join_source_column"),
            join_target_column=definition.get("join_target_column"),
            mid_object_type=mid_ot,
            mid_source_property=definition.get("mid_source_property"),
            mid_target_property=definition.get("mid_target_property"),
            source_display_name=definition.get("source_display_name", ""),
            source_plural_display_name=definition.get("source_plural_display_name", ""),
            source_api_name=definition.get("source_api_name"),
            source_visibility=definition.get("source_visibility", "normal"),
            target_display_name=definition.get("target_display_name", ""),
            target_plural_display_name=definition.get("target_plural_display_name", ""),
            target_api_name=definition.get("target_api_name"),
            target_visibility=definition.get("target_visibility", "normal"),
            lifecycle_status=definition.get("lifecycle_status", "experimental"),
            type_classes=definition.get("type_classes"),
            project_urn=definition.get("project_urn"),
        )
        from .. import catalog, core

        await catalog.sync_join_links_after_relation_change(
            pool, created, core.ICEBERG_CONFIG
        )
        return created
    if resource_type == "value_type":
        return await value_types_module.create_value_type(
            pool,
            tenant_id=tenant_id,
            name=resource_name,
            base_type=definition["base_type"],
            format_regex=definition.get("format_regex"),
            constraints=definition.get("constraints"),
            description=definition.get("description", ""),
            api_name=definition.get("api_name"),
            display_name=definition.get("display_name", ""),
            example_value=definition.get("example_value"),
            lifecycle_status=definition.get("lifecycle_status", "experimental"),
            format_regex_match=definition.get("format_regex_match", "full"),
            project_urn=definition.get("project_urn"),
        )
    if resource_type == "shared_property_type":
        return await shared_property_types_module.create_shared_property_type(
            pool,
            tenant_id=tenant_id,
            api_name=resource_name,
            display_name=definition["display_name"],
            value_type=definition.get("value_type"),
            struct_properties=definition.get("struct_properties"),
            description=definition.get("description", ""),
        )
    if resource_type == "action_type":
        return await action_types_module.create_action_type(
            pool,
            tenant_id=tenant_id,
            name=resource_name,
            target_object_type=definition.get("target_object_type"),
            target_interface=definition.get("target_interface"),
            required_permission=definition["required_permission"],
            risk_level=definition["risk_level"],
            description=definition.get("description", ""),
            parameters=definition.get("parameters", []),
            edits=definition.get("edits", []),
            submission_criteria=definition.get("submission_criteria"),
            function_side_effect=definition.get("function_side_effect"),
            writeback_dataset=definition.get("writeback_dataset"),
            edit_function=definition.get("edit_function"),
            sections=definition.get("sections"),
            type_classes=definition.get("type_classes"),
            lifecycle_status=definition.get("lifecycle_status", "experimental"),
            deprecation_reason=definition.get("deprecation_reason"),
            deprecation_deadline=definition.get("deprecation_deadline"),
            replacement_urn=definition.get("replacement_urn"),
            notify_webhook=definition.get("notify_webhook"),
        )
    raise ValueError(f"unknown resource_type: {resource_type!r} (expected one of {sorted(ALLOWED_RESOURCE_TYPES)})")


async def _update_resource(
    pool: asyncpg.Pool, *, resource_type: str, resource_name: str, tenant_id: str, workspace_id: str, definition: dict
) -> dict:
    if resource_type == "interface_type":
        return await interfaces_module.update_interface_type(
            pool,
            tenant_id=tenant_id,
            name=resource_name,
            required_properties=definition.get("required_properties"),
            required_actions=definition.get("required_actions"),
            description=definition.get("description"),
            lifecycle_status=definition.get("lifecycle_status"),
            deprecation_reason=definition.get("deprecation_reason"),
            deprecation_deadline=definition.get("deprecation_deadline"),
            replacement_urn=definition.get("replacement_urn"),
            property_types=definition.get("property_types"),
            link_constraints=definition.get("link_constraints"),
            parent_interfaces=definition.get("parent_interfaces"),
        )
    if resource_type == "relation_type":
        mid_ot = definition.get("mid_object_type")
        if mid_ot is None and definition.get("mid_object_type_urn"):
            mid_ot = local_name(str(definition["mid_object_type_urn"]))
        previous = await relation_types_module.get_relation_type_by_name(pool, tenant_id, resource_name)
        updated = await relation_types_module.update_relation_type(
            pool,
            tenant_id=tenant_id,
            workspace_id=workspace_id,
            name=resource_name,
            target_property=definition.get("target_property"),
            cardinality=definition.get("cardinality"),
            storage_kind=definition.get("storage_kind"),
            join_dataset_urn=definition.get("join_dataset_urn"),
            join_source_column=definition.get("join_source_column"),
            join_target_column=definition.get("join_target_column"),
            mid_object_type=mid_ot,
            mid_source_property=definition.get("mid_source_property"),
            mid_target_property=definition.get("mid_target_property"),
            source_display_name=definition.get("source_display_name"),
            source_plural_display_name=definition.get("source_plural_display_name"),
            source_api_name=definition.get("source_api_name"),
            source_visibility=definition.get("source_visibility"),
            target_display_name=definition.get("target_display_name"),
            target_plural_display_name=definition.get("target_plural_display_name"),
            target_api_name=definition.get("target_api_name"),
            target_visibility=definition.get("target_visibility"),
            lifecycle_status=definition.get("lifecycle_status"),
            type_classes=definition.get("type_classes"),
            project_urn=definition.get("project_urn"),
            clear_project_urn=bool(definition.get("clear_project_urn", False)),
        )
        from .. import catalog, core

        await catalog.sync_join_links_after_relation_change(
            pool, updated, core.ICEBERG_CONFIG, previous=previous
        )
        return updated
    if resource_type == "value_type":
        return await value_types_module.update_value_type(
            pool,
            tenant_id=tenant_id,
            name=resource_name,
            format_regex=definition.get("format_regex"),
            constraints=definition.get("constraints"),
            description=definition.get("description"),
            api_name=definition.get("api_name"),
            display_name=definition.get("display_name"),
            example_value=definition.get("example_value"),
            lifecycle_status=definition.get("lifecycle_status"),
            clear_example_value=bool(definition.get("clear_example_value", False)),
            format_regex_match=definition.get("format_regex_match"),
            project_urn=definition.get("project_urn"),
            clear_project_urn=bool(definition.get("clear_project_urn", False)),
        )
    if resource_type == "shared_property_type":
        return await shared_property_types_module.update_shared_property_type(
            pool,
            tenant_id=tenant_id,
            api_name=resource_name,
            display_name=definition.get("display_name"),
            description=definition.get("description"),
        )
    if resource_type == "action_type":
        # `create_action_type`'s SQL is already `ON CONFLICT DO UPDATE` —
        # merging a branch onto an existing Action Type just calls it
        # again, same as the `PUT /action-types/{name}` router endpoint does.
        return await _create_resource(
            pool,
            resource_type=resource_type,
            resource_name=resource_name,
            tenant_id=tenant_id,
            workspace_id=workspace_id,
            definition=definition,
        )
    raise ValueError(f"unknown resource_type: {resource_type!r} (expected one of {sorted(ALLOWED_RESOURCE_TYPES)})")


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
        raise ValueError(f"branch already exists: {branch_name!r}")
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
        raise ValueError(f"unknown branch: {branch_name!r}")
    if branch["status"] != "open":
        raise ValueError(f"branch {branch_name!r} is {branch['status']}, not open")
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
    """The merge gate. `decision == "approved"` calls through to the real
    registry's `create_*` (resource doesn't exist yet) or `update_*`
    (it does) — every existing structural validation those functions
    already do still applies, unchanged. `"changes_requested"` just
    records the review and leaves the branch `open`.
    """
    if decision not in ("approved", "changes_requested"):
        raise ValueError(f"invalid decision: {decision!r} (must be 'approved' or 'changes_requested')")
    branch = await get_resource_branch(pool, resource_type=resource_type, resource_name=resource_name, branch_name=branch_name, tenant_id=tenant_id)
    if branch is None:
        raise ValueError(f"unknown branch: {branch_name!r}")
    if branch["status"] != "open":
        raise ValueError(f"branch {branch_name!r} is {branch['status']}, not open")

    if decision == "approved":
        # Merge first: a merge the registry rejects leaves the branch open
        # with no approval recorded.
        definition = branch["proposed_definition"]
        if isinstance(definition, str):
            definition = json.loads(definition)
        existing = await _get_resource(pool, resource_type=resource_type, resource_name=resource_name, tenant_id=tenant_id, workspace_id=workspace_id)
        if existing is None:
            await _create_resource(
                pool, resource_type=resource_type, resource_name=resource_name, tenant_id=tenant_id,
                workspace_id=workspace_id, definition=definition,
            )
        else:
            await _update_resource(
                pool, resource_type=resource_type, resource_name=resource_name, tenant_id=tenant_id,
                workspace_id=workspace_id, definition=definition,
            )
    async with pool.acquire() as conn, conn.transaction():
        await conn.execute(
            "INSERT INTO ontology_review (branch_id, tenant_id, reviewer_urn, decision, note) VALUES ($1, $2, $3, $4, $5)",
            branch["id"], tenant_id, reviewer_urn, decision, note,
        )
        if decision == "approved":
            await conn.execute("UPDATE ontology_branch SET status = 'merged' WHERE id = $1", branch["id"])
    return await get_resource_branch(pool, resource_type=resource_type, resource_name=resource_name, branch_name=branch_name, tenant_id=tenant_id)
