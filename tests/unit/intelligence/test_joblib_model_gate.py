"""Tests for Joblib Model Gate."""

from __future__ import annotations

import sys
from pathlib import Path
from unittest.mock import MagicMock


REPO = Path(__file__).resolve().parents[3]
sys.modules.setdefault("asyncpg", MagicMock())
sys.modules.setdefault("joblib", MagicMock())
sys.path.insert(0, str(REPO / "libs"))
sys.path.insert(0, str(REPO / "services" / "intelligence"))

from app.model_registry import joblib_models_allowed  # noqa: E402


def test_joblib_refused_by_default_in_every_environment(monkeypatch) -> None:
    monkeypatch.delenv("HOLON_ALLOW_JOBLIB_MODELS", raising=False)
    for env in ("", "staging", "preprod", "production"):
        monkeypatch.setenv("HOLON_ENV", env)
        assert joblib_models_allowed() is False


def test_joblib_allowed_only_when_explicitly_enabled(monkeypatch) -> None:
    monkeypatch.delenv("HOLON_ENV", raising=False)
    monkeypatch.setenv("HOLON_ALLOW_JOBLIB_MODELS", "false")
    assert joblib_models_allowed() is False
    monkeypatch.setenv("HOLON_ALLOW_JOBLIB_MODELS", "true")
    assert joblib_models_allowed() is True
