"""Catalog datasets, preview/stats, and join-dataset generation."""

from __future__ import annotations

import asyncio
import json
import logging
import uuid

from fastapi import APIRouter, Depends
from pydantic import BaseModel
from pyiceberg.exceptions import NoSuchTableError

from holon_common import EventActor, EventEnvelope, HolonError, Principal, build_urn
from holon_common.correlation import current_correlation_id

from ... import catalog, ontology, policy, resolver
from ... import core
from ...ontology_http import ontology_http_error
from ._auth import (
    _authorize_ontology_governance,
    _authorize_workspace_read,
)

router = APIRouter()
logger = logging.getLogger("knowledge.ontology_admin")


async def _authorize_dataset_read(principal: Principal, name: str, workspace_id: str | None = None) -> str | None:
    """Read on a workspace the dataset was synced into, not on the one the
    caller names. A dataset synced into several workspaces is the same
    table: read on any of them is enough. Returns that dataset's URN.
    Until Knowledge catalogues a fresh sync, read on the caller's own
    workspace stands in, and None is returned."""
    urns = [
        row["urn"]
        for row in await core.pool.fetch(
            "SELECT urn FROM dataset WHERE tenant_id = $1 AND display_name = $2 ORDER BY urn",
            principal.tenant_id, name,
        )
    ]
    if not urns:
        if workspace_id is None:
            raise HolonError.not_found("DatasetNotFound", f"dataset {name!r} has never been synced")
        await _authorize_workspace_read(principal, workspace_id)
        return None
    for dataset_urn in urns[:-1]:
        try:
            await _authorize_workspace_read(principal, ontology.workspace_of(dataset_urn))
        except HolonError:
            continue
        return dataset_urn
    await _authorize_workspace_read(principal, ontology.workspace_of(urns[-1]))
    return urns[-1]


async def _hidden_columns(principal: Principal, name: str) -> set[str]:
    """Columns an ObjectType over this dataset, in any workspace it was
    synced into, classifies at a level the caller may not read: their
    values are withheld, as on object reads."""
    hidden = await policy.hidden_levels(principal)
    if not hidden:
        return set()
    columns: set[str] = set()
    for row in await core.pool.fetch(
        "SELECT ot.urn, ot.classification, ot.property_mapping, ot.column_classification "
        "FROM object_type ot JOIN dataset d "
        "ON d.tenant_id = ot.tenant_id AND d.urn = ot.source_dataset_urn "
        "WHERE ot.tenant_id = $1 AND d.display_name = $2",
        principal.tenant_id, name,
    ):
        declared = row["column_classification"]
        declared = json.loads(declared) if isinstance(declared, str) else (declared or {})
        columns |= {column for column, level in declared.items() if level in hidden}
        if (row["classification"] or "internal") in hidden:
            mapping = row["property_mapping"]
            mapping = json.loads(mapping) if isinstance(mapping, str) else (mapping or {})
            columns |= {str(col) for col in mapping.values() if col}
    return columns


async def _authorize_dataset_object_types(principal: Principal, name: str) -> list[dict]:
    """Verify the caller may read (including ObjectType markings) every ObjectType mapped to this dataset."""
    rows = await core.pool.fetch(
        "SELECT ot.urn, ot.name FROM object_type ot JOIN dataset d "
        "ON d.tenant_id = ot.tenant_id AND d.urn = ot.source_dataset_urn "
        "WHERE ot.tenant_id = $1 AND d.display_name = $2",
        principal.tenant_id, name,
    )
    for row in rows:
        await core._authorize_object_type(principal, row["urn"], "read")
    return [dict(r) for r in rows]


@router.get("/catalog/datasets")
async def get_datasets(
    principal: Principal = Depends(core.current_principal),
    workspace_id: str = Depends(core.current_workspace),
) -> list[dict]:
    await _authorize_workspace_read(principal, workspace_id)
    return await catalog.list_datasets(core.pool, principal.tenant_id)


@router.get("/catalog/datasets/{name}/schema")
async def get_dataset_schema(
    name: str,
    principal: Principal = Depends(core.current_principal),
    workspace_id: str = Depends(core.current_workspace),
) -> dict:
    """Declared Iceberg columns (name, type, required). No row scan."""
    await _authorize_dataset_read(principal, name, workspace_id)
    try:
        return await asyncio.to_thread(resolver.dataset_schema, name, **core.iceberg_kwargs(principal.tenant_id))
    except (NoSuchTableError, ValueError) as exc:
        raise HolonError.not_found("DatasetNotFound", f"dataset {name!r} has never been synced") from exc


@router.get("/catalog/datasets/{name}/preview")
async def preview_dataset(
    name: str,
    principal: Principal = Depends(core.current_principal),
    workspace_id: str = Depends(core.current_workspace),
) -> dict:
    """One sample row's column names — what a "Create Object Type" form
    suggests a property mapping from, instead of asking a non-technical
    admin to type raw JSON keys from memory. Auth-only, like every other
    definition/metadata read in this router: a column *name* isn't row
    data the PDP has anything to enforce on, the sample value shown is
    illustrative only (never asserted to be safe to persist anywhere).
    """
    await _authorize_dataset_read(principal, name, workspace_id)
    mapped_types = await _authorize_dataset_object_types(principal, name)
    try:
        rows = await asyncio.to_thread(resolver.fetch_generic, name, **core.iceberg_kwargs(principal.tenant_id))
    except (NoSuchTableError, ValueError) as exc:
        # ValueError: `name` isn't even a legal Iceberg identifier
        # (holon_common.iceberg_ident) — such a dataset could never
        # have been synced, same "not found" outcome as NoSuchTableError.
        raise HolonError.not_found('DatasetNotFound', f"dataset {name!r} has never been synced") from exc
    for ot in mapped_types:
        rows = await core._filter_by_instance_markings(ot["urn"], principal.tenant_id, principal, rows)
    if not rows:
        return {"columns": []}
    hidden = await _hidden_columns(principal, name)
    return {
        "columns": [
            {"name": key, "sample": None if key in hidden else value, **({"masked": True} if key in hidden else {})}
            for key, value in rows[0].items()
        ]
    }


@router.get("/catalog/datasets/{name}/versions")
async def get_dataset_versions(name: str, principal: Principal = Depends(core.current_principal)) -> list[dict]:
    """Full snapshot history — every sync/pipeline-run that ever
    produced a version of this dataset, newest first. The data has
    always been recorded (`catalog._catalogue_sync` inserts one
    immutable `dataset_version` row per snapshot); this just exposes it.
    """
    if not await core.pool.fetchval(
        "SELECT EXISTS (SELECT 1 FROM dataset WHERE tenant_id = $1 AND display_name = $2)", principal.tenant_id, name
    ):
        return []
    dataset_urn = await _authorize_dataset_read(principal, name)
    return await catalog.list_dataset_versions(core.pool, principal.tenant_id, dataset_urn)


@router.get("/catalog/datasets/{name}/stats")
async def get_dataset_stats(
    name: str,
    principal: Principal = Depends(core.current_principal),
    workspace_id: str = Depends(core.current_workspace),
) -> dict:
    """The Iceberg table's real declared schema plus per-column stats
    (null/distinct counts, min/max) — heavier than `/preview` (a full
    scan + DuckDB aggregation, not one sample row), so its own endpoint.
    """
    await _authorize_dataset_read(principal, name, workspace_id)
    await _authorize_dataset_object_types(principal, name)
    try:
        stats = await asyncio.to_thread(
            resolver.dataset_schema_and_stats, name, **core.iceberg_kwargs(principal.tenant_id)
        )
    except (NoSuchTableError, ValueError) as exc:
        # ValueError: `name` isn't even a legal Iceberg identifier
        # (holon_common.iceberg_ident) — such a dataset could never
        # have been synced, same "not found" outcome as NoSuchTableError.
        raise HolonError.not_found('DatasetNotFound', f"dataset {name!r} has never been synced") from exc
    hidden = await _hidden_columns(principal, name)
    for column in stats.get("columns") or []:
        if column.get("name") in hidden:
            column.update({"min": None, "max": None, "masked": True})
    return stats


class GenerateJoinDatasetRequest(BaseModel):
    name: str
    source_column: str
    target_column: str


@router.post("/catalog/join-datasets", status_code=201)
async def generate_join_dataset(
    request: GenerateJoinDatasetRequest,
    principal: Principal = Depends(core.current_principal),
    workspace_id: str = Depends(core.current_workspace),
) -> dict:
    """Generate join table — empty 2-column Iceberg bridge.

    Publishes a `connectivity.sync.completed` event, same as every other
    dataset sync — cataloguing happens in Knowledge's own bus consumer
    (`catalog.consume_events`), not via a direct Postgres write, so the
    projection stays reconstructible from the bus alone (no connector
    actually ran this sync, so `connector_urn` names this feature itself
    as the producing "connector"). Requires workspace `approve`.
    """
    from ... import join_datasets

    await _authorize_ontology_governance(principal, workspace_id)
    try:
        result = await asyncio.to_thread(
            join_datasets.create_empty_join_table,
            request.name,
            tenant_id=principal.tenant_id,
            source_column=request.source_column,
            target_column=request.target_column,
            **core.ICEBERG_CONFIG,
        )
    except ValueError as exc:
        raise ontology_http_error(exc, 'DatasetValidationFailed') from exc
    payload = join_datasets.catalog_payload(
        tenant_id=principal.tenant_id, workspace_id=workspace_id, result=result
    )
    connector_urn = build_urn(principal.tenant_id, workspace_id, "connector", "join-dataset-generator")
    event_id = uuid.uuid4().hex
    await core.producer.publish(
        EventEnvelope(
            event_id=event_id,
            event_type="connectivity.sync.completed",
            tenant_id=principal.tenant_id,
            workspace_id=workspace_id,
            aggregate_type="Connector",
            aggregate_id=connector_urn,
            correlation_id=current_correlation_id() or event_id,
            partition_key=f"{principal.tenant_id}/{payload['dataset_urn']}",
            producer="knowledge-platform@0.1.0",
            actor=EventActor(type=principal.type, urn=principal.urn, on_behalf_of=principal.on_behalf_of),
            payload={**payload, "connector_urn": connector_urn, "source_dataset_version_urn": None},
        )
    )
    return {
        **payload,
        "source_column": result.source_column,
        "target_column": result.target_column,
        "iceberg_namespace": result.namespace,
        "iceberg_table": result.table,
    }
