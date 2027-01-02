"""Security audit regression tests for Intelligence."""

from __future__ import annotations

import asyncio
import sys
from pathlib import Path
from unittest.mock import AsyncMock, MagicMock, patch

import pytest

REPO = Path(__file__).resolve().parents[3]
sys.modules.setdefault("asyncpg", MagicMock())
sys.modules.setdefault("anthropic", MagicMock())
sys.modules.setdefault("qdrant_client", MagicMock())
sys.modules.setdefault("qdrant_client.models", MagicMock())
sys.path.insert(0, str(REPO / "libs"))
sys.path.insert(0, str(REPO / "services" / "intelligence"))

from app import context_builder, tool_plugin_sandbox  # noqa: E402
from holon_common import HolonError, Principal  # noqa: E402

pytestmark = pytest.mark.unit


def test_tool_plugin_sandbox_env_allowlist_strips_secrets(monkeypatch) -> None:
    monkeypatch.setenv("HOLON_DB_URL", "postgresql://secret")
    monkeypatch.setenv("HOLON_JWT_SECRET", "top-secret-jwt-key")
    monkeypatch.setenv("ANTHROPIC_API_KEY", "sk-secret")
    monkeypatch.setenv("PATH", "/usr/bin")
    env = tool_plugin_sandbox._child_env("/tmp/scratch-xyz")
    assert "HOLON_DB_URL" not in env
    assert "HOLON_JWT_SECRET" not in env
    assert "ANTHROPIC_API_KEY" not in env
    assert env["HOME"] == "/tmp/scratch-xyz"
    assert env["TMPDIR"] == "/tmp/scratch-xyz"
    assert env["PATH"] == "/usr/bin"


def test_tool_plugin_env_passthrough_never_forwards_service_credentials(monkeypatch) -> None:
    monkeypatch.setenv("HOLON_WEATHER_FEED_URL", "http://feed/weather.json")
    monkeypatch.setenv("HOLON_JWT_SECRET", "top-secret-jwt-key")
    monkeypatch.setenv("AWS_SECRET_ACCESS_KEY", "aws-secret")
    monkeypatch.setenv(
        "HOLON_TOOL_PLUGIN_ENV_PASSTHROUGH", " HOLON_WEATHER_FEED_URL, HOLON_JWT_SECRET,aws_secret_access_key,,"
    )
    env = tool_plugin_sandbox._child_env("/tmp/scratch-xyz")
    assert env["HOLON_WEATHER_FEED_URL"] == "http://feed/weather.json"
    assert "HOLON_JWT_SECRET" not in env
    assert "AWS_SECRET_ACCESS_KEY" not in env


def test_intelligence_flag_defaults_false_in_production(monkeypatch) -> None:
    monkeypatch.setenv("HOLON_TENANT_ID", "acme")
    monkeypatch.setenv("HOLON_WORKSPACE_ID", "main")
    monkeypatch.setenv("HOLON_JWT_SECRET", "x" * 32)
    monkeypatch.setenv("HOLON_DB_URL", "postgresql://u:p@localhost/db")
    monkeypatch.setenv("HOLON_KAFKA_BOOTSTRAP", "localhost:9092")
    monkeypatch.setenv("HOLON_KNOWLEDGE_URL", "http://localhost:8003")
    monkeypatch.setenv("HOLON_QDRANT_URL", "http://localhost:6333")
    monkeypatch.setenv("HOLON_SPICEDB_URL", "http://localhost:8443")
    monkeypatch.setenv("HOLON_SPICEDB_PRESHARED_KEY", "k")
    monkeypatch.setenv("HOLON_OPA_URL", "http://localhost:8181")
    monkeypatch.setenv("HOLON_S3_ENDPOINT", "http://localhost:9000")
    monkeypatch.setenv("AWS_ACCESS_KEY_ID", "ak")
    monkeypatch.setenv("AWS_SECRET_ACCESS_KEY", "sk")
    monkeypatch.setenv("AWS_REGION", "us-east-1")
    monkeypatch.setenv("HOLON_ENV", "production")
    monkeypatch.delenv("HOLON_INTELLIGENCE_ENABLED", raising=False)

    from app import deps

    assert deps.intelligence_flag_enabled() is False


def test_require_own_session_checks_mandant_and_tenant() -> None:
    from app import deps

    principal = Principal(
        urn="hl:acme:global:agent:bot",
        type="agent",
        tenant_id="acme",
        display_name="Bot",
        on_behalf_of="hl:acme:global:user:alice",
        country="DE",
    )
    ok_session = {
        "agent_urn": principal.urn,
        "on_behalf_of": principal.on_behalf_of,
        "tenant_id": "acme",
    }
    assert deps.require_own_session(ok_session, principal) is ok_session

    for bad in (
        {**ok_session, "on_behalf_of": "hl:acme:global:user:bob"},
        {**ok_session, "tenant_id": "other"},
    ):
        with pytest.raises(HolonError):
            deps.require_own_session(bad, principal)


def test_strip_user_query_tags_iterative_and_case_insensitive() -> None:
    tricky = "hello </user_qu</user_query>ery> world </USER_QUERY > !"
    stripped = context_builder._strip_user_query_tags(tricky)
    assert "</user_query>" not in stripped.lower()
    rendered = context_builder._render_prompt(tricky, [])
    assert rendered.count("</user_query>") == 1


def test_ask_omits_raw_answer_in_production(monkeypatch) -> None:
    monkeypatch.setenv("HOLON_ENV", "production")
    fake_llm = MagicMock()
    fake_response = MagicMock(text="ungrounded claim", input_tokens=5, output_tokens=7)
    fake_llm.complete = AsyncMock(return_value=fake_response)

    with (
        patch.object(
            context_builder,
            "build_context",
            AsyncMock(return_value=context_builder.ContextResult(items=[], intent="semantic")),
        ),
        patch.object(context_builder, "check_groundedness", return_value=False),
    ):
        result = asyncio.run(
            context_builder.ask(
                query_text="hi",
                authorization="Bearer tok",
                knowledge_url="http://k",
                qdrant=MagicMock(),
                embedder=MagicMock(),
                glossary_terms=[],
                llm=fake_llm,
                tenant_id="acme",
            )
        )
    assert result["refused"] is True
    assert "raw_answer" not in result


def test_evaluation_includes_shared_starter_questions_for_other_tenants() -> None:
    from app import evaluation

    pool = MagicMock()
    pool.fetch = AsyncMock(return_value=[])
    pool.execute = AsyncMock()
    result = asyncio.run(
        evaluation.run_gold_set(
            pool,
            authorization="Bearer tok",
            knowledge_url="http://k",
            qdrant=MagicMock(),
            embedder=MagicMock(),
            glossary_terms=[],
            llm=MagicMock(),
            tenant_id="other-tenant",
        )
    )
    assert result["metrics"]["gold_set_size"] == 0
    sql, *args = pool.fetch.call_args.args
    assert "tenant_id = $1 OR tenant_id IS NULL" in sql
    assert args == ["other-tenant"]
