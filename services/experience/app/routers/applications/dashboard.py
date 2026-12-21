"""Read-only dashboard widgets for an application."""

from __future__ import annotations

from typing import Any, Optional

from fastapi import APIRouter, Depends, Request

from holon_common import HolonError, Principal

from ... import application_builder, deps, ui_component_registry
from ...deps import (
    KNOWLEDGE_URL,
    WORKSPACE_ID,
    _get_runtime_application_or_404,
    _get_json,
    _seg,
    _upstream_authorization,
    _upstream_detail,
    current_principal,
)

router = APIRouter()

# Knowledge returns up to 10 000 rows per page when no pageSize is given;
# a KPI follows nextPageToken up to this many pages, then says it stopped.
_KPI_MAX_PAGES = 10


def _rows_of(body: Any) -> list:
    if isinstance(body, dict):
        for key in ("data", "items"):
            if isinstance(body.get(key), list):
                return body[key]
        return []
    return body if isinstance(body, list) else []


async def _object_set_rows(widget: dict, object_set: str, authorization: Optional[str]) -> list:
    status_code, body = await _get_json(
        f"{KNOWLEDGE_URL}/api/ontologies/{WORKSPACE_ID}/objectSets/{_seg(object_set)}/objects",
        authorization=authorization,
    )
    if status_code != 200:
        raise HolonError.from_http(status_code, _upstream_detail(body), error_name="UpstreamError")
    if not isinstance(body, dict):
        raise HolonError.from_http(502, "unexpected object-set evaluate response", error_name='UpstreamBadResponse')
    declared_type = widget.get("objectType")
    if declared_type and body.get("object_type") != declared_type:
        raise HolonError.invalid_argument('ObjectSetEvaluateFailed', (
                f"object set {object_set!r} targets {body.get('object_type')!r}, "
                f"not widget ObjectType {declared_type!r}"),
        )
    return _rows_of(body)


async def _object_type_rows(
    object_type: str, authorization: Optional[str], *, max_pages: int
) -> tuple[list, bool]:
    """Rows of an ObjectType over at most `max_pages` pages, and whether more remain."""
    rows: list = []
    token: Optional[str] = None
    for _ in range(max_pages):
        status_code, body = await _get_json(
            f"{KNOWLEDGE_URL}/api/ontologies/{WORKSPACE_ID}/objects/{_seg(object_type)}",
            authorization=authorization,
            params={"pageToken": token} if token else None,
        )
        if status_code != 200:
            # `_upstream_detail` keeps the error body flat instead of nesting
            # `{"detail": {"detail": ...}}`.
            raise HolonError.from_http(status_code, _upstream_detail(body), error_name="UpstreamError")
        rows.extend(_rows_of(body))
        token = body.get("nextPageToken") if isinstance(body, dict) else None
        if not token:
            return rows, False
    return rows, True


@router.get("/api/applications/{name}/dashboard")
async def application_dashboard(
    name: str, http_request: Request, principal: Principal = Depends(current_principal)
) -> dict:
    """Fetch read-only widget data for application dashboard surface.

    `truncated` is true when the widget saw only part of the rows: a
    table or plugin gets the first page, a KPI up to `_KPI_MAX_PAGES`.
    """
    application = await _get_runtime_application_or_404(name, principal)
    authorization = _upstream_authorization(http_request)
    widgets_out = []
    for widget in application_builder.get_dashboard_widgets(application):
        object_set = widget.get("objectSet")
        is_kpi = widget["component"] == "kpi"
        if object_set:
            rows, truncated = await _object_set_rows(widget, object_set, authorization), False
        else:
            rows, truncated = await _object_type_rows(
                widget["objectType"], authorization, max_pages=_KPI_MAX_PAGES if is_kpi else 1
            )
        if is_kpi:
            widgets_out.append(
                {
                    "label": widget.get("label"),
                    "component": "kpi",
                    "value": len(rows),
                    "truncated": truncated,
                    "objectSet": object_set,
                }
            )
        elif widget["component"] == "table":
            widgets_out.append(
                {
                    "label": widget.get("label"),
                    "component": "table",
                    "rows": rows,
                    "truncated": truncated,
                    "objectSet": object_set,
                }
            )
        else:
            plugin_registration = await ui_component_registry.get_component_registration_by_name(
                deps.pool, widget["component"]
            )
            widgets_out.append(
                {
                    "label": widget.get("label"),
                    "component": widget["component"],
                    "rows": rows,
                    "truncated": truncated,
                    "objectSet": object_set,
                    "iframeUrl": plugin_registration["manifest"]["iframe_url"] if plugin_registration else None,
                }
            )
    return {"applicationName": name, "widgets": widgets_out}
