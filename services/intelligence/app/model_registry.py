"""Model Registry — Artifact registration and prediction serving for ML models."""

from __future__ import annotations

import asyncio
import io
import json
import re
import logging
import os
from typing import Any, Optional

import asyncpg
import joblib

logger = logging.getLogger("intelligence.model_registry")

_VALID_FRAMEWORKS = {"sklearn"}


class ModelRegistryError(Exception):
    """Stable registry failure. ``http_status`` is what the route returns."""

    http_status = 400


class ModelDisabled(ModelRegistryError):
    http_status = 403


class ModelArtifactInvalid(ModelRegistryError):
    http_status = 400


class ModelNotActive(ModelRegistryError):
    http_status = 400


def joblib_models_allowed() -> bool:
    """Return whether joblib model deserialization is allowed."""
    from holon_common.security_posture import is_production

    raw = (os.environ.get("HOLON_ALLOW_JOBLIB_MODELS") or "").strip().lower()
    if is_production():
        return raw in {"1", "true", "yes"}
    if raw == "":
        return True
    return raw in {"1", "true", "yes"}


def _require_joblib_allowed() -> None:
    if not joblib_models_allowed():
        raise ModelDisabled(
            "joblib model register/predict disabled "
            "(set HOLON_ALLOW_JOBLIB_MODELS=true only for local DX — refused in production posture)"
        )


_SAFE_SEGMENT_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._-]{0,127}$")


def validate_model_segment(value: str, *, field: str) -> str:
    if not isinstance(value, str) or not _SAFE_SEGMENT_RE.fullmatch(value) or ".." in value:
        raise ValueError(
            f"invalid {field} {value!r} — must match [A-Za-z0-9][A-Za-z0-9._-]{{0,127}} without '..'"
        )
    return value


def _artifact_key(tenant_id: str, name: str, version: str) -> str:
    safe_tenant = validate_model_segment(tenant_id, field="tenant_id")
    safe_name = validate_model_segment(name, field="name")
    safe_version = validate_model_segment(version, field="version")
    return f"models/{safe_tenant}/{safe_name}/{safe_version}/model.joblib"


def _parse_row(row: asyncpg.Record) -> dict:
    result = dict(row)
    if isinstance(result["input_schema"], str):
        result["input_schema"] = json.loads(result["input_schema"])
    return result


def _validate_artifact_sync(artifact_bytes: bytes, framework: str) -> None:
    """Validate model artifact deserialization synchronously."""
    model = joblib.load(io.BytesIO(artifact_bytes))
    if not hasattr(model, "predict"):
        raise ModelArtifactInvalid(f"deserialized {framework} artifact has no predict() method")


def _put_artifact_sync(s3_client, bucket: str, key: str, artifact_bytes: bytes) -> None:
    s3_client.put_object(Bucket=bucket, Key=key, Body=artifact_bytes)


async def register_model(
    pool: asyncpg.Pool,
    s3_client,
    bucket: str,
    *,
    tenant_id: str,
    name: str,
    version: str,
    framework: str,
    artifact_bytes: bytes,
    input_schema: dict,
) -> dict:
    _require_joblib_allowed()
    if framework not in _VALID_FRAMEWORKS:
        raise ModelArtifactInvalid(f"unknown framework {framework!r} (must be one of {sorted(_VALID_FRAMEWORKS)})")
    try:
        await asyncio.to_thread(_validate_artifact_sync, artifact_bytes, framework)
    except ModelRegistryError:
        raise
    except Exception as exc:
        raise ModelArtifactInvalid(f"artifact does not deserialize as a valid {framework} model: {exc}") from exc

    safe_tenant = validate_model_segment(tenant_id, field="tenant_id")
    safe_name = validate_model_segment(name, field="name")
    safe_version = validate_model_segment(version, field="version")
    key = _artifact_key(safe_tenant, safe_name, safe_version)
    await asyncio.to_thread(_put_artifact_sync, s3_client, bucket, key, artifact_bytes)

    await pool.execute(
        """
        INSERT INTO model_registration (name, tenant_id, version, framework, artifact_key, input_schema, status)
        VALUES ($1, $2, $3, $4, $5, $6::jsonb, 'active')
        ON CONFLICT (tenant_id, name) DO UPDATE SET
            version = EXCLUDED.version, framework = EXCLUDED.framework,
            artifact_key = EXCLUDED.artifact_key, input_schema = EXCLUDED.input_schema, status = 'active'
        """,
        safe_name, safe_tenant, safe_version, framework, key, json.dumps(input_schema),
    )
    return await get_model(pool, safe_tenant, safe_name)


async def get_model(pool: asyncpg.Pool, tenant_id: str, name: str) -> Optional[dict]:
    row = await pool.fetchrow(
        "SELECT * FROM model_registration WHERE tenant_id = $1 AND name = $2", tenant_id, name
    )
    return _parse_row(row) if row else None


async def list_models(pool: asyncpg.Pool, tenant_id: str) -> list[dict]:
    rows = await pool.fetch("SELECT * FROM model_registration WHERE tenant_id = $1 ORDER BY name", tenant_id)
    return [_parse_row(row) for row in rows]


async def set_model_status(pool: asyncpg.Pool, tenant_id: str, name: str, status: str) -> Optional[dict]:
    await pool.execute(
        "UPDATE model_registration SET status = $1 WHERE tenant_id = $2 AND name = $3",
        status,
        tenant_id,
        name,
    )
    return await get_model(pool, tenant_id, name)


def _predict_sync(s3_client, bucket: str, artifact_key: str, properties: list[str], features: dict) -> Any:
    response = s3_client.get_object(Bucket=bucket, Key=artifact_key)
    artifact_bytes = response["Body"].read()
    model = joblib.load(io.BytesIO(artifact_bytes))
    feature_vector = [[features[p] for p in properties]]
    prediction = model.predict(feature_vector)[0]
    return prediction.item() if hasattr(prediction, "item") else prediction


async def predict(
    pool: asyncpg.Pool, s3_client, bucket: str, *, tenant_id: str, name: str, features: dict
) -> Any:
    _require_joblib_allowed()
    registration = await get_model(pool, tenant_id, name)
    if registration is None:
        raise ValueError(f"no model registered as {name!r}")
    if registration["status"] == "disabled":
        raise ModelDisabled(f"model {name!r} is disabled, not active")
    if registration["status"] != "active":
        raise ModelNotActive(f"model {name!r} is {registration['status']}, not active")

    input_schema = registration["input_schema"]
    properties = list(input_schema.get("properties", {}).keys())
    required = input_schema.get("required", properties)
    missing = [f for f in required if f not in features]
    if missing:
        raise ValueError(f"missing required feature(s) for model {name!r}: {missing}")

    return await asyncio.to_thread(
        _predict_sync, s3_client, bucket, registration["artifact_key"], properties, features
    )
