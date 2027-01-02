"""Runs one plugin operation in its own process; see `plugin_sandbox`.

Reads `{"entry_point", "kind", "payload"}` as JSON on stdin and writes
`{"result": ...}` or `{"error": ...}` as JSON on stdout. Imports nothing
from the Knowledge service: this process holds none of its secrets.
"""

from __future__ import annotations

import asyncio
import base64
import datetime
import decimal
import hashlib
import importlib
import inspect
import json
import os
import sys
import traceback


def _default(value):
    if isinstance(value, decimal.Decimal):
        return float(value)
    if isinstance(value, (datetime.date, datetime.datetime, datetime.time)):
        return value.isoformat()
    if isinstance(value, bytes):
        return base64.b64encode(value).decode()
    return str(value)


def _load(entry_point: str):
    from holon_common.plugin import assert_entry_point_allowed

    assert_entry_point_allowed(entry_point)
    module_path, class_name = entry_point.split(":")
    module = importlib.import_module(module_path)
    return module, getattr(module, class_name)()


async def _call_many(plugin, items: list[dict]) -> list[dict]:
    out = []
    for kwargs in items:
        try:
            out.append({"ok": await plugin.call(**kwargs)})
        except Exception as exc:
            out.append({"error": f"{type(exc).__name__}: {exc}"})
    return out


async def _execute(plugin, payload: dict):
    import asyncpg

    tenant_id = payload["tenant_id"]
    pool = await asyncpg.create_pool(
        os.environ["HOLON_PLUGIN_DB_URL"],
        min_size=1,
        max_size=2,
    )
    try:
        return await plugin.execute(
            pool,
            object_type=payload["object_type"],
            tenant_id=tenant_id,
            filter_property=payload["filter_property"],
            filter_value=payload["filter_value"],
            operation=payload["operation"],
        )
    finally:
        await pool.close()


async def _run(request: dict):
    expected_checksum = request.pop("_checksum", None)
    token = request.pop("_token", None)
    database_url = request.pop("_database_url", None)
    if token:
        os.environ["HOLON_PLUGIN_TOKEN"] = str(token)
    if database_url:
        os.environ["HOLON_PLUGIN_DB_URL"] = str(database_url)
    module, plugin = _load(request["entry_point"])
    if expected_checksum:
        actual = hashlib.sha256(inspect.getsource(module).encode()).hexdigest()
        if actual != expected_checksum:
            raise ValueError(f"plugin checksum mismatch for {request['entry_point']!r}")
    kind = request["kind"]
    payload = request.get("payload") or {}
    if kind == "describe":
        return {
            "manifest": json.loads(plugin.manifest.model_dump_json()),
            "checksum": hashlib.sha256(inspect.getsource(module).encode()).hexdigest(),
        }
    if kind == "call_many":
        return await _call_many(plugin, payload["items"])
    if kind == "serialize":
        return base64.b64encode(plugin.serialize(payload["rows"])).decode()
    if kind == "execute":
        return await _execute(plugin, payload)
    raise ValueError(f"unknown plugin operation {kind!r}")


def _protect_process() -> None:
    if not sys.platform.startswith("linux"):
        return
    import ctypes

    ctypes.CDLL(None, use_errno=True).prctl(4, 0, 0, 0, 0)


def _make_scratch() -> None:
    scratch = os.environ.get("HOLON_PLUGIN_SCRATCH")
    if scratch:
        os.mkdir(scratch, 0o700)


def main() -> None:
    _protect_process()
    _make_scratch()
    request = json.loads(sys.stdin.read())
    try:
        result = asyncio.run(_run(request))
        sys.stdout.write(json.dumps({"result": result}, default=_default))
    except Exception as exc:
        sys.stdout.write(json.dumps({"error": f"{type(exc).__name__}: {exc}", "trace": traceback.format_exc()[-2000:]}))


if __name__ == "__main__":
    main()
