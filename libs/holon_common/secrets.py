"""Pluggable secret resolution (ADR 026 / Phase 3).

We ship adapters that read secrets from the deployer's store — we never
operate Vault/KMS for them.

Reference forms:
  env:NAME                  → os.environ[NAME]
  k8s:namespace/name/key    → Kubernetes Secret data key (in-cluster)
  vault:path#key            → HashiCorp Vault KV v2 secret field
  aws:secret-id|json-key    → AWS Secrets Manager (optional JSON key)

Plain env-var names without a scheme still resolve via EnvSecretProvider
for backward compatibility with HOLON_JWT_SECRET etc.
"""

from __future__ import annotations

import base64
import json
import logging
import os
import re
from pathlib import Path
from typing import Optional, Protocol
from urllib.parse import quote

logger = logging.getLogger("holon_common.secrets")
_SAFE_SEG_RE = re.compile(r"^[A-Za-z0-9._-]+$")
_K8S_NS_RE = re.compile(r"^[a-z0-9]([a-z0-9-]{0,61}[a-z0-9])?$")
_K8S_MOUNT_ROOT = Path("/var/run/secrets/holon")


def _validate_segment(seg: str, *, what: str) -> str:
    if not seg or seg in {".", ".."} or not _SAFE_SEG_RE.match(seg):
        raise ValueError(f"invalid {what} segment: {seg!r}")
    return seg


class SecretProvider(Protocol):
    def get(self, ref: str) -> str: ...


class EnvSecretProvider:
    """Default / demo provider — reads process environment."""

    def get(self, ref: str) -> str:
        name = ref.removeprefix("env:")
        value = os.environ.get(name)
        if value is None or value == "":
            raise KeyError(f"secret not found in env: {name}")
        return value


class KubernetesSecretProvider:
    """Read a mounted or API-fetched K8s Secret. Prefer mounted files
    at /var/run/secrets/holon/{name}/{key} when present; fall back to
    the Kubernetes API (requires in-cluster config + RBAC).
    """

    def get(self, ref: str) -> str:
        body = ref.removeprefix("k8s:")
        parts = body.split("/")
        if len(parts) != 3:
            raise ValueError(f"k8s secret ref must be k8s:namespace/name/key, got {ref!r}")
        namespace, name, key = parts
        if not _K8S_NS_RE.match(namespace):
            raise ValueError(f"invalid k8s namespace: {namespace!r}")
        allowed_ns = (os.environ.get("HOLON_K8S_SECRET_NAMESPACE") or "").strip()
        if allowed_ns and namespace != allowed_ns:
            raise ValueError(f"k8s secret namespace must be {allowed_ns!r}")
        _validate_segment(name, what="k8s secret name")
        _validate_segment(key, what="k8s secret key")
        mount_root = _K8S_MOUNT_ROOT.resolve()
        mounted = (mount_root / name / key).resolve()
        if not mounted.is_relative_to(mount_root):
            raise ValueError(f"k8s secret path escapes mount root: {ref!r}")
        if mounted.is_file():
            return mounted.read_text(encoding="utf-8").rstrip("\n")
        # Lazy import — only needed when actually resolving k8s refs.
        try:
            from kubernetes import client, config
        except ImportError as exc:
            raise RuntimeError("kubernetes package required for k8s: secret refs") from exc
        try:
            config.load_incluster_config()
        except config.ConfigException:
            config.load_kube_config()
        secret = client.CoreV1Api().read_namespaced_secret(name, namespace)
        raw = (secret.data or {}).get(key)
        if raw is None:
            raise KeyError(f"key {key!r} missing in secret {namespace}/{name}")
        return base64.b64decode(raw).decode("utf-8")


class VaultSecretProvider:
    """HashiCorp Vault KV v2. Auth via ``VAULT_TOKEN`` or AppRole
    (``VAULT_ROLE_ID`` + ``VAULT_SECRET_ID``). The deployer injects those;
    Holon does not run Vault.
    """

    def _token(self, addr: str) -> str:
        token = os.environ.get("VAULT_TOKEN")
        if token:
            return token
        role_id = os.environ.get("VAULT_ROLE_ID")
        secret_id = os.environ.get("VAULT_SECRET_ID")
        if not role_id or not secret_id:
            raise RuntimeError(
                "Vault auth requires VAULT_TOKEN or VAULT_ROLE_ID+VAULT_SECRET_ID"
            )
        import httpx

        login_url = f"{addr.rstrip('/')}/v1/auth/approle/login"
        response = httpx.post(
            login_url,
            json={"role_id": role_id, "secret_id": secret_id},
            timeout=10.0,
        )
        response.raise_for_status()
        client_token = response.json().get("auth", {}).get("client_token")
        if not client_token:
            raise RuntimeError("Vault AppRole login returned no client_token")
        return str(client_token)

    def get(self, ref: str) -> str:
        body = ref.removeprefix("vault:")
        if "#" not in body:
            raise ValueError(f"vault secret ref must be vault:path#key, got {ref!r}")
        path, key = body.split("#", 1)
        if any(ch in path for ch in ("%", "?", "#", "\\")) or any(ch.isspace() for ch in path):
            raise ValueError(f"invalid characters in vault path: {path!r}")
        segments = [_validate_segment(seg, what="vault path") for seg in path.split("/")]
        if len(segments) < 2:
            raise ValueError(f"vault secret path must include mount and secret path: {ref!r}")
        addr = os.environ.get("VAULT_ADDR")
        if not addr:
            raise RuntimeError("VAULT_ADDR required for vault: secret refs")
        import httpx

        token = self._token(addr)
        # KV v2: /v1/<mount>/data/<rest>. Only treat an explicit second segment
        # "data" as already KV v2-expanded so deeper "/data/" segments cannot
        # bypass mount rewriting.
        mount = segments[0]
        rest_segments = segments[2:] if segments[1] == "data" and len(segments) >= 3 else segments[1:]
        encoded_mount = quote(mount, safe="")
        encoded_rest = "/".join(quote(seg, safe="") for seg in rest_segments)
        url = f"{addr.rstrip('/')}/v1/{encoded_mount}/data/{encoded_rest}"
        response = httpx.get(url, headers={"X-Vault-Token": token}, timeout=10.0)
        response.raise_for_status()
        data = response.json().get("data", {}).get("data") or response.json().get("data") or {}
        if key not in data:
            raise KeyError(f"key {key!r} missing in vault path {path}")
        return str(data[key])


class AwsSecretsManagerProvider:
    """AWS Secrets Manager. Optional `|json-key` when the secret string is JSON."""

    def get(self, ref: str) -> str:
        body = ref.removeprefix("aws:")
        secret_id, _, json_key = body.partition("|")
        try:
            import boto3
        except ImportError as exc:
            raise RuntimeError("boto3 required for aws: secret refs") from exc
        client = boto3.client("secretsmanager")
        raw = client.get_secret_value(SecretId=secret_id)["SecretString"]
        if not json_key:
            return raw
        parsed = json.loads(raw)
        if json_key not in parsed:
            raise KeyError(f"json key {json_key!r} missing in AWS secret {secret_id}")
        return str(parsed[json_key])


def build_secret_provider(backend: Optional[str] = None) -> SecretProvider:
    """HOLON_SECRET_BACKEND = env | kubernetes | vault | aws (default env)."""
    name = (backend or os.environ.get("HOLON_SECRET_BACKEND") or "env").lower()
    if name == "env":
        return EnvSecretProvider()
    if name == "kubernetes":
        return KubernetesSecretProvider()
    if name == "vault":
        return VaultSecretProvider()
    if name == "aws":
        return AwsSecretsManagerProvider()
    raise ValueError(f"unknown HOLON_SECRET_BACKEND: {name!r}")


_PROVIDER: Optional[SecretProvider] = None


def get_secret(ref: str) -> str:
    """Resolve a secret reference. Scheme-less refs are treated as env:NAME."""
    global _PROVIDER
    if _PROVIDER is None:
        _PROVIDER = build_secret_provider()
    if ":" not in ref:
        ref = f"env:{ref}"
    scheme = ref.split(":", 1)[0]
    # Route by scheme so a single provider process can still resolve env:
    # refs for bootstrap while HOLON_SECRET_BACKEND=vault for others.
    if scheme == "env":
        return EnvSecretProvider().get(ref)
    if scheme == "k8s":
        return KubernetesSecretProvider().get(ref)
    if scheme == "vault":
        return VaultSecretProvider().get(ref)
    if scheme == "aws":
        return AwsSecretsManagerProvider().get(ref)
    return _PROVIDER.get(ref)


def resolve_optional(ref: Optional[str]) -> Optional[str]:
    if ref is None or ref == "":
        return None
    return get_secret(ref)
