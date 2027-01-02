"""Tests for Security Posture."""

from __future__ import annotations

import sys
from pathlib import Path

import pytest

REPO = Path(__file__).resolve().parents[3]
sys.path.insert(0, str(REPO / "libs"))

from holon_common.security_posture import (  # noqa: E402
    ProductionSecurityError,
    assert_production_posture,
    is_production,
)


def _clear_posture_env(monkeypatch) -> None:
    for key in (
        "HOLON_ENV",
        "HOLON_JWT_SECRET",
        "HOLON_METRICS_TOKEN",
        "HOLON_CORS_ORIGINS",
        "HOLON_MINTABLE_PRINCIPAL_URNS",
        "HOLON_ALLOW_USER_JWT_MINT",
        "HOLON_ALLOW_LOCAL_USER_MINT",
        "HOLON_SERVING_STORE_REQUIRE_MATERIALIZED",
        "HOLON_INTELLIGENCE_ENABLED",
        "HOLON_INTELLIGENCE_BETA_OPT_IN",
        "HOLON_INTELLIGENCE_SANDBOX_RUNTIME",
        "HOLON_INTELLIGENCE_RPM",
        "HOLON_INTELLIGENCE_DAILY_TOKEN_QUOTA",
        "HOLON_ALLOW_JOBLIB_MODELS",
        "HOLON_ALLOW_TOOL_PLUGIN_REGISTER",
        "HOLON_JWT_ALG",
        "HOLON_JWT_REQUIRE_ASYMMETRIC",
        "HOLON_JWT_PUBLIC_KEYS",
        "HOLON_JWT_PUBLIC_KEY",
        "HOLON_PLUGIN_HOST_URL",
        "HOLON_PLUGIN_HOST_TOKEN",
        "HOLON_JWT_SERVICE_KIDS",
        "HOLON_JWT_PRIVATE_KEYS",
        "HOLON_JWT_PRIVATE_KEY",
        "HOLON_JWT_SECRETS",
        "HOLON_JWT_ACTIVE_KID",
    ):
        monkeypatch.delenv(key, raising=False)


def _base_prod(monkeypatch) -> None:
    _clear_posture_env(monkeypatch)
    monkeypatch.setenv("HOLON_ENV", "production")
    monkeypatch.setenv("HOLON_METRICS_TOKEN", "metrics-secret")
    monkeypatch.setenv("HOLON_CORS_ORIGINS", "https://holon.example.com")


def test_is_production(monkeypatch) -> None:
    _clear_posture_env(monkeypatch)
    assert is_production() is False
    monkeypatch.setenv("HOLON_ENV", "production")
    assert is_production() is True
    monkeypatch.setenv("HOLON_ENV", "prod")
    assert is_production() is True
    monkeypatch.setenv("HOLON_ENV", "dev")
    assert is_production() is False


def test_assert_production_posture_noop_outside_prod(monkeypatch) -> None:
    _clear_posture_env(monkeypatch)
    monkeypatch.setenv("HOLON_ENV", "dev")
    assert_production_posture(service_name="connectivity-platform")


def test_assert_production_posture_passes_identity(monkeypatch) -> None:
    _base_prod(monkeypatch)
    monkeypatch.setenv("HOLON_MINTABLE_PRINCIPAL_URNS", "")
    monkeypatch.setenv("HOLON_ALLOW_USER_JWT_MINT", "true")
    assert_production_posture(service_name="identity-platform")


def test_assert_production_posture_rejects_user_mint_on_non_identity(monkeypatch) -> None:
    _base_prod(monkeypatch)
    monkeypatch.setenv("HOLON_MINTABLE_PRINCIPAL_URNS", "ingest-bot")
    monkeypatch.setenv("HOLON_ALLOW_USER_JWT_MINT", "true")
    with pytest.raises(ProductionSecurityError, match="HOLON_ALLOW_USER_JWT_MINT"):
        assert_production_posture(service_name="intelligence-platform")


def test_assert_production_posture_knowledge_requires_materialized(monkeypatch) -> None:
    _base_prod(monkeypatch)
    monkeypatch.setenv("HOLON_MINTABLE_PRINCIPAL_URNS", "knowledge-model-caller")
    monkeypatch.setenv("HOLON_SERVING_STORE_REQUIRE_MATERIALIZED", "false")
    with pytest.raises(ProductionSecurityError, match="HOLON_SERVING_STORE_REQUIRE_MATERIALIZED"):
        assert_production_posture(service_name="knowledge-platform")


def test_assert_production_posture_knowledge_requires_the_plugin_host(monkeypatch) -> None:
    _base_prod(monkeypatch)
    monkeypatch.setenv("HOLON_MINTABLE_PRINCIPAL_URNS", "knowledge-model-caller")
    monkeypatch.setenv("HOLON_SERVING_STORE_REQUIRE_MATERIALIZED", "true")
    with pytest.raises(ProductionSecurityError, match="HOLON_PLUGIN_HOST_URL.*HOLON_PLUGIN_HOST_TOKEN"):
        assert_production_posture(service_name="knowledge-platform")
    monkeypatch.setenv("HOLON_PLUGIN_HOST_URL", "http://holon-knowledge-plugins:8000")
    monkeypatch.setenv("HOLON_PLUGIN_HOST_TOKEN", "host-token")
    assert_production_posture(service_name="knowledge-platform")


def test_assert_production_posture_rejects_enabled_intelligence_without_beta_opt_in(
    monkeypatch,
) -> None:
    _base_prod(monkeypatch)
    monkeypatch.setenv("HOLON_MINTABLE_PRINCIPAL_URNS", "intelligence-indexer")
    monkeypatch.setenv("HOLON_INTELLIGENCE_ENABLED", "true")
    with pytest.raises(ProductionSecurityError, match="HOLON_INTELLIGENCE_BETA_OPT_IN"):
        assert_production_posture(service_name="intelligence-platform")


def test_assert_production_posture_rejects_beta_without_sandbox(monkeypatch) -> None:
    _base_prod(monkeypatch)
    monkeypatch.setenv("HOLON_MINTABLE_PRINCIPAL_URNS", "intelligence-indexer")
    monkeypatch.setenv("HOLON_INTELLIGENCE_ENABLED", "true")
    monkeypatch.setenv("HOLON_INTELLIGENCE_BETA_OPT_IN", "true")
    monkeypatch.setenv("HOLON_INTELLIGENCE_RPM", "30")
    monkeypatch.setenv("HOLON_INTELLIGENCE_DAILY_TOKEN_QUOTA", "200000")
    with pytest.raises(ProductionSecurityError, match="HOLON_INTELLIGENCE_SANDBOX_RUNTIME"):
        assert_production_posture(service_name="intelligence-platform")


def test_assert_production_posture_rejects_beta_with_unlimited_spend(monkeypatch) -> None:
    _base_prod(monkeypatch)
    monkeypatch.setenv("HOLON_MINTABLE_PRINCIPAL_URNS", "intelligence-indexer")
    monkeypatch.setenv("HOLON_INTELLIGENCE_ENABLED", "true")
    monkeypatch.setenv("HOLON_INTELLIGENCE_BETA_OPT_IN", "true")
    monkeypatch.setenv("HOLON_INTELLIGENCE_SANDBOX_RUNTIME", "gvisor")
    monkeypatch.setenv("HOLON_INTELLIGENCE_RPM", "0")
    monkeypatch.setenv("HOLON_INTELLIGENCE_DAILY_TOKEN_QUOTA", "200000")
    with pytest.raises(ProductionSecurityError, match="HOLON_INTELLIGENCE_RPM"):
        assert_production_posture(service_name="intelligence-platform")


def test_assert_production_posture_passes_intelligence_beta_opt_in(monkeypatch) -> None:
    _base_prod(monkeypatch)
    monkeypatch.setenv("HOLON_MINTABLE_PRINCIPAL_URNS", "intelligence-indexer")
    monkeypatch.setenv("HOLON_INTELLIGENCE_ENABLED", "true")
    monkeypatch.setenv("HOLON_INTELLIGENCE_BETA_OPT_IN", "true")
    monkeypatch.setenv("HOLON_INTELLIGENCE_SANDBOX_RUNTIME", "gvisor")
    monkeypatch.setenv("HOLON_INTELLIGENCE_RPM", "30")
    monkeypatch.setenv("HOLON_INTELLIGENCE_DAILY_TOKEN_QUOTA", "200000")
    monkeypatch.setenv("HOLON_TOOL_PLUGIN_ISOLATION", "subprocess")
    assert_production_posture(service_name="intelligence-platform")


def test_assert_production_posture_rejects_inprocess_plugin_isolation(monkeypatch) -> None:
    _base_prod(monkeypatch)
    monkeypatch.setenv("HOLON_MINTABLE_PRINCIPAL_URNS", "intelligence-indexer")
    monkeypatch.setenv("HOLON_INTELLIGENCE_ENABLED", "true")
    monkeypatch.setenv("HOLON_INTELLIGENCE_BETA_OPT_IN", "true")
    monkeypatch.setenv("HOLON_INTELLIGENCE_SANDBOX_RUNTIME", "gvisor")
    monkeypatch.setenv("HOLON_INTELLIGENCE_RPM", "30")
    monkeypatch.setenv("HOLON_INTELLIGENCE_DAILY_TOKEN_QUOTA", "200000")
    monkeypatch.setenv("HOLON_TOOL_PLUGIN_ISOLATION", "inprocess")
    with pytest.raises(ProductionSecurityError, match="HOLON_TOOL_PLUGIN_ISOLATION"):
        assert_production_posture(service_name="intelligence-platform")


def test_assert_production_posture_passes_intelligence_when_disabled(monkeypatch) -> None:
    _base_prod(monkeypatch)
    monkeypatch.setenv("HOLON_MINTABLE_PRINCIPAL_URNS", "intelligence-indexer")
    monkeypatch.setenv("HOLON_INTELLIGENCE_ENABLED", "false")
    assert_production_posture(service_name="intelligence-platform")


def test_assert_production_posture_rejects_joblib_and_tool_plugin_flags(monkeypatch) -> None:
    _base_prod(monkeypatch)
    monkeypatch.setenv("HOLON_MINTABLE_PRINCIPAL_URNS", "intelligence-indexer")
    monkeypatch.setenv("HOLON_INTELLIGENCE_ENABLED", "false")
    monkeypatch.setenv("HOLON_ALLOW_JOBLIB_MODELS", "true")
    with pytest.raises(ProductionSecurityError, match="HOLON_ALLOW_JOBLIB_MODELS"):
        assert_production_posture(service_name="intelligence-platform")
    monkeypatch.setenv("HOLON_ALLOW_JOBLIB_MODELS", "false")
    monkeypatch.setenv("HOLON_ALLOW_TOOL_PLUGIN_REGISTER", "true")
    with pytest.raises(ProductionSecurityError, match="HOLON_ALLOW_TOOL_PLUGIN_REGISTER"):
        assert_production_posture(service_name="intelligence-platform")


def test_assert_production_posture_require_asymmetric(monkeypatch) -> None:
    _base_prod(monkeypatch)
    monkeypatch.setenv("HOLON_MINTABLE_PRINCIPAL_URNS", "")
    monkeypatch.setenv("HOLON_ALLOW_USER_JWT_MINT", "true")
    monkeypatch.setenv("HOLON_JWT_REQUIRE_ASYMMETRIC", "true")
    monkeypatch.setenv("HOLON_JWT_ALG", "HS256")
    with pytest.raises(ProductionSecurityError, match="HOLON_JWT_REQUIRE_ASYMMETRIC"):
        assert_production_posture(service_name="identity-platform")
    monkeypatch.setenv("HOLON_JWT_ALG", "RS256")
    with pytest.raises(ProductionSecurityError, match="HOLON_JWT_PUBLIC_KEYS"):
        assert_production_posture(service_name="identity-platform")
    monkeypatch.setenv("HOLON_JWT_PUBLIC_KEYS", '{"k1":"-----BEGIN PUBLIC KEY-----\\nMIIB\\n-----END PUBLIC KEY-----"}')
    monkeypatch.setenv("HOLON_JWT_PRIVATE_KEYS", '{"identity-1":"pem"}')
    monkeypatch.setenv("HOLON_JWT_SERVICE_KIDS", '{"connectivity-1":["connectivity-pipeline-runner"]}')
    assert_production_posture(service_name="identity-platform")


def _rs256_prod(monkeypatch) -> None:
    _base_prod(monkeypatch)
    monkeypatch.setenv("HOLON_JWT_ALG", "RS256")
    monkeypatch.setenv("HOLON_JWT_REQUIRE_ASYMMETRIC", "true")
    monkeypatch.setenv("HOLON_JWT_PUBLIC_KEYS", '{"identity-1":"pub","connectivity-1":"pub"}')


def test_rs256_production_requires_service_kids(monkeypatch) -> None:
    _rs256_prod(monkeypatch)
    monkeypatch.setenv("HOLON_MINTABLE_PRINCIPAL_URNS", "connectivity-pipeline-runner")
    monkeypatch.setenv("HOLON_JWT_PRIVATE_KEYS", '{"connectivity-1":"pem"}')
    with pytest.raises(ProductionSecurityError, match="HOLON_JWT_SERVICE_KIDS must be set"):
        assert_production_posture(service_name="connectivity-platform")
    monkeypatch.setenv("HOLON_JWT_SERVICE_KIDS", "[1]")
    with pytest.raises(ProductionSecurityError, match="HOLON_JWT_SERVICE_KIDS is invalid"):
        assert_production_posture(service_name="connectivity-platform")


def test_rs256_production_refuses_identity_key_on_a_service(monkeypatch) -> None:
    _rs256_prod(monkeypatch)
    monkeypatch.setenv("HOLON_MINTABLE_PRINCIPAL_URNS", "connectivity-pipeline-runner")
    monkeypatch.setenv("HOLON_JWT_SERVICE_KIDS", '{"connectivity-1":["connectivity-pipeline-runner"]}')
    monkeypatch.setenv("HOLON_JWT_PRIVATE_KEYS", '{"identity-1":"pem","connectivity-1":"pem"}')
    monkeypatch.setenv("HOLON_JWT_ACTIVE_KID", "connectivity-1")
    with pytest.raises(ProductionSecurityError, match="identity-1"):
        assert_production_posture(service_name="connectivity-platform")
    monkeypatch.setenv("HOLON_JWT_PRIVATE_KEYS", '{"connectivity-1":"pem"}')
    assert_production_posture(service_name="connectivity-platform")


def test_rs256_production_identity_key_must_not_be_a_service_kid(monkeypatch) -> None:
    _rs256_prod(monkeypatch)
    monkeypatch.setenv("HOLON_MINTABLE_PRINCIPAL_URNS", "")
    monkeypatch.setenv("HOLON_ALLOW_USER_JWT_MINT", "true")
    monkeypatch.setenv("HOLON_JWT_SERVICE_KIDS", '{"identity-1":["x"]}')
    monkeypatch.setenv("HOLON_JWT_PRIVATE_KEYS", '{"identity-1":"pem"}')
    with pytest.raises(ProductionSecurityError, match="must not be listed"):
        assert_production_posture(service_name="identity-platform")


def test_rs256_production_reports_unloadable_private_keys(monkeypatch) -> None:
    _rs256_prod(monkeypatch)
    monkeypatch.setenv("HOLON_MINTABLE_PRINCIPAL_URNS", "connectivity-pipeline-runner")
    monkeypatch.setenv("HOLON_JWT_SERVICE_KIDS", '{"connectivity-1":["connectivity-pipeline-runner"]}')
    with pytest.raises(ProductionSecurityError, match="could not be loaded"):
        assert_production_posture(service_name="connectivity-platform")


@pytest.mark.parametrize("bad_cors", ["*", "null", "http://holon.example.com", "https://127.0.0.1", "https://[::1]"])
def test_assert_production_posture_rejects_unsafe_cors(monkeypatch, bad_cors: str) -> None:
    _base_prod(monkeypatch)
    monkeypatch.setenv("HOLON_MINTABLE_PRINCIPAL_URNS", "")
    monkeypatch.setenv("HOLON_ALLOW_USER_JWT_MINT", "true")
    monkeypatch.setenv("HOLON_CORS_ORIGINS", bad_cors)
    with pytest.raises(ProductionSecurityError, match="HOLON_CORS_ORIGINS"):
        assert_production_posture(service_name="identity-platform")


def test_assert_production_posture_rejects_short_hs256_secret(monkeypatch) -> None:
    _base_prod(monkeypatch)
    monkeypatch.setenv("HOLON_MINTABLE_PRINCIPAL_URNS", "")
    monkeypatch.setenv("HOLON_ALLOW_USER_JWT_MINT", "true")
    monkeypatch.setenv("HOLON_JWT_SECRET", "too-short")
    with pytest.raises(ProductionSecurityError, match="32 bytes"):
        assert_production_posture(service_name="identity-platform")
