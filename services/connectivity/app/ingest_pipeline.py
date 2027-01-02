"""Pipeline transform runs for Connectivity."""
from __future__ import annotations

import asyncio
import functools
import logging
import os
import re
from datetime import datetime, timezone
from typing import Optional
from urllib.parse import quote

import httpx

from holon_common import EventActor, HolonError, Principal, build_urn, issue_token

from . import deps, iceberg_reader, iceberg_writer, pipeline
from .deps import (
    ICEBERG_CONFIG,
    JWT_ACTIVE_KID,
    JWT_SECRET,
    JWT_SECRETS,
    KNOWLEDGE_URL,
    resource_workspace,
)
from .file_batches import iter_in_thread
from .ingest_sync import _finalize_sync

logger = logging.getLogger("connectivity.scheduler")


_PIPELINE_RUNNER = "connectivity-pipeline-runner"
_PIPELINE_CONNECTOR = "pipeline-transform"
PIPELINE_BATCH_ROWS = int(os.environ.get("HOLON_PIPELINE_BATCH_ROWS", "5000"))
_FUNCTION_NAME_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._-]{0,127}$")


def _function_invocation_token(*, tenant_id: str) -> str:
    """Mint a short-lived token for the pipeline's tenant, so functions resolve there."""
    principal = Principal(
        urn=build_urn(tenant_id, "global", "service-account", _PIPELINE_RUNNER),
        type="service_account",
        tenant_id=tenant_id,
        display_name="Connectivity Pipeline Runner",
    )
    return issue_token(
        principal, JWT_SECRET, ttl_seconds=60, kid=JWT_ACTIVE_KID, secrets=JWT_SECRETS
    )

async def _latest_dataset_version_urn(dataset_name: str, *, tenant_id: str) -> Optional[str]:
    """Latest dataset_version_urn of the tenant's dataset, whichever workspace produced it.

    Iceberg tables are keyed by (tenant, name), so the workspace segment of the URN is not matched.
    """
    suffix = f":dataset:{dataset_name}"
    row = await deps.pool.fetchrow(
        "SELECT dataset_version_urn FROM sync_run WHERE tenant_id = $1 "
        "AND right(dataset_urn, length($2)) = $2 ORDER BY id DESC LIMIT 1",
        tenant_id, suffix,
    )
    return row["dataset_version_urn"] if row else None

async def _transform_batch(client: httpx.AsyncClient, step: dict, rows: list[dict], *, tenant_id: str) -> list[dict]:
    """Run one batch through the step's function, then check its value-type casts."""
    headers = {"Authorization": f"Bearer {_function_invocation_token(tenant_id=tenant_id)}"}
    fn_name = step["function_name"]
    if not isinstance(fn_name, str) or not _FUNCTION_NAME_RE.match(fn_name):
        raise ValueError(f"invalid function_name {fn_name!r}")
    response = await client.post(
        f"{KNOWLEDGE_URL}/api/holon/functions/{quote(fn_name, safe='')}/invoke",
        json={"rows": rows},
        headers=headers,
    )
    response.raise_for_status()
    output_rows = response.json()["rows"]

    casts = step.get("value_type_casts") or {}
    if casts:
        cast_response = await client.post(
            f"{KNOWLEDGE_URL}/value-types/validate-casts",
            json={"casts": casts, "rows": output_rows},
            headers=headers,
        )
        cast_response.raise_for_status()
        cast_result = cast_response.json()
        if not cast_result.get("ok", False):
            sample = cast_result.get("errors") or []
            raise ValueError(
                f"step {step['step_name']!r} value_type_casts failed "
                f"({cast_result.get('error_count', len(sample))} errors): {sample[:3]}"
            )
    return output_rows


async def _run_pipeline(name: str, *, actor: EventActor, tenant_id: str) -> dict:
    """Execute pipeline transform steps sequentially and finalize outputs."""
    definition = await pipeline.get_pipeline(deps.pool, tenant_id, name)
    if definition is None:
        raise HolonError.not_found('PipelineNotFound', f"unknown pipeline: {name}", name=name)

    workspace_id = resource_workspace(definition)
    connector_urn = build_urn(tenant_id, "global", "connector", _PIPELINE_CONNECTOR)
    run_started_at = datetime.now(timezone.utc)
    step_results: list[dict] = []

    try:
        for step in definition["steps"]:
            step_started_at = datetime.now(timezone.utc)
            source_dataset_version_urn = await _latest_dataset_version_urn(step["input_dataset"], tenant_id=tenant_id)

            writer = iceberg_writer.SnapshotWriter(step["output_dataset"], tenant_id=tenant_id, **ICEBERG_CONFIG)
            input_batches = iter_in_thread(
                functools.partial(
                    iceberg_reader.iter_table_batches,
                    step["input_dataset"],
                    tenant_id=tenant_id,
                    batch_rows=PIPELINE_BATCH_ROWS,
                    **ICEBERG_CONFIG,
                )
            )
            async with httpx.AsyncClient(timeout=30.0) as client:
                async for input_rows in input_batches:
                    output_rows = await _transform_batch(client, step, input_rows, tenant_id=tenant_id)
                    await asyncio.to_thread(writer.add, output_rows)
            write_result = await asyncio.to_thread(writer.commit)
            step_finished_at = datetime.now(timezone.utc)

            sync_result = await _finalize_sync(
                connector_urn=connector_urn,
                dataset_name=step["output_dataset"],
                result=write_result,
                started_at=step_started_at,
                finished_at=step_finished_at,
                actor=actor,
                source_dataset_version_urn=source_dataset_version_urn,
                producer={
                    "kind": "pipeline",
                    "pipeline_name": name,
                    "step_name": step["step_name"],
                    "function_name": step["function_name"],
                },
                tenant_id=tenant_id,
                workspace_id=workspace_id,
            )
            step_results.append({"step_name": step["step_name"], **sync_result.model_dump()})
    except Exception as exc:
        run_finished_at = datetime.now(timezone.utc)
        await pipeline.record_run(
            deps.pool,
            tenant_id=tenant_id,
            pipeline_name=name,
            status="failed",
            started_at=run_started_at,
            finished_at=run_finished_at,
            step_results=step_results,
            error=str(exc),
        )
        raise HolonError.invalid_argument('PipelineRunFailed', f"pipeline run failed: {exc}") from exc

    run_finished_at = datetime.now(timezone.utc)
    return await pipeline.record_run(
        deps.pool,
        tenant_id=tenant_id,
        pipeline_name=name,
        status="succeeded",
        started_at=run_started_at,
        finished_at=run_finished_at,
        step_results=step_results,
    )

