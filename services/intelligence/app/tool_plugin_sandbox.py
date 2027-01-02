"""Out-of-process isolation for agent tool plugin ``invoke``.

Container RuntimeClass (gVisor) sandboxes the Intelligence process.
This module isolates *plugin code* from the agent loop: each invoke
runs in a short-lived subprocess with a hard timeout so a hung or
crashing plugin cannot take down the parent interpreter.

Modes (``HOLON_TOOL_PLUGIN_ISOLATION``):

- ``subprocess`` — default; production requires this
- ``inprocess`` — load + await in the parent (local debug only)
"""

from __future__ import annotations

import asyncio
import json
import logging
import os
import shutil
import signal
import sys
import tempfile
from typing import Any

logger = logging.getLogger("intelligence.tool_plugin_sandbox")

_DEFAULT_TIMEOUT = 15.0
_MEMORY_LIMIT_BYTES = 2 * 1024 ** 3
_PR_SET_DUMPABLE = 4
_PASSED_ENV = (
    "PATH",
    "PYTHONPATH",
    "LANG",
    "LC_ALL",
    "HOLON_TOOL_PLUGIN_ENTRY_PREFIXES",
    "HOLON_PLUGIN_ENTRY_PREFIXES",
)


def protect_service_process() -> bool:
    """Make this process non-dumpable on Linux so children cannot read /proc/<pid>/environ or /mem."""
    if not sys.platform.startswith("linux"):
        return False
    import ctypes

    libc = ctypes.CDLL(None, use_errno=True)
    return libc.prctl(_PR_SET_DUMPABLE, 0, 0, 0, 0) == 0


_SERVICE_SECRET_PREFIXES = ("HOLON_JWT", "HOLON_DB", "POSTGRES", "AWS_", "VAULT_", "ANTHROPIC", "VOYAGE")


def _passthrough_keys() -> list[str]:
    """Extra variables a tool plugin needs (a feed URL, an API key of its own),
    named in HOLON_TOOL_PLUGIN_ENV_PASSTHROUGH. The service's own credentials
    are never passed, even when listed."""
    raw = os.environ.get("HOLON_TOOL_PLUGIN_ENV_PASSTHROUGH") or ""
    keys = [k.strip() for k in raw.split(",") if k.strip()]
    return [k for k in keys if not k.upper().startswith(_SERVICE_SECRET_PREFIXES)]


def _child_env(scratch_dir: str) -> dict[str, str]:
    env = {key: os.environ[key] for key in (*_PASSED_ENV, *_passthrough_keys()) if key in os.environ}
    env["HOME"] = scratch_dir
    env["TMPDIR"] = scratch_dir
    return env


def _limits(timeout: float):
    def apply() -> None:
        import resource

        resource.setrlimit(resource.RLIMIT_AS, (_MEMORY_LIMIT_BYTES, _MEMORY_LIMIT_BYTES))
        cpu = max(1, int(timeout) + 5)
        resource.setrlimit(resource.RLIMIT_CPU, (cpu, cpu))

    return apply if sys.platform.startswith("linux") else None


def _kill_group(proc: asyncio.subprocess.Process) -> None:
    try:
        os.killpg(proc.pid, signal.SIGKILL)
    except (ProcessLookupError, PermissionError, OSError):
        proc.kill()


def isolation_mode() -> str:
    raw = (os.environ.get("HOLON_TOOL_PLUGIN_ISOLATION") or "subprocess").strip().lower()
    return raw or "subprocess"


def invoke_timeout_seconds() -> float:
    raw = (os.environ.get("HOLON_TOOL_PLUGIN_TIMEOUT_SECONDS") or "").strip()
    if not raw:
        return _DEFAULT_TIMEOUT
    try:
        return max(1.0, float(raw))
    except ValueError:
        return _DEFAULT_TIMEOUT


class PluginSandboxError(RuntimeError):
    """Plugin subprocess failed, timed out, or returned an invalid payload."""


async def invoke_tool_plugin(entry_point: str, tool_input: dict) -> dict:
    """Run plugin ``invoke`` under the configured isolation mode."""
    mode = isolation_mode()
    if mode == "inprocess":
        from holon_common.plugin import load_entry_point

        plugin = load_entry_point(entry_point)
        body = await plugin.invoke(tool_input)
        if not isinstance(body, dict):
            raise PluginSandboxError(f"plugin {entry_point!r} returned non-dict {type(body)!r}")
        return body
    if mode != "subprocess":
        raise PluginSandboxError(
            f"unsupported HOLON_TOOL_PLUGIN_ISOLATION={mode!r} (supported: subprocess, inprocess)"
        )
    return await _subprocess_run({"op": "invoke", "entry_point": entry_point, "tool_input": tool_input})


async def describe_tool_plugin(entry_point: str) -> dict:
    """Inspect a tool plugin's manifest and checksum inside the sandbox subprocess."""
    result = await _subprocess_run({"op": "describe", "entry_point": entry_point})
    if "manifest" not in result or "checksum" not in result:
        raise PluginSandboxError(f"plugin {entry_point!r} describe returned invalid payload")
    return result


async def _subprocess_invoke(entry_point: str, tool_input: dict) -> dict:
    return await _subprocess_run({"op": "invoke", "entry_point": entry_point, "tool_input": tool_input})


async def _subprocess_run(request_payload: dict[str, Any]) -> dict:
    entry_point = request_payload["entry_point"]
    timeout = invoke_timeout_seconds()
    payload = json.dumps(request_payload, default=str).encode()
    scratch_dir = tempfile.mkdtemp(prefix="holon-tool-plugin-")
    try:
        os.chmod(scratch_dir, 0o700)
        proc = await asyncio.create_subprocess_exec(
            sys.executable,
            "-m",
            "app.tool_plugin_worker",
            stdin=asyncio.subprocess.PIPE,
            stdout=asyncio.subprocess.PIPE,
            stderr=asyncio.subprocess.PIPE,
            env=_child_env(scratch_dir),
            preexec_fn=_limits(timeout),
            start_new_session=True,
        )
        try:
            stdout, stderr = await asyncio.wait_for(proc.communicate(payload), timeout=timeout)
        except asyncio.TimeoutError as exc:
            _kill_group(proc)
            try:
                await proc.communicate()
            except Exception:
                pass
            raise PluginSandboxError(
                f"plugin {entry_point!r} exceeded {timeout}s (HOLON_TOOL_PLUGIN_TIMEOUT_SECONDS)"
            ) from exc
    finally:
        shutil.rmtree(scratch_dir, ignore_errors=True)

    if proc.returncode != 0:
        err = (stderr or b"").decode(errors="replace")[:500]
        raise PluginSandboxError(
            f"plugin {entry_point!r} exited {proc.returncode}: {err or 'no stderr'}"
        )

    try:
        message = json.loads(stdout.decode())
    except (UnicodeDecodeError, json.JSONDecodeError) as exc:
        raise PluginSandboxError(f"plugin {entry_point!r} returned non-JSON stdout") from exc

    if not isinstance(message, dict) or not message.get("ok"):
        detail = message.get("error") if isinstance(message, dict) else message
        raise PluginSandboxError(f"plugin {entry_point!r} failed: {detail}")

    result = message.get("result")
    if not isinstance(result, dict):
        raise PluginSandboxError(f"plugin {entry_point!r} result must be a dict, got {type(result)!r}")
    return result


def sync_probe_worker(entry_point: str, tool_input: dict[str, Any]) -> dict:
    """Synchronous helper for unit tests (runs worker logic without asyncio parent)."""
    from . import tool_plugin_worker

    return tool_plugin_worker.run_invoke(entry_point, tool_input)
