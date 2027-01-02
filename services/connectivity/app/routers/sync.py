"""Connectivity sync routes."""
from __future__ import annotations

import os
from typing import Optional

from fastapi import APIRouter, Depends, Header, Query

from holon_common import EventActor, HolonError, Principal

from .. import (
    deps,
    generic_source_registry,
    object_source_registry,
    salesforce_source_registry,
    sftp_source_registry,
    sql_source_registry,
)
from ..deps import (
    SyncRequest,
    SyncResult,
    _authorize_source,
    _authorize_workspace,
    _resolve_workspace,
    current_principal,
)
from ..ingest import _run_sync_for_dataset

_MANUAL_SYNC_FETCH_TIMEOUT = float(os.environ.get("HOLON_MANUAL_SYNC_FETCH_TIMEOUT_SECONDS", "300"))

router = APIRouter()


async def _resolve_source_for_sync(tenant_id: str, dataset: str) -> Optional[dict]:
    for registry in (
        generic_source_registry,
        sql_source_registry,
        object_source_registry,
        sftp_source_registry,
        salesforce_source_registry,
    ):
        source = await registry.get_source(deps.pool, tenant_id, dataset)
        if source is not None:
            return source
    return None


@router.post("/sync", response_model=SyncResult)
async def run_sync(
    request: SyncRequest = SyncRequest(),
    principal: Principal = Depends(current_principal),
    workspace_id: Optional[str] = Query(None, alias="workspaceId"),
    x_holon_workspace_id: Optional[str] = Header(None, alias="X-Holon-Workspace-Id"),
) -> SyncResult:
    target_workspace = _resolve_workspace(
        explicit=request.workspace_id,
        workspace_id=workspace_id,
        x_holon_workspace_id=x_holon_workspace_id,
    )
    source = await _resolve_source_for_sync(principal.tenant_id, request.dataset)
    if source is not None and source.get("workspace_id"):
        stored = source["workspace_id"]
        if request.workspace_id and request.workspace_id != stored:
            raise HolonError.invalid_argument(
                "SourceWorkspaceMismatch",
                (
                    f"source {request.dataset!r} is bound to workspace {stored!r}; "
                    f"got {request.workspace_id!r}"
                ),
                dataset=request.dataset,
                expected_workspace_id=stored,
                got_workspace_id=request.workspace_id,
            )
        target_workspace = stored
        await _authorize_source(
            principal, "write", name=request.dataset, workspace_id=target_workspace
        )
    else:
        # Plugin-backed datasets (no source row) stay at workspace grain.
        await _authorize_workspace(principal, "write", workspace_id=target_workspace)
    actor = EventActor(type=principal.type, urn=principal.urn, on_behalf_of=principal.on_behalf_of)
    return await _run_sync_for_dataset(
        request.dataset,
        actor=actor,
        tenant_id=principal.tenant_id,
        workspace_id=target_workspace,
        fetch_timeout=_MANUAL_SYNC_FETCH_TIMEOUT,
    )


async def _filter_sync_rows_by_workspace(principal: Principal, rows: list[dict]) -> list[dict]:
    """Keep sync rows whose dataset workspace the principal may `read`."""
    allowed_cache: dict[str, bool] = {}
    visible: list[dict] = []
    for row in rows:
        urn = row.get("dataset_urn")
        if not urn or ":" not in urn:
            visible.append(row)
            continue
        parts = urn.split(":")
        ws = parts[2] if len(parts) >= 4 else ""
        if not ws:
            visible.append(row)
            continue
        if ws not in allowed_cache:
            try:
                await _authorize_workspace(principal, "read", workspace_id=ws)
                allowed_cache[ws] = True
            except HolonError:
                allowed_cache[ws] = False
        if allowed_cache[ws]:
            visible.append(row)
    return visible


@router.get("/syncs")
async def list_syncs(
    principal: Principal = Depends(current_principal),
    limit: int = Query(100, ge=1, le=1000),
    before_id: Optional[int] = Query(None, alias="beforeId", ge=1),
) -> list[dict]:
    """Successful syncs, newest first. Pass the last `id` as `beforeId` for the next page."""
    await _authorize_workspace(principal, "read")
    visible: list[dict] = []
    cursor = before_id
    while len(visible) < limit:
        rows = await deps.pool.fetch(
            "SELECT * FROM sync_run WHERE tenant_id = $1 AND ($2::bigint IS NULL OR id < $2) ORDER BY id DESC LIMIT $3",
            principal.tenant_id,
            cursor,
            limit,
        )
        if not rows:
            break
        visible.extend(await _filter_sync_rows_by_workspace(principal, [dict(row) for row in rows]))
        if len(rows) < limit:
            break
        last_id = rows[-1].get("id")
        if last_id is None or (cursor is not None and last_id >= cursor):
            break
        cursor = last_id
    return visible[:limit]


@router.get("/sync-failures")
async def list_sync_failures(
    principal: Principal = Depends(current_principal),
    limit: int = Query(100, ge=1, le=1000),
) -> list[dict]:
    """Failed and timed-out syncs, newest first; `/syncs` lists only the successful ones."""
    await _authorize_workspace(principal, "read")
    visible: list[dict] = []
    cursor: Optional[int] = None
    while len(visible) < limit:
        if cursor is None:
            rows = await deps.pool.fetch(
                "SELECT * FROM sync_failure WHERE tenant_id = $1 ORDER BY id DESC LIMIT $2",
                principal.tenant_id,
                limit,
            )
        else:
            rows = await deps.pool.fetch(
                "SELECT * FROM sync_failure WHERE tenant_id = $1 AND id < $2 ORDER BY id DESC LIMIT $3",
                principal.tenant_id,
                cursor,
                limit,
            )
        if not rows:
            break
        visible.extend(await _filter_sync_rows_by_workspace(principal, [dict(row) for row in rows]))
        if len(rows) < limit:
            break
        last_id = rows[-1].get("id")
        if last_id is None or (cursor is not None and last_id >= cursor):
            break
        cursor = last_id
    return visible[:limit]
