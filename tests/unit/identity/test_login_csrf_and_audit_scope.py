"""OIDC state is bound to the browser; the tenant audit view needs tenant-wide rights."""

from __future__ import annotations

import asyncio
from unittest.mock import AsyncMock, MagicMock

import pytest
from fastapi import Response

from app import deps, governance, oidc
from holon_common import HolonError, Principal


def _decision(allowed: bool) -> MagicMock:
    decision = MagicMock()
    decision.allowed = allowed
    decision.reason = "no"
    return decision


def test_state_cookie_round_trip() -> None:
    response = Response()
    oidc.set_state_cookie(response, "abc")
    header = response.headers["set-cookie"]
    assert f"{oidc.STATE_COOKIE}=abc" in header
    assert "HttpOnly" in header and "SameSite=lax" in header and "Secure" in header
    cleared = Response()
    oidc.clear_state_cookie(cleared)
    assert f'{oidc.STATE_COOKIE}=""' in cleared.headers["set-cookie"]


def test_state_cookie_must_match_the_callback_state() -> None:
    assert oidc.state_cookie_matches("abc", "abc") is True
    assert oidc.state_cookie_matches("abc", "abd") is False
    assert oidc.state_cookie_matches(None, "abc") is False
    assert oidc.state_cookie_matches("", "") is False


def test_tenant_audit_needs_tenant_approve_or_the_only_workspace(monkeypatch) -> None:
    actor = Principal(urn="hl:acme:global:user:ws-admin", type="user", tenant_id="acme", display_name="w")
    deps.authz = MagicMock()
    deps.authz.authorize = AsyncMock(return_value=_decision(True))
    asyncio.run(governance._authorize_tenant_audit(actor, "acme"))

    workspace_check = AsyncMock(return_value="hl:acme:global:workspace:main")
    monkeypatch.setattr(governance, "_authorize_workspace_governance", workspace_check)
    deps.authz.authorize = AsyncMock(return_value=_decision(False))
    monkeypatch.setattr(governance, "list_workspaces", AsyncMock(return_value=[{"workspace_id": "main"}]))
    asyncio.run(governance._authorize_tenant_audit(actor, "acme"))
    workspace_check.assert_awaited_once_with(actor, "acme", "main")

    monkeypatch.setattr(
        governance, "list_workspaces",
        AsyncMock(return_value=[{"workspace_id": "main"}, {"workspace_id": "marketing"}]),
    )
    with pytest.raises(HolonError) as denied:
        asyncio.run(governance._authorize_tenant_audit(actor, "acme"))
    assert denied.value.status_code == 403
