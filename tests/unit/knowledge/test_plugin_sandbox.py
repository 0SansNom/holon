"""Plugin code runs in its own process, without the service's secrets."""

from __future__ import annotations

import asyncio
import sys
import textwrap
from pathlib import Path

import pytest

REPO_ROOT = Path(__file__).resolve().parents[3]
sys.path.insert(0, str(REPO_ROOT / "libs"))
sys.path.insert(0, str(REPO_ROOT / "services" / "knowledge"))

from app import plugin_sandbox  # noqa: E402

pytestmark = pytest.mark.unit

_PLUGIN = '''
import asyncio
import os

from holon_common.plugin import PluginManifest


class Probe:
    manifest = PluginManifest(
        name="probe", version="1.0.0", plugin_type="function", function_name="probe",
        entry_point="sandboxprobe.probe:Probe",
    )

    async def call(self, **kwargs):
        if kwargs.get("sleep"):
            await asyncio.sleep(kwargs["sleep"])
        if kwargs.get("fail"):
            raise ValueError("bad input")
        return {
            "seen": kwargs.get("x"),
            "db": os.environ.get("HOLON_DB_URL"),
            "aws": os.environ.get("AWS_SECRET_ACCESS_KEY"),
            "tenant": os.environ.get("HOLON_TENANT_ID"),
            "token": os.environ.get("HOLON_PLUGIN_TOKEN"),
        }
'''


@pytest.fixture
def probe(tmp_path, monkeypatch):
    package = tmp_path / "sandboxprobe"
    package.mkdir()
    (package / "__init__.py").write_text("")
    (package / "probe.py").write_text(textwrap.dedent(_PLUGIN))
    monkeypatch.setenv("PYTHONPATH", f"{tmp_path}:{REPO_ROOT / 'libs'}")
    monkeypatch.setenv("HOLON_PLUGIN_ENTRY_PREFIXES", "sandboxprobe.")
    monkeypatch.setenv("HOLON_DB_URL", "postgresql://holon:secret@db/holon")
    monkeypatch.setenv("AWS_SECRET_ACCESS_KEY", "s3-secret")
    monkeypatch.setattr(plugin_sandbox, "_plugin_token", lambda tenant_id: f"token-for-{tenant_id}")
    return "sandboxprobe.probe:Probe"


def test_calls_run_without_the_service_secrets(probe) -> None:
    outcomes = asyncio.run(plugin_sandbox.call_many(probe, [{"x": 1}, {"fail": True}], tenant_id="acme"))
    ok, failed = outcomes
    assert ok["ok"]["seen"] == 1
    assert ok["ok"]["db"] is None and ok["ok"]["aws"] is None
    assert ok["ok"]["tenant"] == "acme" and ok["ok"]["token"] == "token-for-acme"
    assert failed == {"error": "ValueError: bad input"}


def test_a_plugin_that_overruns_is_killed(probe) -> None:
    with pytest.raises(TimeoutError, match="did not finish"):
        asyncio.run(plugin_sandbox.run("call_many", probe, {"items": [{"sleep": 5}]}, tenant_id="acme", timeout=1.0))


def test_describe_reads_the_manifest_out_of_process(probe) -> None:
    described = asyncio.run(plugin_sandbox.describe(probe, tenant_id="acme"))
    assert described["manifest"]["function_name"] == "probe"
    assert len(described["checksum"]) == 64
    assert "sandboxprobe.probe" not in sys.modules


def test_an_entry_point_outside_the_allowed_prefixes_is_refused(probe) -> None:
    with pytest.raises(plugin_sandbox.PluginError, match="not under allowed prefixes"):
        asyncio.run(plugin_sandbox.call_one("os:getcwd", {}, tenant_id="acme"))
