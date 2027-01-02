"""Regression tests for Auth, Secrets, SSRF blocklist, and ABAC delegation fixes."""

from __future__ import annotations

import asyncio
import sys
import time
from pathlib import Path
from unittest.mock import MagicMock, patch

import jwt
import pytest

REPO = Path(__file__).resolve().parents[3]
sys.path.insert(0, str(REPO / "libs"))

from holon_common import auth, authz, secrets  # noqa: E402
from holon_common.connector_safety import (  # noqa: E402
    ConnectorSafetyError,
    _blocked_hosts,
    assert_connector_secret_ref,
)
from holon_common.errors import HolonError  # noqa: E402

_SECRET = "s" * 40


def test_vault_ref_rejects_encoded_traversal_query_and_data_segment() -> None:
    assert_connector_secret_ref("vault:connectors/acme/db/creds#password", tenant_id="acme")
    for bad in (
        "vault:connectors/acme/%2e%2e/other/secret#password",
        "vault:connectors/acme/db?version=1#password",
        "vault:connectors/acme/data/db#password",
        "vault:connectors/acme/db\\foo#password",
    ):
        with pytest.raises(ConnectorSafetyError):
            assert_connector_secret_ref(bad, tenant_id="acme")


def test_k8s_ref_enforces_configured_namespace(monkeypatch) -> None:
    monkeypatch.setenv("HOLON_K8S_SECRET_NAMESPACE", "holon-prod")
    assert_connector_secret_ref("k8s:holon-prod/holon-connector-acme/pw", tenant_id="acme")
    with pytest.raises(ConnectorSafetyError, match="holon-prod"):
        assert_connector_secret_ref("k8s:kube-system/holon-connector-acme/pw", tenant_id="acme")


def test_vault_provider_encodes_segments_and_forces_kv2_mount(monkeypatch) -> None:
    monkeypatch.setenv("VAULT_ADDR", "https://vault.example.com")
    monkeypatch.setenv("VAULT_TOKEN", "tok")
    seen_urls: list[str] = []

    class _Resp:
        def raise_for_status(self):
            return None

        def json(self):
            return {"data": {"data": {"pw": "ok"}}}

    def _fake_get(url: str, **_kw):
        seen_urls.append(url)
        return _Resp()

    with patch("httpx.get", side_effect=_fake_get):
        assert secrets.VaultSecretProvider().get("vault:connectors/acme/db#pw") == "ok"
        assert secrets.VaultSecretProvider().get("vault:connectors/data/acme/db#pw") == "ok"
    assert seen_urls[0] == "https://vault.example.com/v1/connectors/data/acme/db"
    assert seen_urls[1] == "https://vault.example.com/v1/connectors/data/acme/db"

    with pytest.raises(ValueError):
        secrets.VaultSecretProvider().get("vault:connectors/acme/%2e%2e/other#pw")
    with pytest.raises(ValueError):
        secrets.VaultSecretProvider().get("vault:connectors/acme/db?version=1#pw")


def test_k8s_provider_rejects_path_traversal(tmp_path: Path, monkeypatch) -> None:
    monkeypatch.setattr(secrets, "_K8S_MOUNT_ROOT", tmp_path)
    with pytest.raises(ValueError):
        secrets.KubernetesSecretProvider().get("k8s:ns/../etc/passwd")


def test_decode_token_requires_claims_and_sub_consistency(monkeypatch) -> None:
    monkeypatch.delenv("HOLON_JWT_ALG", raising=False)
    now = int(time.time())
    missing_jti = jwt.encode(
        {
            "sub": "hl:acme:global:user:alice",
            "type": "user",
            "tenant_id": "acme",
            "display_name": "Alice",
            "iat": now,
            "exp": now + 60,
        },
        _SECRET,
        algorithm="HS256",
    )
    with pytest.raises(HolonError, match="missing"):
        auth.decode_token(missing_jti, _SECRET)

    tenant_mismatch = jwt.encode(
        {
            "sub": "hl:acme:global:service-account:bot",
            "type": "service_account",
            "tenant_id": "victim",
            "display_name": "Bot",
            "jti": "j1",
            "iat": now,
            "exp": now + 60,
        },
        _SECRET,
        algorithm="HS256",
    )
    with pytest.raises(HolonError, match="tenant_id"):
        auth.decode_token(tenant_mismatch, _SECRET)

    type_mismatch = jwt.encode(
        {
            "sub": "hl:acme:global:user:bot",
            "type": "service_account",
            "tenant_id": "acme",
            "display_name": "Bot",
            "jti": "j2",
            "iat": now,
            "exp": now + 60,
        },
        _SECRET,
        algorithm="HS256",
    )
    with pytest.raises(HolonError, match="type"):
        auth.decode_token(type_mismatch, _SECRET)


def test_service_kid_policy_rejects_user_urn(monkeypatch) -> None:
    monkeypatch.setenv("HOLON_JWT_SERVICE_KIDS", '{"svc-1":["bot"]}')
    with pytest.raises(HolonError) as exc:
        auth._enforce_service_kid_policy(
            "svc-1",
            {"sub": "hl:acme:global:user:bot", "type": "service_account"},
        )
    assert exc.value.status_code == 401


def test_abac_checks_mandant_country() -> None:
    client = authz.PermissionClient("http://spicedb", "key", "http://opa")
    seen_countries: list[str | None] = []

    async def _opa_allow(country, _resource):
        seen_countries.append(country)
        return country == "FR"

    client._opa_allow = _opa_allow  # type: ignore[method-assign]
    agent = auth.Principal(
        urn="hl:acme:global:agent:ingest-bot",
        type="agent",
        tenant_id="acme",
        display_name="Bot",
        on_behalf_of="hl:acme:global:user:us-user",
        country="FR",
        on_behalf_of_country="US",
    )
    assert asyncio.run(client.check_abac(agent, {"classification": "confidential"})) is False
    assert seen_countries == ["FR", "US"]
    asyncio.run(client.aclose())


def test_blocked_hosts_parses_multiple_kafka_brokers_and_vault(monkeypatch) -> None:
    monkeypatch.setenv("HOLON_KAFKA_BOOTSTRAP", "broker-1.internal.svc:9092, broker-2.svc:9093")
    monkeypatch.setenv("VAULT_ADDR", "https://vault.prod.svc:8200")
    monkeypatch.setenv("HOLON_DB_URL", "postgresql://user:pass@pg-primary.svc:5432/db")
    blocked = _blocked_hosts()
    assert "broker-1.internal.svc" in blocked
    assert "broker-2.svc" in blocked
    assert "vault.prod.svc" in blocked
    assert "vault" in blocked
    assert "pg-primary.svc" in blocked


def test_an_allowed_platform_host_is_reachable_only_outside_production(monkeypatch) -> None:
    monkeypatch.setenv("HOLON_DB_URL", "postgresql://u:p@postgres:5432/holon")
    monkeypatch.setenv("HOLON_CONNECTOR_ALLOWED_HOSTS", "postgres,spicedb")
    monkeypatch.delenv("HOLON_ENV", raising=False)
    blocked = _blocked_hosts()
    assert "postgres" not in blocked
    assert "spicedb" in blocked
    monkeypatch.setenv("HOLON_ENV", "production")
    assert "postgres" in _blocked_hosts()


def test_principal_dependency_blocks_disabled_mandant_and_tenant() -> None:
    auth.reset_revocation_state()
    dep = auth.make_principal_dependency(_SECRET)
    agent = auth.Principal(
        urn="hl:acme:global:agent:ingest-bot",
        type="agent",
        tenant_id="acme",
        display_name="Bot",
        on_behalf_of="hl:acme:global:user:alice",
    )
    token = auth.issue_token(agent, _SECRET)
    req = MagicMock()
    req.headers = {"authorization": f"Bearer {token}"}
    req.cookies = {}

    auth.mark_principal_disabled("hl:acme:global:user:alice")
    with pytest.raises(HolonError, match="mandant"):
        asyncio.run(dep(req))

    auth.mark_principal_enabled("hl:acme:global:user:alice")
    auth.mark_tenant_disabled("acme")
    with pytest.raises(HolonError, match="tenant"):
        asyncio.run(dep(req))
    auth.reset_revocation_state()
