"""Object-app list, detail, and declared actions."""

from __future__ import annotations

from typing import Optional

from fastapi import APIRouter, Depends, Query, Request, Response

from holon_common import HolonError, Principal

from ... import application_builder
from ...deps import (
    KNOWLEDGE_URL,
    WORKSPACE_ID,
    _get_runtime_application_or_404,
    _get_json,
    _json_object,
    _proxy,
    _seg,
    _upstream_authorization,
    _upstream_detail,
    current_principal,
)

router = APIRouter()

@router.get("/api/applications/{name}/data")
async def application_list_data(
    name: str,
    http_request: Request,
    pageSize: Optional[int] = Query(None, ge=1),
    pageToken: Optional[str] = None,
    principal: Principal = Depends(current_principal),
) -> dict:
    """Read list data for the objectApp surface, one page at a time.

    `nextPageToken` is non-null when more rows exist; pass it back as
    `pageToken`. An Object Set is evaluated whole by Knowledge, so it is
    always a single page.
    """
    application = await _get_runtime_application_or_404(name, principal)
    object_type = application_builder.resolve_object_app_object_type(application)
    if object_type is None:
        raise HolonError.invalid_argument('ApplicationSurfaceMissing', f"application {name!r} declares no objectApp surface")
    authorization = _upstream_authorization(http_request)
    object_set = application_builder.resolve_object_app_object_set(application)
    if object_set:
        status_code, body = await _get_json(
            f"{KNOWLEDGE_URL}/api/ontologies/{WORKSPACE_ID}/objectSets/{_seg(object_set)}/objects",
            authorization=authorization,
        )
        if status_code != 200:
            raise HolonError.from_http(status_code, _upstream_detail(body), error_name="UpstreamError")
        if not isinstance(body, dict):
            raise HolonError.from_http(502, "unexpected object-set evaluate response", error_name='UpstreamBadResponse')
        if body.get("object_type") != object_type:
            raise HolonError.invalid_argument('ObjectSetEvaluateFailed', (
                    f"object set {object_set!r} targets {body.get('object_type')!r}, "
                    f"not application ObjectType {object_type!r}"),
            )
        return {"data": body.get("data", body.get("items", [])), "nextPageToken": None}
    params = {k: v for k, v in (("pageSize", pageSize), ("pageToken", pageToken)) if v is not None}
    status_code, body = await _get_json(
        f"{KNOWLEDGE_URL}/api/ontologies/{WORKSPACE_ID}/objects/{_seg(object_type)}",
        authorization=authorization,
        params=params or None,
    )
    if status_code != 200:
        raise HolonError.from_http(status_code, _upstream_detail(body), error_name="UpstreamError")
    if not isinstance(body, dict) or not isinstance(body.get("data"), list):
        raise HolonError.from_http(502, "unexpected object list response", error_name='UpstreamBadResponse')
    return {"data": body["data"], "nextPageToken": body.get("nextPageToken")}


@router.get("/api/applications/{name}/data/{instance_id}")
async def application_detail_data(
    name: str, instance_id: str, http_request: Request, principal: Principal = Depends(current_principal)
) -> Response:
    application = await _get_runtime_application_or_404(name, principal)
    object_type = application_builder.resolve_object_app_object_type(application)
    if object_type is None:
        raise HolonError.invalid_argument('ApplicationSurfaceMissing', f"application {name!r} declares no objectApp surface")
    return await _proxy(
        "GET",
        f"{KNOWLEDGE_URL}/api/ontologies/{WORKSPACE_ID}/objects/{_seg(object_type)}/{_seg(instance_id)}",
        authorization=_upstream_authorization(http_request),
    )


@router.post("/api/applications/{name}/data/{instance_id}/actions/{action_name}")
async def application_invoke_action(
    name: str,
    instance_id: str,
    action_name: str,
    http_request: Request,
    principal: Principal = Depends(current_principal),
) -> Response:
    """Invoke action declared in application actionRefs."""
    application = await _get_runtime_application_or_404(name, principal)
    object_type = application_builder.resolve_object_app_object_type(application)
    if object_type is None:
        raise HolonError.invalid_argument('ApplicationSurfaceMissing', f"application {name!r} declares no objectApp surface")
    if not application_builder.is_action_declared(application, object_type, action_name):
        raise HolonError.forbidden(
            "ActionNotInApplication",
            f"application {name!r} did not declare {object_type}.{action_name}",
            application=name,
            object_type=object_type,
            action_name=action_name,
        )

    authorization = _upstream_authorization(http_request)
    full_name = f"{object_type}.{action_name}"
    body = await _json_object(http_request)
    return await _proxy(
        "POST",
        f"{KNOWLEDGE_URL}/api/ontologies/{WORKSPACE_ID}/objects/{_seg(object_type)}/{_seg(instance_id)}"
        f"/actions/{_seg(full_name)}",
        authorization=authorization,
        json=body,
    )
