"""Instance edit write / apply / compensate / revert for declarative actions."""
from __future__ import annotations

import json
from datetime import datetime, timezone
from typing import Any, Optional

import asyncpg

from holon_common import Principal, outbox

from .declarative_criteria import _deep_set, _object_type_and_instance_id_from_instance_urn
from .hardcoded import _event


async def _write_instance_edits(
    conn: asyncpg.Connection,
    tenant_id: str,
    object_type: str,
    instance_id: str,
    resolved: dict[str, Any],
    *,
    action_urn: str,
    actor: Principal,
    at: datetime,
    base_instance: Optional[dict] = None,
) -> tuple[dict, dict]:
    """Upsert into ``object_instance_edit`` + prior-value capture.

    Keys may be dotted paths (``address.city``) — the top-level property
    is rewritten as a merged struct (P2d nested struct edit).
    """
    result: dict[str, Any] = {}
    prior: dict[str, Any] = {}

    top_level: dict[str, Any] = {}
    loaded_base: Optional[dict] = base_instance
    loaded_mapping: Optional[dict] = None
    base_checked = base_instance is not None
    for key, value in resolved.items():
        if "." not in key:
            top_level[key] = value
            continue
        top, *rest = key.split(".")
        existing_val = top_level.get(top)
        if existing_val is None:
            existing_row = await conn.fetchrow(
                "SELECT property_value FROM object_instance_edit WHERE tenant_id = $1 AND object_type = $2 "
                "AND instance_id = $3 AND property_name = $4",
                tenant_id, object_type, instance_id, top,
            )
            if existing_row is not None:
                existing_val = json.loads(existing_row["property_value"])
            else:
                if not base_checked:
                    base_checked = True
                    from .. import ontology, serving_store

                    loaded_base = await serving_store.get_instance(conn, object_type, tenant_id, instance_id)
                    if loaded_base is not None:
                        ot_def = await ontology.get_object_type_by_name(conn, tenant_id, object_type)
                        loaded_mapping = (ot_def or {}).get("property_mapping") or {}
                if loaded_base is not None:
                    src_col = (loaded_mapping or {}).get(top) or top
                    raw_base = loaded_base.get(src_col)
                    if raw_base is None and src_col != top:
                        raw_base = loaded_base.get(top)
                    if isinstance(raw_base, str):
                        try:
                            raw_base = json.loads(raw_base)
                        except ValueError:
                            raw_base = None
                    existing_val = dict(raw_base) if isinstance(raw_base, dict) else None
            if not isinstance(existing_val, dict):
                existing_val = {}
            top_level[top] = existing_val
        if not isinstance(top_level[top], dict):
            top_level[top] = {}
        top_level[top] = _deep_set(top_level[top], rest, value)

    for property_name, value in top_level.items():
        existing = await conn.fetchrow(
            "SELECT property_value FROM object_instance_edit WHERE tenant_id = $1 AND object_type = $2 "
            "AND instance_id = $3 AND property_name = $4 FOR UPDATE",
            tenant_id, object_type, instance_id, property_name,
        )
        prior[property_name] = {
            "existed": existing is not None,
            "value": json.loads(existing["property_value"]) if existing is not None else None,
        }
        await conn.execute(
            """
            INSERT INTO object_instance_edit
                (tenant_id, object_type, instance_id, property_name, property_value, set_by_action_urn, set_by_urn, set_at)
            VALUES ($1, $2, $3, $4, $5::jsonb, $6, $7, $8)
            ON CONFLICT (tenant_id, object_type, instance_id, property_name) DO UPDATE SET
                property_value = EXCLUDED.property_value,
                set_by_action_urn = EXCLUDED.set_by_action_urn,
                set_by_urn = EXCLUDED.set_by_urn,
                set_at = EXCLUDED.set_at
            """,
            tenant_id, object_type, instance_id, property_name, json.dumps(value), action_urn, actor.urn, at,
        )
        result[property_name] = value
    return result, prior

async def _apply_declarative_edits(
    conn: asyncpg.Connection,
    tenant_id: str,
    object_type: str,
    instance_id: str,
    edits: list[dict],
    parameters: dict[str, Any],
    *,
    action_urn: str,
    actor: Principal,
    at: datetime,
    workspace_id: str = "global",
    reason: str = "",
) -> tuple[dict, dict]:
    """Resolve a static `edits` declaration into property overlays plus
    optional structural rules (create/delete object + link), then write
    both in the same transaction. Property results stay flat
    (`{property: value}`); structural ops are bagged under
    `__structural__` so response splatting and writeback stay compatible.

    An edit sourced from `parameter_name: "reason"` reads the
    invocation's own top-level `reason` — always available, never a
    declared parameter, so recording e.g. `credit_hold_reason` needs no
    parameter of its own to duplicate what the caller already supplied.
    """
    from ..action_structural import (
        STRUCTURAL_KEY,
        apply_structural_edits,
        is_property_edit,
    )

    resolved = {
        edit["property"]: (
            reason
            if edit["source"] == "parameter" and edit["parameter_name"] == "reason"
            else parameters.get(edit["parameter_name"]) if edit["source"] == "parameter" else edit["value"]
        )
        for edit in edits
        if is_property_edit(edit)
    }
    result, prior = await _write_instance_edits(
        conn, tenant_id, object_type, instance_id, resolved, action_urn=action_urn, actor=actor, at=at,
    )
    structural = await apply_structural_edits(
        conn,
        tenant_id=tenant_id,
        workspace_id=workspace_id,
        target_object_type=object_type,
        target_instance_id=instance_id,
        edits=edits,
        parameters=parameters,
        action_urn=action_urn,
        actor=actor,
        at=at,
    )
    if structural.get("links") or structural.get("objects"):
        result = {**result, STRUCTURAL_KEY: structural}
        prior = {**prior, STRUCTURAL_KEY: structural}
    return result, prior

async def _bind_invocation_id(
    conn: asyncpg.Connection,
    *,
    tenant_id: str,
    object_type: str,
    instance_id: str,
    property_names: list[str],
    invocation_id: int,
    at: datetime,
    actor_urn: str,
) -> None:
    """Mark the edit rows this invocation just wrote, inside its transaction.

    A later write of the same property replaces `invocation_id`. Compensation
    restores a property only while it still points at this invocation.
    """
    if not property_names:
        return
    await conn.execute(
        """
        UPDATE object_instance_edit SET invocation_id = $1
        WHERE tenant_id = $2 AND object_type = $3 AND instance_id = $4
          AND property_name = ANY($5::text[]) AND set_at = $6 AND set_by_urn = $7
        """,
        invocation_id, tenant_id, object_type, instance_id, property_names, at, actor_urn,
    )


async def _load_serving_instance(
    pool: asyncpg.Pool, object_type: str, tenant_id: str, instance_id: str
) -> Optional[dict]:
    """Serving-store row with pending Action edits on its columns. No warehouse fallback."""
    from .. import ontology, serving_store

    row = await serving_store.get_instance(pool, object_type, tenant_id, instance_id)
    if row is None:
        return None
    definition = await ontology.get_object_type_by_name(pool, tenant_id, object_type)
    edits = await serving_store.load_edits(pool, object_type, tenant_id, [str(instance_id)])
    return serving_store.overlay_edits(
        row, edits.get(str(instance_id), {}), (definition or {}).get("property_mapping") or {}
    )


async def _load_masked_instance(
    pool: asyncpg.Pool,
    object_type: str,
    tenant_id: str,
    workspace_id: str,
    instance_id: str,
    principal: Principal,
) -> Optional[dict]:
    """The instance a read would return: serving store, overlays, confidential fields masked."""
    row = await _load_serving_instance(pool, object_type, tenant_id, instance_id)
    if row is None:
        return None
    from .. import ontology
    from ..masking import _mask_confidential_properties

    definition = await ontology.get_object_type_by_name(pool, tenant_id, object_type)
    if definition is None:
        return row
    masked = await _mask_confidential_properties(definition["urn"], principal, [row])
    return masked[0]


async def _referenced_instance_for_principal(
    pool: asyncpg.Pool,
    object_type: str,
    tenant_id: str,
    workspace_id: str,
    instance_id: str,
    principal: Principal,
) -> Optional[dict]:
    """Object-reference parameter. A missing type, a denied read, and a missing row are the same answer."""
    from holon_common import HolonError

    from .. import core

    try:
        object_type_urn = await core._object_type_urn_for(object_type, tenant_id, workspace_id)
    except KeyError:
        return None
    try:
        await core._authorize_object_type(principal, object_type_urn, "read")
    except HolonError as exc:
        if exc.status_code in (403, 404):
            return None
        raise
    row = await _load_serving_instance(pool, object_type, tenant_id, instance_id)
    if row is None or not await core._filter_by_instance_markings(object_type_urn, tenant_id, principal, [row]):
        return None
    return await _load_masked_instance(pool, object_type, tenant_id, workspace_id, instance_id, principal)


async def _compensate_declarative_action(
    pool: asyncpg.Pool,
    *,
    tenant_id: str,
    workspace_id: str,
    approval_id: int,
    action_name: str,
    instance_urn: str,
    decider: Principal,
    error: str,
) -> None:
    """Restore the prior values of the invocation this approval applied.

    The invocation is the one stored with `approval_id`, not the latest
    write of this action on the instance. A property whose edit row now
    belongs to a later invocation is left as it is (`skipped_properties`).
    """
    object_type, instance_id = _object_type_and_instance_id_from_instance_urn(instance_urn)
    invocation = await pool.fetchrow(
        "SELECT id, edits, prior_values FROM action_invocation "
        "WHERE tenant_id = $1 AND approval_id = $2 ORDER BY id DESC LIMIT 1",
        tenant_id, approval_id,
    )
    if invocation is None:
        raise ValueError(f"approval {approval_id} has no recorded invocation to compensate")
    edits = invocation["edits"] or {}
    if isinstance(edits, str):
        edits = json.loads(edits)
    prior_values = invocation["prior_values"] or {}
    if isinstance(prior_values, str):
        prior_values = json.loads(prior_values)
    from ..action_structural import STRUCTURAL_KEY, property_edit_keys, revert_structural

    property_priors = {
        key: prior_values[key]
        for key in property_edit_keys(prior_values)
        if isinstance(prior_values.get(key), dict) and "existed" in prior_values[key]
    }
    structural = edits.get(STRUCTURAL_KEY) if isinstance(edits, dict) else None

    at = datetime.now(timezone.utc)
    skipped: list[str] = []
    restored: list[str] = []
    async with pool.acquire() as conn:
        async with conn.transaction():
            for property_name, prior in property_priors.items():
                current = await conn.fetchrow(
                    "SELECT invocation_id FROM object_instance_edit WHERE tenant_id = $1 AND object_type = $2 "
                    "AND instance_id = $3 AND property_name = $4 FOR UPDATE",
                    tenant_id, object_type, instance_id, property_name,
                )
                if current is None:
                    continue
                if current["invocation_id"] != invocation["id"]:
                    skipped.append(property_name)
                    continue
                if prior["existed"]:
                    await conn.execute(
                        "UPDATE object_instance_edit SET property_value = $1::jsonb, set_by_action_urn = $2, "
                        "set_by_urn = $3, set_at = $4, invocation_id = NULL "
                        "WHERE tenant_id = $5 AND object_type = $6 AND instance_id = $7 AND property_name = $8",
                        json.dumps(prior["value"]), "compensate", decider.urn, at,
                        tenant_id, object_type, instance_id, property_name,
                    )
                else:
                    await conn.execute(
                        "DELETE FROM object_instance_edit WHERE tenant_id = $1 AND object_type = $2 "
                        "AND instance_id = $3 AND property_name = $4 AND invocation_id = $5",
                        tenant_id, object_type, instance_id, property_name, invocation["id"],
                    )
                restored.append(property_name)
            if structural and not skipped:
                await revert_structural(
                    conn,
                    tenant_id=tenant_id,
                    structural=structural,
                    action_urn="compensate",
                    actor=decider,
                    at=at,
                )
            await conn.execute(
                "UPDATE action_approval SET status = 'failed', decision_note = $1 WHERE id = $2",
                f"compensated: {error}", approval_id,
            )
            event = _event(
                event_type="knowledge.action.compensated",
                tenant_id=tenant_id,
                workspace_id=workspace_id,
                instance_urn=instance_urn,
                actor=decider,
                payload={
                    "action_name": action_name,
                    "instance_urn": instance_urn,
                    "approval_id": approval_id,
                    "error": error,
                    "restored_properties": restored,
                    "skipped_properties": skipped,
                },
            )
            await outbox.enqueue(conn, event)

async def revert_declarative_action(
    pool: asyncpg.Pool, *, invocation_id: int, tenant_id: str, workspace_id: str, actor: Principal
) -> dict:
    """User-initiated undo of a single already-applied declarative
    invocation — a different concern from `_compensate_declarative_action`
    above (that one reverses a *failed saga's* Step 1, triggered by
    Automation, deletes the overlay rows outright). This restores the
    exact prior state `_apply_declarative_edits` captured, and only ever
    for the single most recent qualifying invocation — standard
    stated rule, replicated exactly: "cannot be reverted if any
    subsequent edit has been made to that object, even on a different
    property."
    """
    preview = await pool.fetchrow(
        "SELECT id, action_name, instance_urn, edits, reverted_at, actor_urn FROM action_invocation WHERE id = $1 AND tenant_id = $2",
        invocation_id, tenant_id,
    )
    if preview is None:
        raise LookupError(f"action invocation {invocation_id} not found")
    if preview["edits"] is None:
        raise ValueError("this invocation made no declarative edits and cannot be reverted")
    if preview["reverted_at"] is not None:
        raise ValueError(f"invocation {invocation_id} was already reverted")
    if preview["actor_urn"] != actor.urn:
        raise ValueError("only the user who applied this action can revert it")

    from . import _get_action_definition

    definition = await _get_action_definition(pool, tenant_id, preview["action_name"])
    if (definition or {}).get("writeback_dataset"):
        raise ValueError("this Action writes back to an external dataset — the external write cannot be undone, so it cannot be reverted")

    object_type, instance_id = _object_type_and_instance_id_from_instance_urn(preview["instance_urn"])
    from ..action_structural import STRUCTURAL_KEY, property_edit_keys, revert_structural

    at = datetime.now(timezone.utc)
    async with pool.acquire() as conn:
        async with conn.transaction():
            await conn.execute(
                "SELECT pg_advisory_xact_lock(hashtextextended($1, 0))",
                f"action-instance:{tenant_id}:{object_type}:{instance_id}",
            )
            row = await conn.fetchrow(
                "SELECT * FROM action_invocation WHERE id = $1 AND tenant_id = $2 FOR UPDATE",
                invocation_id, tenant_id,
            )
            if row is None:
                raise LookupError(f"action invocation {invocation_id} not found")
            if row["edits"] is None:
                raise ValueError("this invocation made no declarative edits and cannot be reverted")
            if row["reverted_at"] is not None:
                raise ValueError(f"invocation {invocation_id} was already reverted")
            if row["actor_urn"] != actor.urn:
                raise ValueError("only the user who applied this action can revert it")

            later = await conn.fetchval(
                "SELECT 1 FROM action_invocation WHERE tenant_id = $1 AND instance_urn = $2 AND edits IS NOT NULL "
                "AND reverted_at IS NULL AND id > $3 LIMIT 1",
                tenant_id, row["instance_urn"], invocation_id,
            )
            if later:
                raise ValueError("a later action has been applied to this object since — only the most recent edit can be reverted")

            prior_values = row["prior_values"]
            if isinstance(prior_values, str):
                prior_values = json.loads(prior_values)
            edits_payload = row["edits"]
            if isinstance(edits_payload, str):
                edits_payload = json.loads(edits_payload)

            property_priors = {
                key: prior_values[key]
                for key in property_edit_keys(prior_values)
                if isinstance(prior_values.get(key), dict) and "existed" in prior_values[key]
            }
            structural = None
            if isinstance(edits_payload, dict):
                structural = edits_payload.get(STRUCTURAL_KEY)
            if structural is None and isinstance(prior_values, dict):
                structural = prior_values.get(STRUCTURAL_KEY)

            for property_name, prior in property_priors.items():
                if prior["existed"]:
                    await conn.execute(
                        "UPDATE object_instance_edit SET property_value = $1::jsonb, set_by_action_urn = $2, "
                        "set_by_urn = $3, set_at = $4 WHERE tenant_id = $5 AND object_type = $6 "
                        "AND instance_id = $7 AND property_name = $8 AND invocation_id = $9",
                        json.dumps(prior["value"]), "revert", actor.urn, at, tenant_id, object_type, instance_id, property_name, invocation_id,
                    )
                else:
                    await conn.execute(
                        "DELETE FROM object_instance_edit WHERE tenant_id = $1 AND object_type = $2 "
                        "AND instance_id = $3 AND property_name = $4 AND invocation_id = $5",
                        tenant_id, object_type, instance_id, property_name, invocation_id,
                    )
            if structural:
                await revert_structural(
                    conn,
                    tenant_id=tenant_id,
                    structural=structural,
                    action_urn="revert",
                    actor=actor,
                    at=at,
                )
            updated = await conn.execute(
                "UPDATE action_invocation SET reverted_at = $1 WHERE id = $2 AND tenant_id = $3 AND reverted_at IS NULL",
                at, invocation_id, tenant_id,
            )
            if updated != "UPDATE 1":
                raise ValueError(f"invocation {invocation_id} was already reverted")
            event = _event(
                event_type="knowledge.action.reverted",
                tenant_id=tenant_id,
                workspace_id=workspace_id,
                instance_urn=row["instance_urn"],
                actor=actor,
                payload={"action_name": row["action_name"], "instance_urn": row["instance_urn"], "invocation_id": invocation_id},
            )
            await outbox.enqueue(conn, event)

    return {
        "status": "reverted",
        "invocationId": invocation_id,
        "restoredProperties": list(property_priors.keys()),
        "revertedStructural": bool(structural),
    }

async def _get_unmasked_instance(
    pool: asyncpg.Pool, object_type: str, tenant_id: str, workspace_id: str, instance_id: str
) -> Optional[dict]:
    """The instance as reads see it, unmasked — what submission criteria and
    Function-backed edits are evaluated against. Serving store only."""
    return await _load_serving_instance(pool, object_type, tenant_id, instance_id)
