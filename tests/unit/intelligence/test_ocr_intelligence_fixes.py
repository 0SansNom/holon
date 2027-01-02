from __future__ import annotations

import asyncio
import json
import sys
from datetime import datetime, timedelta, timezone
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock, patch

import pytest

REPO = Path(__file__).resolve().parents[3]
sys.path.insert(0, str(REPO / "libs"))
sys.path.insert(0, str(REPO / "services" / "intelligence"))

for _mod in ("anthropic", "joblib", "boto3"):
    if _mod not in sys.modules:
        sys.modules[_mod] = MagicMock()

from holon_common import HolonError, Principal  # noqa: E402
from app import agent_runtime, model_registry  # noqa: E402


@pytest.mark.unit
def test_artifact_key_is_tenant_scoped_and_validated() -> None:
    assert model_registry._artifact_key("acme", "churn", "1.0.0") == "models/acme/churn/1.0.0/model.joblib"
    for bad in ("../other", "a/b", "a\\b", "", "a..b"):
        with pytest.raises(ValueError):
            model_registry._artifact_key("acme", "churn", bad)
        with pytest.raises(ValueError):
            model_registry._artifact_key("acme", bad, "1.0")


@pytest.mark.unit
def test_model_registry_queries_are_scoped_by_tenant() -> None:
    pool = MagicMock()
    pool.fetchrow = AsyncMock(return_value=None)
    pool.execute = AsyncMock()
    assert asyncio.run(model_registry.get_model(pool, "beta", "churn")) is None
    sql, *args = pool.fetchrow.await_args.args
    assert "tenant_id = $1 AND name = $2" in sql
    assert args == ["beta", "churn"]


@pytest.mark.unit
def test_run_turn_rejects_concurrent_turn_and_returns_turn_delta() -> None:
    session = {
        "urn": "hl:acme:global:agent-session:s1",
        "status": "running",
        "expires_at": datetime.now(timezone.utc) + timedelta(minutes=10),
        "budget": {"max_iterations": 5, "max_tool_calls": 5, "max_tokens": 5000},
        "consumed": {"iterations": 1, "tool_calls": 0, "tokens": 1000},
        "system_prompt": "sys",
        "allowed_tools": [],
        "chain_trigger": False,
    }
    # Case 1: lock busy -> conflict
    busy_pool = MagicMock()
    busy_pool.fetchrow = AsyncMock(return_value=None)
    with patch.object(agent_runtime, "get_session", new_callable=AsyncMock, return_value=session):
        with pytest.raises(HolonError) as exc_info:
            asyncio.run(
                agent_runtime.run_turn(
                    busy_pool,
                    session_urn=session["urn"],
                    user_message="hi",
                    knowledge_url="http://know",
                    authorization="Bearer x",
                    llm=MagicMock(),
                )
            )
    assert exc_info.value.status_code == 409

    # Case 2: lock acquired -> returns per-turn token delta and releases only its own lock
    lock_ts = datetime.now(timezone.utc)
    pool = MagicMock()
    pool.fetchrow = AsyncMock(
        return_value={"consumed": json.dumps(session["consumed"]), "turn_started_at": lock_ts}
    )
    pool.execute = AsyncMock()
    llm = MagicMock()
    llm.complete = AsyncMock(
        return_value=SimpleNamespace(
            input_tokens=40,
            output_tokens=10,
            content_blocks=[{"type": "text", "text": "ok"}],
            text="ok",
        )
    )
    with (
        patch.object(agent_runtime, "get_session", new_callable=AsyncMock, return_value=session),
        patch.object(agent_runtime, "get_transcript", new_callable=AsyncMock, return_value=[]),
        patch.object(agent_runtime, "_record_turn", new_callable=AsyncMock),
        patch.object(agent_runtime, "_list_tools", new_callable=AsyncMock, return_value=([], {})),
    ):
        res = asyncio.run(
            agent_runtime.run_turn(
                pool,
                session_urn=session["urn"],
                user_message="hi",
                knowledge_url="http://know",
                authorization="Bearer x",
                llm=llm,
            )
        )
    assert res["consumed"]["tokens"] == 1050
    assert res["tokens"] == {"input": 40, "output": 10}
    release_calls = [c for c in pool.execute.await_args_list if "turn_in_progress = FALSE" in c.args[0]]
    assert len(release_calls) == 1
    assert "AND turn_started_at = $2" in release_calls[0].args[0]
    assert release_calls[0].args[2] == lock_ts


@pytest.mark.unit
def test_record_response_tokens_uses_turn_delta_not_cumulative(monkeypatch) -> None:
    monkeypatch.setenv("HOLON_TENANT_ID", "acme")
    monkeypatch.setenv("HOLON_WORKSPACE_ID", "main")
    monkeypatch.setenv("HOLON_JWT_SECRET", "s" * 32)
    monkeypatch.setenv("HOLON_DB_URL", "postgresql://u:p@localhost/db")
    monkeypatch.setenv("HOLON_KNOWLEDGE_URL", "http://know")
    monkeypatch.setenv("HOLON_KAFKA_BOOTSTRAP", "localhost:9092")
    monkeypatch.setenv("HOLON_SPICEDB_URL", "http://spicedb")
    monkeypatch.setenv("HOLON_SPICEDB_PRESHARED_KEY", "tok")
    monkeypatch.setenv("HOLON_OPA_URL", "http://opa")
    monkeypatch.setenv("HOLON_QDRANT_URL", "http://qdrant")
    monkeypatch.setenv("HOLON_S3_ENDPOINT", "http://minio")
    monkeypatch.setenv("AWS_ACCESS_KEY_ID", "ak")
    monkeypatch.setenv("AWS_SECRET_ACCESS_KEY", "sk")
    monkeypatch.setenv("AWS_REGION", "us-east-1")
    monkeypatch.setenv("HOLON_MODEL_BUCKET", "holon-warehouse")
    from app import deps

    principal = Principal(urn="hl:acme:global:user:a", type="user", tenant_id="acme", display_name="A")
    with patch.object(deps.spend_limits, "record_tokens", new_callable=AsyncMock) as rec:
        asyncio.run(
            deps.record_response_tokens(
                principal,
                {"tokens": {"input": 40, "output": 10}, "consumed": {"tokens": 1050}},
            )
        )
    rec.assert_awaited_once_with(deps.pool, tenant_id="acme", tokens=50)


@pytest.mark.unit
def test_replay_agent_session_enforces_spend_and_records_tokens() -> None:
    from app.routers import sessions

    principal = Principal(urn="hl:acme:global:user:a", type="user", tenant_id="acme", display_name="A")
    events_order: list[str] = []

    async def fake_enforce(p):
        events_order.append("enforce_spend")

    async def fake_replay(*args, **kwargs):
        events_order.append("replay_session")
        return {"sessionUrn": "s1", "tokens": {"input": 12, "output": 8}}

    async def fake_record(p, body):
        events_order.append(f"record:{body['tokens']['input'] + body['tokens']['output']}")

    with (
        patch.object(sessions, "require_intelligence_enabled"),
        patch.object(
            sessions.agent_runtime,
            "get_session",
            new_callable=AsyncMock,
            return_value={"agent_urn": principal.urn, "tenant_id": principal.tenant_id, "on_behalf_of": principal.on_behalf_of},
        ),
        patch.object(sessions, "_authorize_agent_session", new_callable=AsyncMock),
        patch.object(sessions, "enforce_spend", side_effect=fake_enforce),
        patch.object(sessions.agent_runtime, "replay_session", side_effect=fake_replay),
        patch.object(sessions, "record_response_tokens", side_effect=fake_record),
    ):
        body = asyncio.run(sessions.replay_agent_session("s1", principal))

    assert body["tokens"] == {"input": 12, "output": 8}
    assert events_order == ["enforce_spend", "replay_session", "record:20"]
