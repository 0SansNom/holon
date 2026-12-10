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


def test_plugins_run_as_an_unprivileged_user_when_the_service_is_root(monkeypatch) -> None:
    import os
    import resource

    calls: list = []
    monkeypatch.setattr(plugin_sandbox.sys, "platform", "linux")
    monkeypatch.setattr(resource, "setrlimit", lambda *args: calls.append("rlimit"))
    plugin_sandbox._limits(30)()
    assert calls == ["rlimit", "rlimit"]

    monkeypatch.setattr(os, "geteuid", lambda: 0)
    assert plugin_sandbox._identity() == {"user": 65534, "group": 65534, "extra_groups": []}
    monkeypatch.setattr(os, "geteuid", lambda: 1000)
    assert plugin_sandbox._identity() == {}
    monkeypatch.setattr(plugin_sandbox.sys, "platform", "darwin")
    monkeypatch.setattr(os, "geteuid", lambda: 0)
    assert plugin_sandbox._identity() == {}
    assert plugin_sandbox._limits(30) is None


def test_spawn_does_not_depend_on_the_event_loop(probe) -> None:
    uvloop = pytest.importorskip("uvloop")
    outcomes = uvloop.run(plugin_sandbox.call_many(probe, [{"x": 2}], tenant_id="acme"))
    assert outcomes[0]["ok"]["seen"] == 2


def test_the_service_process_is_made_non_dumpable_on_linux(monkeypatch) -> None:
    import ctypes

    seen: list = []

    class _Libc:
        def prctl(self, *args):
            seen.append(args)
            return 0

    monkeypatch.setattr(plugin_sandbox.sys, "platform", "darwin")
    assert plugin_sandbox.protect_service_process() is False
    monkeypatch.setattr(plugin_sandbox.sys, "platform", "linux")
    monkeypatch.setattr(ctypes, "CDLL", lambda *args, **kwargs: _Libc())
    assert plugin_sandbox.protect_service_process() is True
    assert seen == [(4, 0, 0, 0, 0)]


@pytest.fixture
def plugin_host(probe, monkeypatch):
    import httpx

    from app import plugin_host

    monkeypatch.setenv("HOLON_PLUGIN_HOST_URL", "http://plugins")
    monkeypatch.setenv("HOLON_PLUGIN_HOST_TOKEN", "host-token")
    monkeypatch.setattr(
        plugin_sandbox, "_host_client",
        lambda timeout: httpx.AsyncClient(transport=httpx.ASGITransport(app=plugin_host.app), base_url="http://plugins"),
    )
    return probe


def test_with_a_plugin_host_calls_run_there_without_the_service_secrets(plugin_host) -> None:
    ok, failed = asyncio.run(plugin_sandbox.call_many(plugin_host, [{"x": 1}, {"fail": True}], tenant_id="acme"))
    assert ok["ok"]["seen"] == 1 and ok["ok"]["db"] is None and ok["ok"]["token"] == "token-for-acme"
    assert failed == {"error": "ValueError: bad input"}


def test_the_plugin_host_reports_timeouts_and_refusals(plugin_host, monkeypatch) -> None:
    with pytest.raises(TimeoutError, match="did not finish"):
        asyncio.run(plugin_sandbox.run("call_many", plugin_host, {"items": [{"sleep": 5}]}, tenant_id="acme", timeout=1.0))
    with pytest.raises(plugin_sandbox.PluginError, match="not under allowed prefixes"):
        asyncio.run(plugin_sandbox.call_one("os:getcwd", {}, tenant_id="acme"))


def test_the_plugin_host_refuses_a_caller_without_its_token(plugin_host, monkeypatch) -> None:
    import httpx

    from app import plugin_host as host

    monkeypatch.setattr(host, "_expected_token", lambda: "other")
    with pytest.raises(plugin_sandbox.PluginError, match="token required"):
        asyncio.run(plugin_sandbox.call_one(plugin_host, {}, tenant_id="acme"))

    async def malformed():
        transport = httpx.ASGITransport(app=host.app)
        async with httpx.AsyncClient(transport=transport, base_url="http://plugins") as client:
            return await client.post("/run", json={"tenant_id": "acme"}, headers={"Authorization": "Bearer other"})

    assert asyncio.run(malformed()).status_code == 400


def test_an_unreachable_plugin_host_is_a_plugin_error(probe, monkeypatch) -> None:
    import httpx

    def refuse(request):
        raise httpx.ConnectError("refused")

    monkeypatch.setenv("HOLON_PLUGIN_HOST_URL", "http://plugins")
    monkeypatch.setattr(
        plugin_sandbox, "_host_client", lambda timeout: httpx.AsyncClient(transport=httpx.MockTransport(refuse))
    )
    with pytest.raises(plugin_sandbox.PluginError, match="unreachable"):
        asyncio.run(plugin_sandbox.call_one(probe, {}, tenant_id="acme"))

    monkeypatch.setattr(
        plugin_sandbox, "_host_client",
        lambda timeout: httpx.AsyncClient(transport=httpx.MockTransport(lambda request: httpx.Response(502, text="bad"))),
    )
    with pytest.raises(plugin_sandbox.PluginError, match="answered 502"):
        asyncio.run(plugin_sandbox.call_one(probe, {}, tenant_id="acme"))


def test_the_plugin_host_does_not_start_without_its_token(monkeypatch) -> None:
    from app import plugin_host

    monkeypatch.delenv("HOLON_PLUGIN_HOST_TOKEN", raising=False)

    async def start():
        async with plugin_host.lifespan(plugin_host.app):
            pass

    with pytest.raises(RuntimeError, match="HOLON_PLUGIN_HOST_TOKEN"):
        asyncio.run(start())
