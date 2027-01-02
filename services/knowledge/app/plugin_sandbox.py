"""Plugin code never runs inside the Knowledge process.

Each operation runs `plugin_runner` in a fresh process with:
- an environment stripped of the service's secrets (database credentials,
  signing keys, storage keys) — only what a plugin may use is passed: the
  calling tenant, a short-lived token for the plugin service account, and,
  for execution adapters, a database role that can only read that tenant's
  materialized instances (`plugin_db`);
- memory and CPU limits, and a wall-clock timeout after which it is killed;
- on Linux, an unprivileged user when the service runs as root, while the
  service process itself is made non-dumpable (`protect_service_process`),
  so a plugin cannot read its environment or memory through /proc.

With `HOLON_PLUGIN_HOST_URL` set, that process starts in the plugin host
(`plugin_host`), a container of its own that holds none of the service's
secrets; production requires it.
"""

from __future__ import annotations

import asyncio
import json
import os
import shutil
import signal
import subprocess
import sys
import tempfile
import time
import uuid
from pathlib import Path
from typing import Any

PLUGIN_TIMEOUT_SECONDS = 30.0
_MEMORY_LIMIT_BYTES = 2 * 1024 ** 3
_SERVICE_ROOT = Path(__file__).resolve().parent.parent
_PASSED_ENV = (
    "PATH", "PYTHONPATH", "HOME", "LANG", "LC_ALL",
    "HOLON_PLUGIN_ENTRY_PREFIXES", "HOLON_TOOL_PLUGIN_ENTRY_PREFIXES",
    "HOLON_INTELLIGENCE_URL", "HOLON_IDENTITY_URL",
)
PLUGIN_PRINCIPAL_NAME = "knowledge-model-caller"


class PluginError(RuntimeError):
    pass


def _plugin_token(tenant_id: str) -> str:
    from holon_common import Principal, build_urn, issue_token

    from . import core

    principal = Principal(
        urn=build_urn(tenant_id, "global", "service-account", PLUGIN_PRINCIPAL_NAME),
        type="service_account",
        tenant_id=tenant_id,
        display_name="Knowledge Plugin",
    )
    return issue_token(principal, core.JWT_SECRET, ttl_seconds=120, kid=core.JWT_ACTIVE_KID, secrets=core.JWT_SECRETS)


def _environment(tenant_id: str, *, scratch_dir: str | None = None) -> dict[str, str]:
    env = {key: os.environ[key] for key in _PASSED_ENV if key in os.environ}
    paths = [str(_SERVICE_ROOT), *[p for p in env.get("PYTHONPATH", "").split(os.pathsep) if p]]
    env["PYTHONPATH"] = os.pathsep.join(dict.fromkeys(paths))
    if scratch_dir:
        env["HOME"] = scratch_dir
        env["TMPDIR"] = scratch_dir
        env["HOLON_PLUGIN_SCRATCH"] = scratch_dir
    elif sys.platform.startswith("linux") and os.geteuid() == 0:
        env["HOME"] = tempfile.gettempdir()
    env["HOLON_TENANT_ID"] = tenant_id
    return env


_UNPRIVILEGED_ID = int(os.environ.get("HOLON_PLUGIN_UID", "65534"))
_UID_POOL_BASE = int(os.environ.get("HOLON_PLUGIN_UID_BASE", "60000"))
_UID_POOL_SIZE = max(1, int(os.environ.get("HOLON_PLUGIN_UID_RANGE", "1000")))
_UID_POOL_LOCK = __import__("threading").Lock()
_UID_POOL_NEXT = 0
_PR_SET_DUMPABLE = 4


def _allocate_plugin_uid() -> int:
    global _UID_POOL_NEXT
    if "HOLON_PLUGIN_UID" in os.environ:
        return _UNPRIVILEGED_ID
    with _UID_POOL_LOCK:
        uid = _UID_POOL_BASE + (_UID_POOL_NEXT % _UID_POOL_SIZE)
        _UID_POOL_NEXT += 1
        return uid


def protect_service_process() -> bool:
    """Makes this process non-dumpable: /proc/<pid>/environ and /mem then
    refuse a same-user child without CAP_SYS_PTRACE. Linux only."""
    if not sys.platform.startswith("linux"):
        return False
    import ctypes

    libc = ctypes.CDLL(None, use_errno=True)
    return libc.prctl(_PR_SET_DUMPABLE, 0, 0, 0, 0) == 0


def _limits(timeout: float):
    def apply() -> None:
        import resource

        resource.setrlimit(resource.RLIMIT_AS, (_MEMORY_LIMIT_BYTES, _MEMORY_LIMIT_BYTES))
        cpu = int(timeout) + 5
        resource.setrlimit(resource.RLIMIT_CPU, (cpu, cpu))

    return apply if sys.platform.startswith("linux") else None


def _identity(uid: int | None = None) -> dict:
    """Popen arguments that start the plugin as an unprivileged user when
    the service runs as root (Linux). Applied by Popen itself just before
    exec: uvloop 0.24 resets the uid after a `preexec_fn`, so a setuid
    there fails the spawn."""
    if sys.platform.startswith("linux") and os.geteuid() == 0:
        effective = _UNPRIVILEGED_ID if uid is None else uid
        return {"user": effective, "group": effective, "extra_groups": []}
    return {}


def _kill_session(process: subprocess.Popen) -> None:
    """Kills the plugin and every process it started (its own session),
    which would otherwise keep its pipes open."""
    try:
        os.killpg(process.pid, signal.SIGKILL)
    except (ProcessLookupError, PermissionError):
        process.kill()
    try:
        process.communicate(timeout=5)
    except subprocess.TimeoutExpired:
        for pipe in (process.stdin, process.stdout, process.stderr):
            if pipe is not None:
                pipe.close()
        process.wait()


def _remove_scratch(path: str, uid: int) -> None:
    """Deletes a plugin's scratch directory as the plugin's own user: root
    cannot enter its 0700 directories without CAP_DAC_OVERRIDE, and any
    directory the plugin locked (chmod 0) is reopened before removal."""
    identity = _identity(uid)
    if os.path.lexists(path):
        try:
            subprocess.run(
                ["/bin/sh", "-c", 'chmod -R u+rwx "$1" 2>/dev/null; rm -rf "$1"', "sh", path],
                env={"PATH": os.environ.get("PATH", "/usr/bin:/bin")},
                stdout=subprocess.DEVNULL,
                stderr=subprocess.DEVNULL,
                timeout=30,
                check=False,
                **identity,
            )
        except (OSError, subprocess.SubprocessError):
            pass
    shutil.rmtree(path, ignore_errors=True)


async def spawn(
    request: dict, *, tenant_id: str, token: str, timeout: float, database_url: str | None = None
) -> Any:
    """Runs one plugin operation in a fresh process on this host. The
    process is started and awaited in a worker thread with the standard
    library's subprocess, whatever event loop serves the caller. Time spent
    waiting for a free thread counts against `timeout`."""
    entry_point = request["entry_point"]
    stdin_request = dict(request)
    stdin_request["_token"] = token
    if database_url:
        stdin_request["_database_url"] = database_url
    payload = json.dumps(stdin_request).encode()
    deadline = time.monotonic() + timeout

    def overrun() -> TimeoutError:
        return TimeoutError(f"plugin {entry_point!r} did not finish within {timeout:g}s")

    def run() -> tuple[int, bytes, bytes]:
        remaining = deadline - time.monotonic()
        if remaining <= 0:
            raise overrun()
        uid = _allocate_plugin_uid()
        # Created by the plugin itself (plugin_runner), already under its own
        # user: the service needs no CAP_CHOWN to hand it over.
        scratch_dir = os.path.join(tempfile.gettempdir(), f"holon-plugin-{uuid.uuid4().hex}")
        try:
            process = subprocess.Popen(
                [sys.executable, "-m", "app.plugin_runner"],
                stdin=subprocess.PIPE,
                stdout=subprocess.PIPE,
                stderr=subprocess.PIPE,
                cwd=str(_SERVICE_ROOT),
                env=_environment(tenant_id, scratch_dir=scratch_dir),
                preexec_fn=_limits(timeout),
                start_new_session=True,
                **_identity(uid),
            )
            try:
                out, err = process.communicate(payload, timeout=remaining)
            except subprocess.TimeoutExpired as exc:
                _kill_session(process)
                raise overrun() from exc
            return process.returncode, out, err
        finally:
            _remove_scratch(scratch_dir, uid)

    returncode, out, err = await asyncio.to_thread(run)
    if returncode != 0 or not out:
        raise PluginError(
            f"plugin {entry_point!r} exited with {returncode}: {err.decode(errors='replace')[-500:]}"
        )
    response = json.loads(out)
    if "error" in response:
        raise PluginError(f"plugin {entry_point!r} failed: {response['error']}")
    return response["result"]


def _host_client(timeout: float):
    import httpx

    return httpx.AsyncClient(timeout=timeout + 10)


async def _remote(host: str, body: dict, *, timeout: float) -> Any:
    import httpx

    headers = {
        "Authorization": f"Bearer {os.environ.get('HOLON_PLUGIN_HOST_TOKEN', '')}",
        "Content-Type": "application/json",
    }
    try:
        async with _host_client(timeout) as client:
            response = await client.post(f"{host.rstrip('/')}/run", content=json.dumps(body), headers=headers)
    except httpx.HTTPError as exc:
        raise PluginError(f"plugin host unreachable: {type(exc).__name__}") from exc
    if response.status_code == 504:
        try:
            detail = response.json()["detail"]
        except (ValueError, KeyError, TypeError):
            detail = "plugin host timed out"
        raise TimeoutError(detail)
    if response.status_code != 200:
        try:
            detail = response.json()["detail"]
        except (ValueError, KeyError, TypeError):
            detail = f"plugin host answered {response.status_code}"
        raise PluginError(detail)
    return response.json()["result"]


async def run(
    kind: str, entry_point: str, payload: dict, *, tenant_id: str,
    timeout: float = PLUGIN_TIMEOUT_SECONDS, database_url: str | None = None,
    checksum: str | None = None,
) -> Any:
    raw_request: dict[str, Any] = {"entry_point": entry_point, "kind": kind, "payload": payload}
    if checksum:
        raw_request["_checksum"] = checksum
    request = json.loads(json.dumps(raw_request, default=_default))
    token = _plugin_token(tenant_id)
    host = (os.environ.get("HOLON_PLUGIN_HOST_URL") or "").strip()
    if host:
        body = {
            "request": request, "tenant_id": tenant_id, "token": token,
            "database_url": database_url, "timeout": timeout,
        }
        return await _remote(host, body, timeout=timeout)
    return await spawn(request, tenant_id=tenant_id, token=token, timeout=timeout, database_url=database_url)


def _default(value):
    from .plugin_runner import _default as encode

    return encode(value)


async def describe(entry_point: str, *, tenant_id: str) -> dict:
    """The plugin's manifest and source checksum, read without importing it here."""
    return await run("describe", entry_point, {}, tenant_id=tenant_id)


async def call_many(entry_point: str, items: list[dict], *, tenant_id: str, checksum: str | None = None) -> list[dict]:
    """One Function call per item, in one process: `[{"ok": result} | {"error": msg}]`."""
    if not items:
        return []
    return await run("call_many", entry_point, {"items": items}, tenant_id=tenant_id, checksum=checksum)


async def call_one(entry_point: str, kwargs: dict, *, tenant_id: str, checksum: str | None = None) -> Any:
    (outcome,) = await call_many(entry_point, [kwargs], tenant_id=tenant_id, checksum=checksum)
    if "error" in outcome:
        raise PluginError(outcome["error"])
    return outcome["ok"]


async def serialize(entry_point: str, rows: list[dict], *, tenant_id: str, checksum: str | None = None) -> bytes:
    import base64

    return base64.b64decode(await run("serialize", entry_point, {"rows": rows}, tenant_id=tenant_id, checksum=checksum))


async def execute(entry_point: str, *, tenant_id: str, checksum: str | None = None, **operation) -> Any:
    """An execution adapter, connected as the tenant's plugin database role
    (`plugin_db`): it reads that tenant's materialized instances, nothing else."""
    from . import core, plugin_db

    database_url = await plugin_db.tenant_dsn(core.pool, os.environ["HOLON_DB_URL"], tenant_id)
    try:
        return await run(
            "execute", entry_point, {"tenant_id": tenant_id, **operation},
            tenant_id=tenant_id, database_url=database_url, checksum=checksum,
        )
    except PluginError:
        plugin_db.forget(tenant_id)
        raise
