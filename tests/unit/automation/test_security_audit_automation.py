"""Security audit regression tests for Automation."""

from __future__ import annotations

import asyncio
import sys
from pathlib import Path
from unittest.mock import AsyncMock, MagicMock

import pytest

REPO = Path(__file__).resolve().parents[3]
sys.modules.setdefault("asyncpg", MagicMock())
sys.path.insert(0, str(REPO / "libs"))
sys.path.insert(0, str(REPO / "services" / "automation"))

from app import agent_chain_trigger, workflow  # noqa: E402

pytestmark = pytest.mark.unit


def test_chain_agent_principal_does_not_hardcode_fr() -> None:
    p_default = agent_chain_trigger.chain_agent_principal("acme", on_behalf_of="hl:acme:global:user:u1")
    assert p_default.country is None
    assert p_default.on_behalf_of == "hl:acme:global:user:u1"

    p_de = agent_chain_trigger.chain_agent_principal(
        "acme", on_behalf_of="hl:acme:global:user:u1", country="DE"
    )
    assert p_de.country == "DE"


def test_get_workflow_execution_scopes_by_tenant() -> None:
    pool = MagicMock()
    pool.fetchrow = AsyncMock(return_value={"id": 1, "tenant_id": "acme", "approval_id": 42})
    row = asyncio.run(workflow.get_workflow_execution(pool, 42, tenant_id="acme"))
    assert row is not None
    sql, *args = pool.fetchrow.call_args.args
    assert "tenant_id = $2" in sql
    assert args == [42, "acme"]
