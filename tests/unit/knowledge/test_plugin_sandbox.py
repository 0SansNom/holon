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
        if kwargs.get("orphan"):
            import subprocess, sys
            subprocess.Popen([sys.executable, "-c", "import time; time.sleep(60)"])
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
            "identity": [os.getuid(), os.getgid(), os.getgroups()],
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


def test_the_plugin_creates_its_own_scratch_directory(tmp_path, monkeypatch) -> None:
    from app import plugin_runner

    scratch = tmp_path / "holon-plugin-x"
    monkeypatch.setenv("HOLON_PLUGIN_SCRATCH", str(scratch))
    plugin_runner._make_scratch()
    assert scratch.is_dir() and (scratch.stat().st_mode & 0o777) == 0o700
    with pytest.raises(FileExistsError):
        plugin_runner._make_scratch()


def test_a_scratch_directory_the_plugin_locked_is_still_removed(tmp_path) -> None:
    import os

    scratch = tmp_path / "holon-plugin-y"
    locked = scratch / "nested"
    locked.mkdir(parents=True)
    (locked / "f.txt").write_text("x")
    os.chmod(locked, 0)
    plugin_sandbox._remove_scratch(str(scratch), os.getuid())
    assert not scratch.exists()
    plugin_sandbox._remove_scratch(str(scratch), os.getuid())


def test_spawn_does_not_depend_on_the_event_loop(probe) -> None:
    uvloop = pytest.importorskip("uvloop")
    outcomes = uvloop.run(plugin_sandbox.call_many(probe, [{"x": 2}], tenant_id="acme"))
    assert outcomes[0]["ok"]["seen"] == 2


def test_the_user_switch_is_handed_to_popen(monkeypatch) -> None:
    import os
    import subprocess

    seen: dict = {}

    class _Done:
        returncode = 0
        pid = 1

        def __init__(self, *args, **kwargs):
            seen.update(kwargs)

        def communicate(self, payload=None, timeout=None):
            return b'{"result": "ok"}', b""

    monkeypatch.setattr(plugin_sandbox.sys, "platform", "linux")
    monkeypatch.setattr(os, "geteuid", lambda: 0)
    monkeypatch.setattr(os, "chown", lambda *args: None)
    monkeypatch.setattr(subprocess, "Popen", _Done)
    monkeypatch.setattr(plugin_sandbox, "_environment", lambda *args, **kwargs: {})
    monkeypatch.setenv("HOLON_PLUGIN_UID", "65534")
    request = {"entry_point": "x:Y"}
    assert asyncio.run(plugin_sandbox.spawn(request, tenant_id="acme", token="t", timeout=5)) == "ok"
    assert (seen["user"], seen["group"], seen["extra_groups"]) == (65534, 65534, [])
    assert seen["start_new_session"] is True


def _readable_by_the_plugin_user(tmp_path) -> None:
    """As root the plugin runs as an unprivileged user, who must reach the
    probe package under pytest's private temp directory."""
    import os

    if not hasattr(os, "geteuid") or os.geteuid() != 0:
        return
    for path in (tmp_path, *tmp_path.rglob("*")):
        os.chmod(path, 0o755 if path.is_dir() else 0o644)
    parent = tmp_path.parent
    while parent != parent.parent:
        os.chmod(parent, os.stat(parent).st_mode | 0o011)
        parent = parent.parent


@pytest.mark.skipif(
    not sys.platform.startswith("linux") or not hasattr(__import__("os"), "geteuid") or __import__("os").geteuid() != 0,
    reason="needs root on Linux",
)
def test_as_root_the_plugin_runs_as_the_unprivileged_user_under_uvloop(probe, tmp_path) -> None:
    uvloop = pytest.importorskip("uvloop")
    _readable_by_the_plugin_user(tmp_path)
    outcomes = uvloop.run(plugin_sandbox.call_many(probe, [{}], tenant_id="acme"))
    assert outcomes[0]["ok"]["identity"] == [65534, 65534, []]


def test_a_timed_out_plugin_is_killed_with_the_processes_it_started(probe, tmp_path) -> None:
    import time

    _readable_by_the_plugin_user(tmp_path)

    started = time.monotonic()
    with pytest.raises(TimeoutError, match="did not finish"):
        asyncio.run(
            plugin_sandbox.run("call_many", probe, {"items": [{"orphan": True, "sleep": 30}]}, tenant_id="acme", timeout=2.0)
        )
    assert time.monotonic() - started < 15


def test_time_waiting_for_a_thread_counts_against_the_timeout(monkeypatch) -> None:
    import subprocess

    clock = iter([100.0, 200.0])
    monkeypatch.setattr(plugin_sandbox, "time", type("Clock", (), {"monotonic": staticmethod(lambda: next(clock))}))
    monkeypatch.setattr(subprocess, "Popen", lambda *args, **kwargs: pytest.fail("spawned after its deadline"))
    with pytest.raises(TimeoutError, match="did not finish"):
        asyncio.run(plugin_sandbox.spawn({"entry_point": "x:Y"}, tenant_id="acme", token="t", timeout=30))


def test_a_session_that_will_not_close_its_pipes_is_abandoned(monkeypatch) -> None:
    import os
    import subprocess

    events: list = []

    class _Stuck:
        pid = 4242
        stdin = stdout = stderr = None

        def __init__(self):
            self.stdout = type("P", (), {"close": lambda self: events.append("closed")})()

        def kill(self):
            events.append("kill")

        def communicate(self, timeout=None):
            raise subprocess.TimeoutExpired("plugin", timeout)

        def wait(self):
            events.append("wait")

    def no_group(pid, sig):
        raise ProcessLookupError

    monkeypatch.setattr(os, "killpg", no_group)
    plugin_sandbox._kill_session(_Stuck())
    assert events == ["kill", "closed", "wait"]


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


def test_a_non_json_504_from_the_plugin_host_is_a_timeout(probe, monkeypatch) -> None:
    import httpx

    monkeypatch.setenv("HOLON_PLUGIN_HOST_URL", "http://plugins")
    monkeypatch.setattr(
        plugin_sandbox, "_host_client",
        lambda timeout: httpx.AsyncClient(
            transport=httpx.MockTransport(lambda request: httpx.Response(504, text="<html>Gateway Timeout</html>"))
        ),
    )
    with pytest.raises(TimeoutError, match="plugin host timed out"):
        asyncio.run(plugin_sandbox.call_one(probe, {}, tenant_id="acme"))


class _Conn:
    def __init__(self, log: list) -> None:
        self.log = log

    async def __aenter__(self):
        return self

    async def __aexit__(self, *exc):
        return None

    def transaction(self):
        return self

    async def execute(self, statement, *args):
        self.log.append(statement)

    async def fetchval(self, statement, *args):
        return "ALTER ROLE x" if statement.startswith("SELECT format") else 1


class _Pool:
    def __init__(self) -> None:
        self.log: list = []

    def acquire(self):
        return _Conn(self.log)


def test_the_plugin_role_password_is_reset_after_a_ttl_and_after_a_failure(monkeypatch) -> None:
    import types

    import app
    from app import plugin_db

    pool = _Pool()
    core = types.SimpleNamespace(JWT_SECRET="secret", pool=pool)
    monkeypatch.setattr(app, "core", core, raising=False)
    monkeypatch.setitem(sys.modules, "app.core", core)
    monkeypatch.setattr(plugin_db, "_ready", {})
    url = "postgresql://holon:pw@db:5432/holon"

    def resets() -> int:
        return sum("pg_advisory_xact_lock" in statement for statement in pool.log)

    now = [1000.0]
    monkeypatch.setattr(plugin_db.time, "monotonic", lambda: now[0])
    first = asyncio.run(plugin_db.tenant_dsn(pool, url, "acme"))
    assert asyncio.run(plugin_db.tenant_dsn(pool, url, "acme")) == first and resets() == 1
    now[0] += plugin_db.DSN_TTL_SECONDS
    asyncio.run(plugin_db.tenant_dsn(pool, url, "acme"))
    assert resets() == 2

    async def failing_run(*args, **kwargs):
        raise plugin_sandbox.PluginError("password authentication failed")

    monkeypatch.setenv("HOLON_DB_URL", url)
    monkeypatch.setattr(plugin_sandbox, "run", failing_run)
    with pytest.raises(plugin_sandbox.PluginError):
        asyncio.run(plugin_sandbox.execute("x.y:Z", tenant_id="acme"))
    assert "acme" not in plugin_db._ready
