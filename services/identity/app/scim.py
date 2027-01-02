"""SCIM 2.0 provisioning server (RFC 7643/7644), mounted at `/scim/v2`."""

from __future__ import annotations

import os
import re
import secrets
from typing import Any, Optional
from urllib.parse import quote, unquote

import asyncpg
from fastapi import APIRouter, Depends, Request

from holon_common import HolonError, Principal, build_urn

from .access_ops import _apply_access_change, provision_principal
from .deps import _principal_from_row
from .status_events import enqueue_principal_status_event
from .federation import urn_safe_local_name

_USER_SCHEMA = "urn:ietf:params:scim:schemas:core:2.0:User"
_GROUP_SCHEMA = "urn:ietf:params:scim:schemas:core:2.0:Group"
_LIST_SCHEMA = "urn:ietf:params:scim:api:messages:2.0:ListResponse"


def _scim_bearer_token() -> str:
    raw = os.environ.get("HOLON_SCIM_BEARER_TOKEN", "")
    if raw.startswith(("env:", "vault:", "k8s:", "aws:")):
        from holon_common.secrets import get_secret

        return get_secret(raw)
    return raw


def scim_enabled() -> bool:
    return bool(os.environ.get("HOLON_SCIM_BEARER_TOKEN"))


def _scim_tenant_id() -> str:
    """Extract tenant ID for SCIM operations."""
    return os.environ.get("HOLON_SCIM_TENANT_ID") or os.environ["HOLON_TENANT_ID"]


async def require_scim_token(request: Request) -> None:
    if not scim_enabled():
        raise HolonError.not_found("ScimNotConfigured", "SCIM is not configured")
    header = request.headers.get("Authorization", "")
    token = header.removeprefix("Bearer ").strip() if header.startswith("Bearer ") else ""
    if not token or not secrets.compare_digest(token, _scim_bearer_token()):
        raise HolonError.unauthorized("InvalidScimToken", "invalid or missing SCIM bearer token")


router = APIRouter(dependencies=[Depends(require_scim_token)])


def _scim_error(status_code: int, detail: str) -> HolonError:
    # SCIM error bodies have their own shape (RFC 7644 §3.12); HolonError
    # already renders a JSON body + status via install_error_handlers, so
    # this only needs to pick the right status/detail — schema shape is a
    # cosmetic difference most connectors don't actually key off of.
    return HolonError(status_code=status_code, error_name="ScimError", detail=detail)



_FILTER_RE = re.compile(r'^\s*(\w+)\s+eq\s+"([^"]*)"\s*$', re.IGNORECASE)


def parse_eq_filter(filter_str: Optional[str]) -> Optional[tuple[str, str]]:
    if not filter_str:
        return None
    match = _FILTER_RE.match(filter_str)
    if not match:
        raise ValueError(f"unsupported SCIM filter (only `attr eq \"value\"` is supported): {filter_str!r}")
    return match.group(1), match.group(2)




MAX_RESULTS = 200


def _page(start_index: Optional[int], count: Optional[int]) -> tuple[int, int]:
    """(offset, limit) for SCIM's 1-based startIndex and count (RFC 7644 §3.4.2.4)."""
    offset = max(1, start_index or 1) - 1
    limit = MAX_RESULTS if count is None else min(max(0, count), MAX_RESULTS)
    return offset, limit


def _list_response(resources: list[dict[str, Any]], *, total: int, offset: int) -> dict[str, Any]:
    return {
        "schemas": [_LIST_SCHEMA],
        "totalResults": total,
        "startIndex": offset + 1,
        "itemsPerPage": len(resources),
        "Resources": resources,
    }


def _scim_bool(value: Any) -> bool:
    """Booleans also arrive as "True"/"false" strings (Entra ID without aadOptscim062020)."""
    if isinstance(value, bool):
        return value
    if isinstance(value, str) and value.strip().lower() in {"true", "false"}:
        return value.strip().lower() == "true"
    raise _scim_error(400, f"active must be a boolean, got {value!r}")


def _user_resource(row: asyncpg.Record) -> dict[str, Any]:
    scim_id = quote(row["urn"], safe="")
    return {
        "schemas": [_USER_SCHEMA],
        "id": scim_id,
        "externalId": row["external_id"],
        "userName": row.get("scim_user_name") or row["urn"].rsplit(":", 1)[-1],
        "displayName": row["display_name"],
        "active": row["status"] == "active",
        "meta": {"resourceType": "User", "location": f"/scim/v2/Users/{scim_id}"},
    }


async def _fetch_principal_row(pool: asyncpg.Pool, urn: str) -> Optional[asyncpg.Record]:
    return await pool.fetchrow("SELECT * FROM principal WHERE urn = $1", urn)


def _require_scim_tenant(row: asyncpg.Record) -> None:
    if row["tenant_id"] != _scim_tenant_id():
        raise _scim_error(404, "User not found")


def _require_user_type(row: asyncpg.Record) -> None:
    if row["type"] != "user":
        raise _scim_error(404, "not a SCIM User (principal is a group/service-account/agent)")


def _scim_actor() -> Principal:
    tenant_id = _scim_tenant_id()
    return Principal(
        urn=build_urn(tenant_id, "global", "service-account", "scim-provisioner"),
        type="service_account",
        tenant_id=tenant_id,
        display_name="SCIM Provisioner",
    )


async def _set_status_or_fail(pool: asyncpg.Pool, urn: str, status: str) -> None:
    updated = await enqueue_principal_status_event(
        pool,
        target_principal_urn=urn,
        status=status,
        actor=_scim_actor(),
        tenant_id=_scim_tenant_id(),
        workspace_id=os.environ["HOLON_WORKSPACE_ID"],
    )
    if updated is None:
        raise _scim_error(500, "failed to persist principal status change")


@router.get("/Users")
async def list_users(
    request: Request,
    filter: Optional[str] = None,
    startIndex: Optional[int] = None,
    count: Optional[int] = None,
) -> dict:
    pool = request.app.state.pool
    tenant_id = _scim_tenant_id()
    offset, limit = _page(startIndex, count)
    try:
        parsed = parse_eq_filter(filter)
    except ValueError as exc:
        raise _scim_error(400, str(exc)) from exc

    if parsed is None:
        total = await pool.fetchval(
            "SELECT count(*) FROM principal WHERE tenant_id = $1 AND type = 'user'", tenant_id
        )
        rows = await pool.fetch(
            "SELECT * FROM principal WHERE tenant_id = $1 AND type = 'user' ORDER BY urn LIMIT $2 OFFSET $3",
            tenant_id, limit, offset,
        )
        return _list_response([_user_resource(row) for row in rows], total=int(total), offset=offset)

    attr, value = parsed
    column = {"externalid": "external_id", "id": "urn"}.get(attr.lower())
    if column == "urn":
        value = unquote(value)
    if column:
        rows = await pool.fetch(
            f"SELECT * FROM principal WHERE tenant_id = $1 AND type = 'user' AND {column} = $2", tenant_id, value
        )
    elif attr.lower() == "username":
        # Users created before scim_user_name existed are found by their sanitized local name.
        legacy_urn = build_urn(tenant_id, "global", "user", urn_safe_local_name(value, fallback="scim-user"))
        rows = await pool.fetch(
            "SELECT * FROM principal WHERE tenant_id = $1 AND type = 'user' "
            "AND (lower(scim_user_name) = lower($2) OR (scim_user_name IS NULL AND urn = $3))",
            tenant_id, value, legacy_urn,
        )
    else:
        raise _scim_error(400, f"unsupported filter attribute: {attr!r}")

    resources = [_user_resource(row) for row in rows]
    return _list_response(resources[offset:offset + limit], total=len(resources), offset=offset)


@router.post("/Users", status_code=201)
async def create_user(request: Request, body: dict) -> dict:
    pool = request.app.state.pool
    tenant_id = _scim_tenant_id()
    user_name = body.get("userName")
    if not user_name:
        raise _scim_error(400, "userName is required")
    local_name = urn_safe_local_name(user_name, fallback="scim-user")
    display_name = (
        body.get("displayName")
        or (body.get("name") or {}).get("formatted")
        or user_name
    )
    active = _scim_bool(body.get("active", True))

    taken = await pool.fetchval(
        "SELECT 1 FROM principal WHERE tenant_id = $1 AND lower(scim_user_name) = lower($2)",
        tenant_id, str(user_name),
    )
    if taken:
        raise _scim_error(409, "a User with this userName already exists")
    try:
        created = await provision_principal(
            tenant_id=tenant_id,
            type="user",
            local_name=local_name,
            display_name=str(display_name),
            external_id=body.get("externalId"),
            actor=_scim_actor(),
        )
    except asyncpg.UniqueViolationError as exc:
        raise _scim_error(409, "a User with this userName already exists") from exc
    try:
        await pool.execute(
            "UPDATE principal SET scim_user_name = $2 WHERE urn = $1", created["urn"], str(user_name)
        )
    except asyncpg.UniqueViolationError as exc:
        raise _scim_error(409, "a User with this userName already exists") from exc

    if not active:
        await _set_status_or_fail(pool, created["urn"], "disabled")
        created["status"] = "disabled"
    row = await _fetch_principal_row(pool, created["urn"])
    return _user_resource(row)


@router.get("/Users/{scim_id}")
async def get_user(request: Request, scim_id: str) -> dict:
    row = await _fetch_principal_row(request.app.state.pool, unquote(scim_id))
    if row is None:
        raise _scim_error(404, "User not found")
    _require_scim_tenant(row)
    _require_user_type(row)
    return _user_resource(row)


def _active_from_patch(body: dict) -> Optional[bool]:
    """Extract active status from SCIM PATCH payload."""
    for op in body.get("Operations", []):
        path = (op.get("path") or "").lower()
        value = op.get("value")
        if path == "active":
            return _scim_bool(value)
        if not path and isinstance(value, dict) and "active" in value:
            return _scim_bool(value["active"])
    return None


@router.patch("/Users/{scim_id}")
async def patch_user(request: Request, scim_id: str, body: dict) -> dict:
    pool = request.app.state.pool
    urn = unquote(scim_id)
    row = await _fetch_principal_row(pool, urn)
    if row is None:
        raise _scim_error(404, "User not found")
    _require_scim_tenant(row)
    _require_user_type(row)

    active = _active_from_patch(body)
    if active is not None:
        new_status = "active" if active else "disabled"
        await _set_status_or_fail(pool, urn, new_status)

    row = await _fetch_principal_row(pool, urn)
    return _user_resource(row)


@router.put("/Users/{scim_id}")
async def replace_user(request: Request, scim_id: str, body: dict) -> dict:
    pool = request.app.state.pool
    urn = unquote(scim_id)
    row = await _fetch_principal_row(pool, urn)
    if row is None:
        raise _scim_error(404, "User not found")
    _require_scim_tenant(row)
    _require_user_type(row)

    display_name = body.get("displayName") or (body.get("name") or {}).get("formatted")
    if display_name:
        await pool.execute("UPDATE principal SET display_name = $2 WHERE urn = $1", urn, str(display_name))
    external_id = body.get("externalId")
    if external_id is not None:
        await pool.execute("UPDATE principal SET external_id = $2 WHERE urn = $1", urn, external_id)
    active = body.get("active")
    if active is not None:
        new_status = "active" if _scim_bool(active) else "disabled"
        await _set_status_or_fail(pool, urn, new_status)

    row = await _fetch_principal_row(pool, urn)
    return _user_resource(row)


@router.delete("/Users/{scim_id}", status_code=204, response_model=None)
async def delete_user(request: Request, scim_id: str) -> None:
    """Soft-delete SCIM user by setting status to disabled."""
    pool = request.app.state.pool
    urn = unquote(scim_id)
    row = await _fetch_principal_row(pool, urn)
    if row is None:
        raise _scim_error(404, "User not found")
    _require_scim_tenant(row)
    _require_user_type(row)
    await _set_status_or_fail(pool, urn, "disabled")




async def _principal_index(pool: asyncpg.Pool, tenant_id: str) -> dict:
    """The tenant's principals by SpiceDB object id. SCIM only ever adds
    same-tenant members (`patch_group`)."""
    from holon_common.spicedb_id import index_by_spicedb_object_id

    rows = await pool.fetch("SELECT urn, display_name FROM principal WHERE tenant_id = $1", tenant_id)
    return index_by_spicedb_object_id(rows)


async def _group_members(
    pool: asyncpg.Pool, authz, group_urn: str, *, by_object_id: Optional[dict] = None
) -> list[dict[str, Any]]:
    """Retrieve member principals for a group."""
    relationships = await authz.read_relationships(resource_type="principal", resource_urn=group_urn, relation="member")
    if by_object_id is None:
        by_object_id = await _principal_index(pool, _scim_tenant_id())
    members = []
    for rel in relationships:
        subject = rel.get("subject", {}).get("object", {})
        if subject.get("objectType") != "principal":
            continue
        row = by_object_id.get(subject.get("objectId", ""))
        if row is None:
            continue
        members.append({"value": quote(row["urn"], safe=""), "display": row["display_name"]})
    return members


def _group_resource(row: asyncpg.Record, members: list[dict[str, Any]]) -> dict[str, Any]:
    scim_id = quote(row["urn"], safe="")
    return {
        "schemas": [_GROUP_SCHEMA],
        "id": scim_id,
        "externalId": row["external_id"],
        "displayName": row["display_name"],
        "members": members,
        "meta": {"resourceType": "Group", "location": f"/scim/v2/Groups/{scim_id}"},
    }


@router.get("/Groups")
async def list_groups(
    request: Request,
    filter: Optional[str] = None,
    startIndex: Optional[int] = None,
    count: Optional[int] = None,
    excludedAttributes: Optional[str] = None,
) -> dict:
    pool = request.app.state.pool
    tenant_id = _scim_tenant_id()
    offset, limit = _page(startIndex, count)
    try:
        parsed = parse_eq_filter(filter)
    except ValueError as exc:
        raise _scim_error(400, str(exc)) from exc

    if parsed is None:
        total = int(await pool.fetchval(
            "SELECT count(*) FROM principal WHERE tenant_id = $1 AND type = 'group'", tenant_id
        ))
        rows = await pool.fetch(
            "SELECT * FROM principal WHERE tenant_id = $1 AND type = 'group' ORDER BY urn LIMIT $2 OFFSET $3",
            tenant_id, limit, offset,
        )
    else:
        attr, value = parsed
        if attr.lower() == "externalid":
            rows = await pool.fetch(
                "SELECT * FROM principal WHERE tenant_id = $1 AND type = 'group' AND external_id = $2", tenant_id, value
            )
        elif attr.lower() == "displayname":
            rows = await pool.fetch(
                "SELECT * FROM principal WHERE tenant_id = $1 AND type = 'group' AND display_name = $2", tenant_id, value
            )
        else:
            raise _scim_error(400, f"unsupported filter attribute: {attr!r}")
        total = len(rows)
        rows = rows[offset:offset + limit]

    excluded = {a.strip().lower() for a in (excludedAttributes or "").split(",")}
    resources = []
    if "members" in excluded:
        for row in rows:
            resource = _group_resource(row, [])
            del resource["members"]
            resources.append(resource)
        return _list_response(resources, total=total, offset=offset)
    by_object_id = await _principal_index(pool, tenant_id) if rows else {}
    for row in rows:
        members = await _group_members(pool, request.app.state.authz, row["urn"], by_object_id=by_object_id)
        resources.append(_group_resource(row, members))
    return _list_response(resources, total=total, offset=offset)


@router.post("/Groups", status_code=201)
async def create_group(request: Request, body: dict) -> dict:
    pool = request.app.state.pool
    authz = request.app.state.authz
    tenant_id = _scim_tenant_id()
    display_name = body.get("displayName")
    if not display_name:
        raise _scim_error(400, "displayName is required")
    local_name = urn_safe_local_name(display_name, fallback="scim-group")

    try:
        created = await provision_principal(
            tenant_id=tenant_id, type="group", local_name=local_name,
            display_name=str(display_name), external_id=body.get("externalId"),
            actor=_scim_actor(),
        )
    except asyncpg.UniqueViolationError as exc:
        raise _scim_error(409, "a Group with this displayName already exists") from exc

    for member in body.get("members", []) or []:
        member_urn = unquote(member.get("value", ""))
        member_row = await _fetch_principal_row(pool, member_urn) if member_urn else None
        if member_row is not None and member_row["tenant_id"] == tenant_id:
            await _apply_access_change(
                granted=True,
                target=_principal_from_row(member_row),
                resource_type="principal",
                resource_urn=created["urn"],
                relation="member",
                actor=_scim_actor(),
                tenant_id=tenant_id,
                audit_action="identity.group.member_added",
            )

    row = await _fetch_principal_row(pool, created["urn"])
    members = await _group_members(pool, authz, row["urn"])
    return _group_resource(row, members)


@router.get("/Groups/{scim_id}")
async def get_group(request: Request, scim_id: str) -> dict:
    pool = request.app.state.pool
    urn = unquote(scim_id)
    row = await _fetch_principal_row(pool, urn)
    if row is None or row["type"] != "group":
        raise _scim_error(404, "Group not found")
    if row["tenant_id"] != _scim_tenant_id():
        raise _scim_error(404, "Group not found")
    members = await _group_members(pool, request.app.state.authz, urn)
    return _group_resource(row, members)


@router.patch("/Groups/{scim_id}")
async def patch_group(request: Request, scim_id: str, body: dict) -> dict:
    """Apply SCIM PATCH member updates to a group."""
    pool = request.app.state.pool
    authz = request.app.state.authz
    group_urn = unquote(scim_id)
    row = await _fetch_principal_row(pool, group_urn)
    if row is None or row["type"] != "group":
        raise _scim_error(404, "Group not found")
    if row["tenant_id"] != _scim_tenant_id():
        raise _scim_error(404, "Group not found")

    for op in body.get("Operations", []):
        action = (op.get("op") or "").lower()
        raw_path = (op.get("path") or "").strip()
        path = raw_path.lower()
        if path.startswith("members[") and action == "remove":
            import re as _re

            match = _re.match(r'^members\[value\s+eq\s+"([^"]+)"\]$', raw_path, flags=_re.IGNORECASE)
            if not match:
                raise _scim_error(400, f"unsupported SCIM PATCH filter path: {raw_path}")
            member_urn = unquote(match.group(1))
            member_row = await _fetch_principal_row(pool, member_urn)
            if member_row is not None and member_row["tenant_id"] == _scim_tenant_id():
                await _apply_access_change(
                    granted=False,
                    target=_principal_from_row(member_row),
                    resource_type="principal",
                    resource_urn=group_urn,
                    relation="member",
                    actor=_scim_actor(),
                    tenant_id=_scim_tenant_id(),
                    audit_action="identity.group.member_removed",
                )
            continue
        if path != "members":
            # IdPs send displayName/externalId updates alongside membership
            # changes (Entra ID, Okta); groups keep no other attribute here.
            continue
        values = op.get("value") or []
        if isinstance(values, dict):
            values = [values]
        if action == "replace":
            desired: dict[str, dict] = {}
            for entry in values:
                member_urn = unquote(entry.get("value", "")) if isinstance(entry, dict) else unquote(str(entry))
                if not member_urn:
                    continue
                member_row = await _fetch_principal_row(pool, member_urn)
                if member_row is not None and member_row["tenant_id"] == _scim_tenant_id():
                    desired[member_urn] = member_row
            current = {m["value"] for m in await _group_members(pool, authz, group_urn)}
            for remove_urn in current - set(desired):
                remove_row = await _fetch_principal_row(pool, remove_urn)
                if remove_row is not None and remove_row["tenant_id"] == _scim_tenant_id():
                    await _apply_access_change(
                        granted=False,
                        target=_principal_from_row(remove_row),
                        resource_type="principal",
                        resource_urn=group_urn,
                        relation="member",
                        actor=_scim_actor(),
                        tenant_id=_scim_tenant_id(),
                        audit_action="identity.group.member_removed",
                    )
            for add_urn, add_row in desired.items():
                if add_urn in current:
                    continue
                await _apply_access_change(
                    granted=True,
                    target=_principal_from_row(add_row),
                    resource_type="principal",
                    resource_urn=group_urn,
                    relation="member",
                    actor=_scim_actor(),
                    tenant_id=_scim_tenant_id(),
                    audit_action="identity.group.member_added",
                )
            continue
        if action not in ("add", "remove"):
            raise _scim_error(400, f"unsupported SCIM PATCH op: {action!r}")
        for entry in values:
            member_urn = unquote(entry.get("value", "")) if isinstance(entry, dict) else unquote(str(entry))
            if not member_urn:
                continue
            member_row = await _fetch_principal_row(pool, member_urn)
            if member_row is None or member_row["tenant_id"] != _scim_tenant_id():
                continue
            if action == "add":
                await _apply_access_change(
                    granted=True,
                    target=_principal_from_row(member_row),
                    resource_type="principal",
                    resource_urn=group_urn,
                    relation="member",
                    actor=_scim_actor(),
                    tenant_id=_scim_tenant_id(),
                    audit_action="identity.group.member_added",
                )
            else:
                await _apply_access_change(
                    granted=False,
                    target=_principal_from_row(member_row),
                    resource_type="principal",
                    resource_urn=group_urn,
                    relation="member",
                    actor=_scim_actor(),
                    tenant_id=_scim_tenant_id(),
                    audit_action="identity.group.member_removed",
                )

    row = await _fetch_principal_row(pool, group_urn)
    members = await _group_members(pool, authz, group_urn)
    return _group_resource(row, members)




@router.get("/ServiceProviderConfig")
async def service_provider_config() -> dict:
    return {
        "schemas": ["urn:ietf:params:scim:schemas:core:2.0:ServiceProviderConfig"],
        "patch": {"supported": True},
        "bulk": {"supported": False, "maxOperations": 0, "maxPayloadSize": 0},
        "filter": {"supported": True, "maxResults": MAX_RESULTS},
        "changePassword": {"supported": False},
        "sort": {"supported": False},
        "etag": {"supported": False},
        "authenticationSchemes": [
            {"type": "oauthbearertoken", "name": "Bearer Token", "description": "Static bearer token"}
        ],
    }


@router.get("/ResourceTypes")
async def resource_types() -> dict:
    resources = [
        {
            "schemas": ["urn:ietf:params:scim:schemas:core:2.0:ResourceType"],
            "id": "User",
            "name": "User",
            "endpoint": "/Users",
            "schema": _USER_SCHEMA,
        },
        {
            "schemas": ["urn:ietf:params:scim:schemas:core:2.0:ResourceType"],
            "id": "Group",
            "name": "Group",
            "endpoint": "/Groups",
            "schema": _GROUP_SCHEMA,
        },
    ]
    return {"schemas": [_LIST_SCHEMA], "totalResults": len(resources), "Resources": resources}


@router.get("/Schemas")
async def schemas() -> dict:
    resources = [
        {"id": _USER_SCHEMA, "name": "User", "description": "Holon principal (type=user)"},
        {"id": _GROUP_SCHEMA, "name": "Group", "description": "Holon principal (type=group)"},
    ]
    return {"schemas": [_LIST_SCHEMA], "totalResults": len(resources), "Resources": resources}
