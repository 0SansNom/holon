from __future__ import annotations

import asyncio
import json
import sys
from pathlib import Path
from unittest.mock import AsyncMock, MagicMock, patch

import pytest

REPO = Path(__file__).resolve().parents[3]
sys.path.insert(0, str(REPO / "libs"))
sys.path.insert(0, str(REPO / "services" / "experience"))

from holon_common import HolonError  # noqa: E402
from app import application_builder  # noqa: E402


def _make_pool(conn):
    tx = MagicMock()
    tx.__aenter__ = AsyncMock(return_value=None)
    tx.__aexit__ = AsyncMock(return_value=False)
    conn.transaction.return_value = tx
    acq = MagicMock()
    acq.__aenter__ = AsyncMock(return_value=conn)
    acq.__aexit__ = AsyncMock(return_value=False)
    pool = MagicMock()
    pool.acquire.return_value = acq
    return pool


@pytest.mark.unit
def test_get_agent_app_session_owner_scopes_by_tenant_and_application() -> None:
    pool = MagicMock()
    pool.fetchval = AsyncMock(return_value="hl:acme:global:user:a")
    owner = asyncio.run(
        application_builder.get_agent_app_session_owner(
            pool, "s1", tenant_id="acme", application_name="app-a"
        )
    )
    assert owner == "hl:acme:global:user:a"
    sql, *args = pool.fetchval.await_args.args
    assert "tenant_id = $2" in sql
    assert "application_name = $3" in sql
    assert args == ["s1", "acme", "app-a"]


@pytest.mark.unit
def test_create_or_update_draft_checks_status_draft_and_handles_unique_violation() -> None:
    conn = MagicMock()
    conn.fetchrow = AsyncMock(return_value={"id": 10, "status": "draft", "version": 1, "urn": "u"})
    conn.execute = AsyncMock(return_value="UPDATE 0")
    pool = _make_pool(conn)

    with (
        patch.object(application_builder, "_validate_definition", new_callable=AsyncMock, return_value={}),
        pytest.raises(HolonError) as exc_info,
    ):
        asyncio.run(
            application_builder.create_or_update_draft(
                pool,
                MagicMock(),
                tenant_id="acme",
                workspace_id="main",
                name="app",
                definition={"surfaces": []},
                knowledge_url="http://k",
                intelligence_url="http://i",
                authorization="Bearer t",
            )
        )
    assert exc_info.value.status_code == 409
    assert "AND status = 'draft'" in conn.execute.await_args.args[0]


@pytest.mark.unit
def test_promote_rejects_draft_changed_during_validation() -> None:
    conn = MagicMock()
    conn.fetchrow = AsyncMock(
        return_value={
            "id": 10,
            "status": "draft",
            "version": 1,
            "definition": json.dumps({"surfaces": [{"type": "objectApp"}]}),
        }
    )
    conn.execute = AsyncMock()
    pool = _make_pool(conn)

    with (
        patch.object(
            application_builder,
            "get_application",
            new_callable=AsyncMock,
            return_value={
                "id": 10,
                "status": "draft",
                "version": 1,
                "definition": {"surfaces": []},
            },
        ),
        patch.object(application_builder, "_validate_definition", new_callable=AsyncMock, return_value={}),
        pytest.raises(HolonError) as exc_info,
    ):
        asyncio.run(
            application_builder.promote(
                pool,
                MagicMock(),
                tenant_id="acme",
                name="app",
                knowledge_url="http://k",
                intelligence_url="http://i",
                authorization="Bearer t",
            )
        )
    assert exc_info.value.status_code == 409
    conn.execute.assert_not_awaited()
