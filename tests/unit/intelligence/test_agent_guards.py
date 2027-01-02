"""Agent chain depth, tool input, token accounting, eval probes and plugin tenancy."""

from __future__ import annotations

import asyncio
import os
import sys
from datetime import datetime, timedelta, timezone
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock

import pytest

for _key, _value in {
    "HOLON_TENANT_ID": "acme",
    "HOLON_WORKSPACE_ID": "main",
    "HOLON_JWT_SECRET": "unit-test-secret-that-is-long-enough",
    "HOLON_DB_URL": "postgresql://unused",
    "HOLON_KAFKA_BOOTSTRAP": "unused:9092",
    "HOLON_KNOWLEDGE_URL": "http://knowledge:8000",
    "HOLON_QDRANT_URL": "http://qdrant:6333",
    "HOLON_SPICEDB_URL": "http://spicedb:8443",
    "HOLON_SPICEDB_PRESHARED_KEY": "unit",
    "HOLON_OPA_URL": "http://opa:8181",
    "HOLON_S3_ENDPOINT": "http://minio:9000",
    "AWS_ACCESS_KEY_ID": "holon",
    "AWS_SECRET_ACCESS_KEY": "holon",
    "AWS_REGION": "us-east-1",
}.items():
    os.environ.setdefault(_key, _value)

# Heavy optional deps imported by the routers package; none are exercised here.
for _name in ("anthropic", "joblib", "qdrant_client", "qdrant_client.models", "qdrant_client.http",
              "qdrant_client.http.models", "voyageai", "sentence_transformers"):
    sys.modules.setdefault(_name, MagicMock())

REPO = Path(__file__).resolve().parents[3]
sys.path.insert(0, str(REPO / "libs"))
sys.path.insert(0, str(REPO / "services" / "intelligence"))

from pydantic import ValidationError  # noqa: E402

from holon_common import Principal, decode_token  # noqa: E402

from app import agent_runtime, deps, tool_plugin_registry  # noqa: E402
from app.routers import sessions  # noqa: E402

_USER = Principal(urn="hl:acme:global:user:jdoe", type="user", tenant_id="acme", display_name="J")


def test_causation_depth_is_bounded() -> None:
    with pytest.raises(ValidationError):
        sessions.CreateSessionRequest(chain_trigger=True, causation_depth=-1000000)
    with pytest.raises(ValidationError):
        sessions.CreateSessionRequest(causation_depth=11)
    assert sessions.CreateSessionRequest(causation_depth=10).causation_depth == 10
    with pytest.raises(ValueError, match="negative"):
        asyncio.run(agent_runtime.create_session(
            MagicMock(), tenant_id="acme", agent_urn=_USER.urn, on_behalf_of=None, causation_depth=-1,
        ))


def test_turn_message_is_bounded() -> None:
    with pytest.raises(ValidationError):
        sessions.TurnRequest(message="x" * (sessions.MAX_TURN_MESSAGE_CHARS + 1))
    assert sessions.TurnRequest(message="hi").message == "hi"


def test_instance_id_must_be_an_integer() -> None:
    assert agent_runtime._integer_instance_id(12) == 12
    assert agent_runtime._integer_instance_id("12") == 12
    for bad in ("../../../../holon/approvals/12/approve?x=", "1/../2", "١٢", True, None, 1.5, -1.0):
        assert agent_runtime._integer_instance_id(bad) is None
    http = SimpleNamespace(post=AsyncMock())
    action = {"kind": "knowledge_action", "name": "Customer.putOnCreditHold", "target_object_type": "Customer"}
    result = asyncio.run(agent_runtime._invoke_tool(
        http, "http://k", {}, action, {"instance_id": "../../holon/approvals/12/approve?x=", "reason": "r"}
    ))
    assert result["status_code"] == 400
    http.post.assert_not_awaited()


def _session(**overrides) -> dict:
    session = {
        "urn": "hl:acme:global:agent-session:s1",
        "tenant_id": "acme",
        "agent_urn": _USER.urn,
        "status": "running",
        "expires_at": datetime.now(timezone.utc) + timedelta(minutes=5),
        "budget": {"max_iterations": 10, "max_tool_calls": 5, "max_tokens": 1},
        "consumed": {"iterations": 0, "tool_calls": 0, "tokens": 400},
        "chain_trigger": False,
        "allowed_tools": None,
    }
    session.update(overrides)
    return session


def test_aborted_turn_reports_the_tokens_it_spent(monkeypatch) -> None:
    monkeypatch.setattr(agent_runtime, "get_session", AsyncMock(return_value=_session()))
    monkeypatch.setattr(agent_runtime, "get_transcript", AsyncMock(return_value=[]))
    monkeypatch.setattr(agent_runtime, "_record_turn", AsyncMock())
    monkeypatch.setattr(agent_runtime, "_finish_session", AsyncMock())
    monkeypatch.setattr(agent_runtime, "_list_tools", AsyncMock(return_value=([], {})))
    llm = SimpleNamespace(complete=AsyncMock(return_value=SimpleNamespace(
        input_tokens=90_000, output_tokens=10, content_blocks=[], text="",
    )))
    pool = SimpleNamespace(
        fetchrow=AsyncMock(return_value={"consumed": {"iterations": 0, "tool_calls": 0, "tokens": 400},
                                         "turn_started_at": datetime.now(timezone.utc)}),
        execute=AsyncMock(),
    )
    usage: dict = {}
    with pytest.raises(ValueError, match="max_tokens"):
        asyncio.run(agent_runtime.run_turn(
            pool, session_urn="s1", user_message="x", knowledge_url="http://k",
            authorization="Bearer t", llm=llm, usage=usage,
        ))
    assert usage["tokens"] == 90_010


def test_turn_route_charges_tokens_even_when_the_turn_fails(monkeypatch) -> None:
    async def failing_turn(*_args, usage, **_kwargs):
        usage["tokens"] = 1234
        raise ValueError("exceeded max_tokens")

    recorded: list[int] = []

    async def record(_principal, tokens):
        recorded.append(tokens)

    monkeypatch.setattr(sessions, "require_intelligence_enabled", lambda: None)
    monkeypatch.setattr(sessions, "require_own_session", lambda *_a: None)
    monkeypatch.setattr(sessions, "_authorize_agent_session", AsyncMock())
    monkeypatch.setattr(sessions, "enforce_spend", AsyncMock())
    monkeypatch.setattr(sessions, "record_turn_tokens", record)
    monkeypatch.setattr(sessions.agent_runtime, "get_session", AsyncMock(return_value=_session()))
    monkeypatch.setattr(sessions.agent_runtime, "run_turn", failing_turn)
    request = SimpleNamespace(headers={"authorization": "Bearer t"})
    with pytest.raises(Exception, match="max_tokens"):
        asyncio.run(sessions.run_agent_turn("s1", sessions.TurnRequest(message="x"), request, _USER))
    assert recorded == [1234]


def test_eval_probes_need_opt_in_and_the_process_tenant(monkeypatch) -> None:
    monkeypatch.delenv(deps.EVAL_PROBES_ENV, raising=False)
    monkeypatch.delenv("HOLON_ENV", raising=False)
    assert deps.eval_probes_enabled(_USER) is False
    monkeypatch.setenv(deps.EVAL_PROBES_ENV, "true")
    assert deps.eval_probes_enabled(_USER) is True
    other = Principal(urn="hl:beta:global:user:x", type="user", tenant_id="beta", display_name="X")
    assert deps.eval_probes_enabled(other) is False
    monkeypatch.setenv("HOLON_ENV", "production")
    assert deps.eval_probes_enabled(_USER) is False


def test_probe_token_is_an_agent_acting_for_the_caller() -> None:
    principal = decode_token(deps.security_probe_agent_token(_USER), deps.JWT_SECRET, secrets=deps.JWT_SECRETS)
    assert principal.type == "agent"
    assert principal.on_behalf_of == _USER.urn
    assert not hasattr(deps, "security_probe_tokens")


def test_tool_plugin_register_is_off_unless_enabled(monkeypatch) -> None:
    monkeypatch.delenv("HOLON_ENV", raising=False)
    monkeypatch.delenv("HOLON_ALLOW_TOOL_PLUGIN_REGISTER", raising=False)
    assert deps.allow_tool_plugin_register() is False
    monkeypatch.setenv("HOLON_ALLOW_TOOL_PLUGIN_REGISTER", "true")
    assert deps.allow_tool_plugin_register() is True


def test_tool_plugins_are_read_and_written_per_tenant() -> None:
    row = {"name": "weather", "tenant_id": "acme", "manifest": '{"tool_name": "weather"}'}
    pool = SimpleNamespace(fetch=AsyncMock(return_value=[row]), fetchrow=AsyncMock(return_value=row),
                           execute=AsyncMock())
    listed = asyncio.run(tool_plugin_registry.list_active_tool_plugins(pool, "acme"))
    assert listed[0]["manifest"] == {"tool_name": "weather"}
    assert pool.fetch.await_args.args[1] == "acme"
    asyncio.run(tool_plugin_registry.set_tool_plugin_status(pool, "beta", "weather", "disabled"))
    assert pool.execute.await_args.args[1:3] == ("beta", "weather")
    assert "tenant_id = $1" in pool.fetchrow.await_args.args[0]
    assert pool.fetchrow.await_args.args[1] == "beta"
    pool.fetchrow = AsyncMock(return_value=None)
    assert asyncio.run(tool_plugin_registry.get_tool_plugin_registration(pool, "beta", "weather")) is None
    asyncio.run(tool_plugin_registry.claim_legacy_tool_plugins(pool, "acme"))
    assert "tenant_id IS NULL" in pool.execute.await_args.args[0]


def test_list_tools_only_exposes_the_session_tenant_plugins(monkeypatch) -> None:
    seen: list[str] = []

    async def active(_pool, tenant_id):
        seen.append(tenant_id)
        return []

    monkeypatch.setattr(tool_plugin_registry, "list_active_tool_plugins", active)
    response = SimpleNamespace(raise_for_status=lambda: None, json=lambda: [])
    http = SimpleNamespace(get=AsyncMock(return_value=response))
    asyncio.run(agent_runtime.list_tools(MagicMock(), http, "http://k", {}, tenant_id="beta"))
    assert seen == ["beta"]


def test_the_session_completed_event_carries_the_countries_abac_checks() -> None:
    session = {
        "urn": "hl:acme:global:agent_session:s1",
        "tenant_id": "acme",
        "agent_urn": "hl:acme:global:agent:ingest-bot",
        "on_behalf_of": "hl:acme:global:user:jdoe",
        "country": "DE",
        "on_behalf_of_country": "FR",
        "chain_trigger": True,
    }
    event = agent_runtime._session_completed_event(session, status="completed", consumed={"tool_calls": 0})
    assert event.payload["country"] == "DE"
    assert event.payload["on_behalf_of_country"] == "FR"
