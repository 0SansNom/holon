"""What the service does when a definition changes (`ontology.events`).

Before the change commits, the authorization graph gets the definition's
workspace and project parents: a definition never exists without them, and
a SpiceDB failure rolls the change back (503). After it commits, the
catalog rebuilds a relation's join links, and deleted definitions lose
their parents; failures there are logged.
"""

from __future__ import annotations

import logging
from typing import Optional

from holon_common import HolonError

from . import catalog, core, ontology
from .ontology.events import Change, subscribe

logger = logging.getLogger("knowledge.ontology_effects")

_AUTHZ_TYPE = {
    "relation_types": "relation_type",
    "value_types": "value_type",
    "shared_property_types": "shared_property_type",
    "object_types": "object_type",
}


def _workspace(change: Change, row: dict) -> str:
    urn = row.get("urn") or ""
    if change.registry == "relation_types" and urn:
        return ontology.workspace_of(urn)
    return change.workspace_id or core.WORKSPACE_ID


def _project(row: Optional[dict]) -> Optional[str]:
    return (row or {}).get("project_urn")


async def _parents(change: Change) -> None:
    resource_type = _AUTHZ_TYPE[change.registry]
    row = change.row or {}
    try:
        if change.kind == "created":
            await core.authz.write_relationship(
                resource_type=resource_type,
                resource_urn=row["urn"],
                relation="parent_workspace",
                subject_type="workspace",
                subject_urn=ontology.workspace_urn(change.tenant_id, _workspace(change, row)),
            )
        if change.kind in ("created", "published") or _project(row) != _project(change.previous):
            await core.authz.set_single_subject(
                resource_type=resource_type,
                resource_urn=row["urn"],
                relation="parent_project",
                subject_type="project",
                subject_urn=_project(row),
            )
    except Exception as exc:
        logger.exception("SpiceDB parents failed for %s %s", resource_type, row.get("urn"))
        raise HolonError.unavailable(
            "Unavailable", f"{resource_type} not saved: its SpiceDB parents could not be written: {exc}"
        ) from exc


async def _forget_parents(change: Change) -> None:
    resource_type = _AUTHZ_TYPE[change.registry]
    previous = change.previous or {}
    urn = previous.get("urn")
    if not urn:
        return
    await core.authz.delete_relationship(
        resource_type=resource_type,
        resource_urn=urn,
        relation="parent_workspace",
        subject_type="workspace",
        subject_urn=ontology.workspace_urn(change.tenant_id, _workspace(change, previous)),
    )
    await core.authz.set_single_subject(
        resource_type=resource_type, resource_urn=urn, relation="parent_project", subject_type="project",
        subject_urn=None,
    )


async def _on_change(change: Change) -> None:
    if change.kind in ("created", "updated", "published"):
        await _parents(change)


async def _after_change(change: Change) -> None:
    if change.kind == "deleted":
        await _forget_parents(change)


async def _join_links(change: Change) -> None:
    if change.kind in ("created", "updated") and change.row is not None:
        await catalog.sync_join_links_after_relation_change(
            core.pool, change.row, core.ICEBERG_CONFIG, previous=change.previous,
        )


def register() -> None:
    for registry in ("relation_types", "value_types", "shared_property_types", "object_types"):
        subscribe(registry, "before_commit", _on_change)
    for registry in ("relation_types", "shared_property_types"):
        subscribe(registry, "after_commit", _after_change)
    subscribe("relation_types", "after_commit", _join_links)
