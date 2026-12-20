"""Tests for Auth Tenant And Jwt."""

from __future__ import annotations

import json
import sys
from pathlib import Path

import pytest

REPO = Path(__file__).resolve().parents[3]
sys.path.insert(0, str(REPO / "libs"))

from holon_common.auth import (  # noqa: E402
    Principal,
    decode_token,
    issue_token,
    jwt_algorithm,
    load_jwt_secrets,
    load_jwt_verify_keys,
    require_tenant_match,
    require_urn_tenant_match,
)
from holon_common.errors import HolonError  # noqa: E402


def test_require_tenant_match_denies_cross_tenant() -> None:
    p = Principal(urn="hl:a:global:user:x", type="user", tenant_id="a", display_name="X")
    with pytest.raises(HolonError) as exc:
        require_tenant_match(p, "b")
    assert exc.value.status_code == 403
    assert exc.value.error_name == "TenantMismatch"


def test_require_urn_tenant_match() -> None:
    p = Principal(urn="hl:a:global:user:x", type="user", tenant_id="a", display_name="X")
    require_urn_tenant_match(p, "hl:a:main:object-type:Customer")
    with pytest.raises(HolonError):
        require_urn_tenant_match(p, "hl:b:main:object-type:Customer")


def test_jwt_kid_rotation(monkeypatch) -> None:
    monkeypatch.delenv("HOLON_ENV", raising=False)
    monkeypatch.delenv("HOLON_JWT_ALG", raising=False)
    monkeypatch.setenv("HOLON_JWT_SECRETS", "old:secret-old,new:secret-new")
    monkeypatch.setenv("HOLON_JWT_ACTIVE_KID", "new")
    secrets, active = load_jwt_secrets()
    assert active == "new"
    p = Principal(urn="hl:acme:global:user:jdoe", type="user", tenant_id="acme", display_name="Jane")
    token = issue_token(p, secrets[active], kid=active, secrets=secrets, allow_user=True)
    decoded = decode_token(token, secrets[active], secrets=secrets)
    assert decoded.urn == p.urn
    old_token = issue_token(p, secrets["old"], kid="old", secrets=secrets, allow_user=True)
    assert decode_token(old_token, "unused", secrets=secrets).urn == p.urn


def _rsa_pem_pair() -> tuple[str, str]:
    from cryptography.hazmat.primitives import serialization
    from cryptography.hazmat.primitives.asymmetric import rsa

    key = rsa.generate_private_key(public_exponent=65537, key_size=2048)
    private_pem = key.private_bytes(
        encoding=serialization.Encoding.PEM,
        format=serialization.PrivateFormat.PKCS8,
        encryption_algorithm=serialization.NoEncryption(),
    ).decode()
    public_pem = key.public_key().public_bytes(
        encoding=serialization.Encoding.PEM,
        format=serialization.PublicFormat.SubjectPublicKeyInfo,
    ).decode()
    return private_pem, public_pem


def test_jwt_rs256_roundtrip(monkeypatch) -> None:
    monkeypatch.delenv("HOLON_ENV", raising=False)
    private_pem, public_pem = _rsa_pem_pair()
    monkeypatch.setenv("HOLON_JWT_ALG", "RS256")
    monkeypatch.setenv("HOLON_JWT_PRIVATE_KEYS", json.dumps({"k1": private_pem}))
    monkeypatch.setenv("HOLON_JWT_PUBLIC_KEYS", json.dumps({"k1": public_pem}))
    monkeypatch.setenv("HOLON_JWT_ACTIVE_KID", "k1")
    secrets, active = load_jwt_secrets()
    verify = load_jwt_verify_keys()
    assert active == "k1"
    assert "k1" in verify
    p = Principal(urn="hl:acme:global:user:jdoe", type="user", tenant_id="acme", display_name="Jane")
    token = issue_token(p, secrets[active], kid=active, secrets=secrets, allow_user=True)
    decoded = decode_token(token, "unused")
    assert decoded.urn == p.urn
    assert jwt_algorithm() == "RS256"


def test_jwt_rs256_rejects_unknown_kid(monkeypatch) -> None:
    monkeypatch.delenv("HOLON_ENV", raising=False)
    private_pem, public_pem = _rsa_pem_pair()
    monkeypatch.setenv("HOLON_JWT_ALG", "RS256")
    monkeypatch.setenv("HOLON_JWT_PRIVATE_KEYS", json.dumps({"k1": private_pem}))
    monkeypatch.setenv("HOLON_JWT_PUBLIC_KEYS", json.dumps({"k1": public_pem}))
    secrets, _ = load_jwt_secrets()
    p = Principal(urn="hl:acme:global:service-account:bot", type="service_account", tenant_id="acme", display_name="Bot")
    token = issue_token(p, secrets["k1"], kid="k1", secrets=secrets)
    monkeypatch.setenv("HOLON_JWT_PUBLIC_KEYS", json.dumps({"other": public_pem}))
    with pytest.raises(HolonError) as exc:
        decode_token(token, "unused")
    assert exc.value.status_code == 401
    assert exc.value.error_name == "UnknownJwtKid"


def test_issue_token_refuses_user_without_allow_user(monkeypatch) -> None:
    monkeypatch.delenv("HOLON_ALLOW_LOCAL_USER_MINT", raising=False)
    monkeypatch.delenv("HOLON_ENV", raising=False)
    monkeypatch.delenv("HOLON_MINTABLE_PRINCIPAL_URNS", raising=False)
    p = Principal(urn="hl:a:global:user:x", type="user", tenant_id="a", display_name="X")
    with pytest.raises(ValueError, match="refusing to mint a user JWT"):
        issue_token(p, "secret")
    sa = Principal(urn="hl:a:global:service-account:bot", type="service_account", tenant_id="a", display_name="Bot")
    assert issue_token(sa, "secret")


def test_mint_allowlist_allows_local_name(monkeypatch) -> None:
    monkeypatch.delenv("HOLON_ENV", raising=False)
    monkeypatch.setenv("HOLON_MINTABLE_PRINCIPAL_URNS", "connectivity-pipeline-runner")
    sa = Principal(
        urn="hl:acme:global:service-account:connectivity-pipeline-runner",
        type="service_account",
        tenant_id="acme",
        display_name="Runner",
    )
    assert issue_token(sa, "secret")


def test_mint_allowlist_refuses_other_sa(monkeypatch) -> None:
    monkeypatch.delenv("HOLON_ENV", raising=False)
    monkeypatch.setenv("HOLON_MINTABLE_PRINCIPAL_URNS", "connectivity-pipeline-runner")
    sa = Principal(
        urn="hl:acme:global:service-account:other-bot",
        type="service_account",
        tenant_id="acme",
        display_name="Other",
    )
    with pytest.raises(ValueError, match="not in HOLON_MINTABLE_PRINCIPAL_URNS"):
        issue_token(sa, "secret")


def test_production_requires_mint_allowlist_for_sa(monkeypatch) -> None:
    monkeypatch.setenv("HOLON_ENV", "production")
    monkeypatch.delenv("HOLON_MINTABLE_PRINCIPAL_URNS", raising=False)
    sa = Principal(
        urn="hl:acme:global:service-account:bot",
        type="service_account",
        tenant_id="acme",
        display_name="Bot",
    )
    with pytest.raises(ValueError, match="HOLON_MINTABLE_PRINCIPAL_URNS"):
        issue_token(sa, "secret")


def test_production_refuses_allow_user_without_flag(monkeypatch) -> None:
    monkeypatch.setenv("HOLON_ENV", "production")
    monkeypatch.delenv("HOLON_ALLOW_USER_JWT_MINT", raising=False)
    monkeypatch.delenv("HOLON_ALLOW_LOCAL_USER_MINT", raising=False)
    p = Principal(urn="hl:a:global:user:x", type="user", tenant_id="a", display_name="X")
    with pytest.raises(ValueError, match="HOLON_ALLOW_USER_JWT_MINT"):
        issue_token(p, "secret", allow_user=True)


def test_identity_issuer_can_mint_any_authenticated_sa(monkeypatch) -> None:
    """Identity sets HOLON_ALLOW_USER_JWT_MINT and may mint SA/agent after /token auth."""
    monkeypatch.setenv("HOLON_ENV", "production")
    monkeypatch.setenv("HOLON_ALLOW_USER_JWT_MINT", "true")
    monkeypatch.setenv("HOLON_MINTABLE_PRINCIPAL_URNS", "")
    sa = Principal(
        urn="hl:acme:global:agent:ingest-bot",
        type="agent",
        tenant_id="acme",
        display_name="Bot",
    )
    assert issue_token(sa, "secret")


@pytest.fixture(autouse=True)
def _reset_revocation_denylists() -> None:
    from holon_common.auth import reset_revocation_state

    reset_revocation_state()
    yield
    reset_revocation_state()


def test_issue_token_stamps_jti(monkeypatch) -> None:
    monkeypatch.delenv("HOLON_ENV", raising=False)
    monkeypatch.delenv("HOLON_JWT_ALG", raising=False)
    p = Principal(urn="hl:a:global:user:x", type="user", tenant_id="a", display_name="X")
    token = issue_token(p, "secret", allow_user=True)
    decoded = decode_token(token, "secret")
    assert decoded.jti
    other = decode_token(issue_token(p, "secret", allow_user=True), "secret")
    assert other.jti != decoded.jti


def test_revoked_jti_is_rejected_by_principal_dependency(monkeypatch) -> None:
    monkeypatch.delenv("HOLON_ENV", raising=False)
    monkeypatch.delenv("HOLON_JWT_ALG", raising=False)
    import asyncio

    from holon_common.auth import make_principal_dependency, mark_jti_revoked

    p = Principal(urn="hl:a:global:user:x", type="user", tenant_id="a", display_name="X")
    token = issue_token(p, "secret", allow_user=True)
    session = decode_token(token, "secret")
    mark_jti_revoked(session.jti or "")
    dep = make_principal_dependency("secret")

    class _Request:
        headers = {"authorization": f"Bearer {token}"}
        cookies: dict = {}

    with pytest.raises(HolonError) as exc:
        asyncio.run(dep(_Request()))
    assert exc.value.status_code == 401
    assert exc.value.error_name == "TokenRevoked"


def test_disabled_principal_is_rejected_by_principal_dependency(monkeypatch) -> None:
    monkeypatch.delenv("HOLON_ENV", raising=False)
    monkeypatch.delenv("HOLON_JWT_ALG", raising=False)
    import asyncio

    from holon_common.auth import make_principal_dependency, mark_principal_disabled

    p = Principal(urn="hl:a:global:user:x", type="user", tenant_id="a", display_name="X")
    token = issue_token(p, "secret", allow_user=True)
    mark_principal_disabled(p.urn)
    dep = make_principal_dependency("secret")

    class _Request:
        headers = {"authorization": f"Bearer {token}"}
        cookies: dict = {}

    with pytest.raises(HolonError) as exc:
        asyncio.run(dep(_Request()))
    assert exc.value.status_code == 401
    assert exc.value.error_name == "PrincipalDisabled"


@pytest.fixture(autouse=True)
def _reset_verify_key_cache() -> None:
    from holon_common.auth import reset_jwt_verify_key_cache

    reset_jwt_verify_key_cache()
    yield
    reset_jwt_verify_key_cache()


def _rs256_env(monkeypatch, keys: dict[str, tuple[str, str]]) -> None:
    monkeypatch.delenv("HOLON_ENV", raising=False)
    monkeypatch.delenv("HOLON_JWT_SERVICE_KIDS", raising=False)
    monkeypatch.setenv("HOLON_JWT_ALG", "RS256")
    monkeypatch.setenv("HOLON_JWT_PRIVATE_KEYS", json.dumps({kid: pair[0] for kid, pair in keys.items()}))
    monkeypatch.setenv("HOLON_JWT_PUBLIC_KEYS", json.dumps({kid: pair[1] for kid, pair in keys.items()}))


def test_rs256_verify_keys_are_resolved_once(monkeypatch) -> None:
    from holon_common import auth

    pair = _rsa_pem_pair()
    _rs256_env(monkeypatch, {"k1": pair})
    calls = []
    real = auth.load_jwt_verify_keys

    def counting():
        calls.append(1)
        return real()

    monkeypatch.setattr(auth, "load_jwt_verify_keys", counting)
    sa = Principal(urn="hl:acme:global:service-account:bot", type="service_account", tenant_id="acme", display_name="Bot")
    token = issue_token(sa, pair[0], kid="k1", secrets={"k1": pair[0]})
    for _ in range(3):
        assert decode_token(token, "unused").urn == sa.urn
    assert len(calls) == 1


def test_rs256_stale_keys_refresh_in_background_and_survive_failures(monkeypatch) -> None:
    import asyncio

    from holon_common import auth

    pair = _rsa_pem_pair()
    _rs256_env(monkeypatch, {"k1": pair})
    monkeypatch.setenv("HOLON_JWT_VERIFY_KEYS_TTL_SECONDS", "0")
    monkeypatch.setattr(auth, "_VERIFY_KEYS_RETRY_SECONDS", 0.0)
    first = auth.cached_jwt_verify_keys()

    def failing():
        raise RuntimeError("vault down")

    monkeypatch.setattr(auth, "load_jwt_verify_keys", failing)

    async def serve() -> dict:
        keys = auth.cached_jwt_verify_keys()
        await asyncio.sleep(0.05)
        return keys

    assert asyncio.run(serve()) == first
    # Outside an event loop the refresh runs inline; a failure keeps the keys.
    assert auth.cached_jwt_verify_keys() == first

    monkeypatch.setattr(auth, "load_jwt_verify_keys", lambda: {"k2": "new"})
    assert auth.cached_jwt_verify_keys() == {"k2": "new"}


def test_rs256_unresolvable_keys_are_503(monkeypatch) -> None:
    from holon_common import auth

    _rs256_env(monkeypatch, {"k1": _rsa_pem_pair()})

    def failing():
        raise ConnectionError("vault down")

    monkeypatch.setattr(auth, "load_jwt_verify_keys", failing)
    with pytest.raises(HolonError) as exc:
        decode_token("x.y.z", "unused")
    assert exc.value.status_code == 503
    assert exc.value.error_name == "JwtKeysUnavailable"


def test_service_kid_cannot_sign_users_or_other_principals(monkeypatch) -> None:
    identity_pair, service_pair = _rsa_pem_pair(), _rsa_pem_pair()
    _rs256_env(monkeypatch, {"identity": identity_pair, "connectivity": service_pair})
    monkeypatch.setenv("HOLON_JWT_SERVICE_KIDS", json.dumps({"connectivity": ["connectivity-pipeline-runner"]}))
    keys = {"identity": identity_pair[0], "connectivity": service_pair[0]}

    runner = Principal(
        urn="hl:acme:global:service-account:connectivity-pipeline-runner",
        type="service_account",
        tenant_id="acme",
        display_name="Runner",
    )
    token = issue_token(runner, keys["connectivity"], kid="connectivity", secrets=keys)
    assert decode_token(token, "unused").urn == runner.urn

    admin = Principal(urn="hl:acme:global:user:admin", type="user", tenant_id="acme", display_name="Admin")
    forged_user = issue_token(admin, keys["connectivity"], kid="connectivity", secrets=keys, allow_user=True)
    other = Principal(urn="hl:acme:global:service-account:other", type="service_account", tenant_id="acme", display_name="O")
    forged_sa = issue_token(other, keys["connectivity"], kid="connectivity", secrets=keys)
    for forged in (forged_user, forged_sa):
        with pytest.raises(HolonError) as exc:
            decode_token(forged, "unused")
        assert exc.value.status_code == 401
        assert exc.value.error_name == "JwtKidNotAllowed"

    user_token = issue_token(admin, keys["identity"], kid="identity", secrets=keys, allow_user=True)
    assert decode_token(user_token, "unused").urn == admin.urn


def test_service_kid_policy_accepts_comma_lists_and_rejects_non_objects(monkeypatch) -> None:
    from holon_common.auth import jwt_service_kid_policy

    monkeypatch.setenv("HOLON_JWT_SERVICE_KIDS", '{"a": "x, y", "b": null}')
    assert jwt_service_kid_policy() == {"a": {"x", "y"}, "b": set()}
    monkeypatch.setenv("HOLON_JWT_SERVICE_KIDS", "[]")
    with pytest.raises(ValueError):
        jwt_service_kid_policy()
