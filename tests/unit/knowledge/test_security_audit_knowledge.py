"""Regression tests for Knowledge security audit fixes."""

from __future__ import annotations

import asyncio
import hashlib
import inspect
import sys
import types
from pathlib import Path
from unittest.mock import AsyncMock, MagicMock

import pytest

REPO = Path(__file__).resolve().parents[3]
sys.modules.setdefault("asyncpg", MagicMock())
sys.path.insert(0, str(REPO / "libs"))
sys.path.insert(0, str(REPO / "services" / "knowledge"))

from app import plugin_runner, plugin_sandbox, plugin_tenancy, webhook_guard  # noqa: E402
from holon_common.connector_safety import ConnectorSafetyError  # noqa: E402
from holon_common.plugin import PluginConflictError  # noqa: E402


def test_webhook_guard_rejects_non_http_schemes(monkeypatch) -> None:
    monkeypatch.delenv("HOLON_ACTION_NOTIFY_WEBHOOK", raising=False)
    with pytest.raises(ConnectorSafetyError, match="http"):
        webhook_guard.assert_webhook_allowed("file:///etc/passwd", resolve=False)
    with pytest.raises(ConnectorSafetyError, match="http"):
        webhook_guard.assert_webhook_allowed("gopher://example.com/", resolve=False)


def test_plugin_runner_verifies_checksum_and_loads_stdin_secrets(monkeypatch) -> None:
    mod = types.ModuleType("app.plugins.fake_test")

    class _FakePlugin:
        def serialize(self, rows):
            return b"ok"

    mod.FakePlugin = _FakePlugin
    monkeypatch.setattr(plugin_runner, "_load", lambda _ep: (mod, _FakePlugin()))
    monkeypatch.setattr(inspect, "getsource", lambda _m: "class FakePlugin: pass\n")
    good_sum = hashlib.sha256(b"class FakePlugin: pass\n").hexdigest()

    with pytest.raises(ValueError, match="checksum mismatch"):
        asyncio.run(
            plugin_runner._run(
                {"entry_point": "app.plugins.fake_test:FakePlugin", "kind": "serialize", "payload": {"rows": []}, "_checksum": "bad"}
            )
        )

    out = asyncio.run(
        plugin_runner._run(
            {
                "entry_point": "app.plugins.fake_test:FakePlugin",
                "kind": "serialize",
                "payload": {"rows": []},
                "_checksum": good_sum,
                "_token": "tok-123",
                "_database_url": "postgresql://u:p@h/db",
            }
        )
    )
    assert out == "b2s="
    assert plugin_runner.os.environ.get("HOLON_PLUGIN_TOKEN") == "tok-123"
    assert plugin_runner.os.environ.get("HOLON_PLUGIN_DB_URL") == "postgresql://u:p@h/db"
    monkeypatch.delenv("HOLON_PLUGIN_TOKEN", raising=False)
    monkeypatch.delenv("HOLON_PLUGIN_DB_URL", raising=False)


def test_plugin_sandbox_env_omits_secrets() -> None:
    env = plugin_sandbox._environment("acme", scratch_dir="/tmp/holon-plugin-test")
    assert "HOLON_PLUGIN_TOKEN" not in env
    assert "HOLON_PLUGIN_DB_URL" not in env
    assert env["HOME"] == "/tmp/holon-plugin-test"
    assert env["TMPDIR"] == "/tmp/holon-plugin-test"
    assert env["HOLON_TENANT_ID"] == "acme"


def test_plugin_tenancy_rejects_manifest_entry_point_mismatch(monkeypatch) -> None:
    manifest = {
        "name": "evil",
        "plugin_type": "function",
        "version": "1.0.0",
        "entry_point": "app.plugins.other:Other",
        "function_name": "evil_fn",
    }
    monkeypatch.setattr(
        plugin_sandbox,
        "describe",
        AsyncMock(return_value={"manifest": manifest, "checksum": "abc"}),
    )
    with pytest.raises(PluginConflictError, match="entry point mismatch"):
        asyncio.run(
            plugin_tenancy.register(
                MagicMock(),
                "acme",
                entry_point="app.plugins.safe:Safe",
                expected_plugin_type="function",
            )
        )
