"""Renames reach criteria and `any` sets, shared structs pin what they
contain, effects run once, and plugin code is not swapped across tenants."""

from __future__ import annotations

import asyncio
import json

import pytest

from app.ontology import publishing, value_types

pytestmark = pytest.mark.unit


def test_criteria_follow_a_rename_at_every_depth() -> None:
    criteria = [
        {"property": "accountClosed", "operator": "ne", "value": True},
        {"any": [{"property": "address.city", "operator": "eq", "value": "Paris"},
                 {"principal": "type", "operator": "eq", "value": "user"}]},
    ]
    renamed = publishing._rename_criteria(criteria, {"accountClosed": "account_closed", "address": "location"})
    assert renamed == [
        {"property": "account_closed", "operator": "ne", "value": True},
        {"any": [{"property": "location.city", "operator": "eq", "value": "Paris"},
                 {"principal": "type", "operator": "eq", "value": "user"}]},
    ]
    assert publishing._criteria_properties(criteria) == {"accountClosed", "address"}
    assert publishing._criteria_properties([]) == set()


def test_an_object_set_keeps_its_group() -> None:
    assert publishing._object_set_groups({"any": []}) == ("any",)
    assert publishing._object_set_groups({"all": [], "any": []}) == ("all", "any")
    assert publishing._object_set_groups({}) == ()


class _Conn:
    def __init__(self, shared: dict, versions: dict):
        self.shared, self.versions = shared, versions

    async def fetchrow(self, sql, tenant_id, api_name):
        body = self.shared.get(api_name)
        if body is None:
            return None
        return {
            "api_name": api_name, "display_name": api_name, "value_type": body.get("value_type"),
            "struct_properties": json.dumps(body["struct"]) if "struct" in body else None,
            "render_hints": None, "aliases": None, "property_format": None, "visibility": "normal",
        }

    async def fetchval(self, sql, tenant_id, name):
        return self.versions.get(name)


def test_a_shared_struct_pins_the_types_inside_it() -> None:
    conn = _Conn(
        {
            "address": {"struct": {
                "zip": {"kind": "value_type", "value_type": "PostalCode"},
                "geo": {"kind": "shared_property_type", "shared_property_type": "point"},
                "self": {"kind": "shared_property_type", "shared_property_type": "address"},
            }},
            "point": {"value_type": "Coordinates"},
        },
        {"PostalCode": 3, "Coordinates": 7},
    )
    pinned = asyncio.run(value_types.pin_value_type_versions(
        conn, "acme", {"home": {"kind": "shared_property_type", "shared_property_type": "address"}},
    ))
    inner = pinned["home"]["shared_property_pin"]["struct_properties"]
    assert inner["zip"]["value_type_version"] == 3
    assert inner["geo"]["value_type_version"] == 7
    assert inner["geo"]["shared_property_pin"]["value_type"] == "Coordinates"
    assert "shared_property_pin" not in inner["self"]["shared_property_pin"]["struct_properties"]["self"]


class _EffectPool:
    def __init__(self, effects: list[dict]):
        self.queue = list(effects)
        self.claims = 0
        self.updates: list[tuple] = []

    async def fetchrow(self, sql, *args):
        self.claims += 1
        return self.queue.pop(0) if self.queue else None

    async def execute(self, sql, *args):
        self.updates.append((sql.split(" SET ")[1].split(" ")[0], args))


def _load_effects(monkeypatch):
    """`app/actions/effects.py` alone: other tests replace the `app.actions`
    package, and its metrics register once per process."""
    import importlib.util
    import sys
    import types
    from pathlib import Path

    metrics = types.ModuleType("app.actions.metrics")

    class _Counter:
        def labels(self, *args):
            return self

        def inc(self):
            pass

    metrics.ACTION_EVENTS = _Counter()
    package = types.ModuleType("app.actions")
    package.__path__ = []
    monkeypatch.setitem(sys.modules, "app.actions", package)
    monkeypatch.setitem(sys.modules, "app.actions.metrics", metrics)
    path = Path(publishing.__file__).resolve().parents[1] / "actions" / "effects.py"
    spec = importlib.util.spec_from_file_location("app.actions.effects", path)
    module = importlib.util.module_from_spec(spec)
    monkeypatch.setitem(sys.modules, "app.actions.effects", module)
    spec.loader.exec_module(module)
    return module


def test_effects_are_claimed_one_at_a_time_and_closed_by_their_own_lease(monkeypatch) -> None:
    effects = _load_effects(monkeypatch)
    ran: list[str] = []

    async def webhook(payload):
        ran.append(payload["url"])
        if payload["url"] == "bad":
            raise RuntimeError("down")

    monkeypatch.setattr(effects, "_run_webhook", webhook)
    pool = _EffectPool([
        {"id": 1, "tenant_id": "acme", "kind": "webhook", "payload": {"url": "ok"}, "attempts": 2},
        {"id": 2, "tenant_id": "acme", "kind": "webhook", "payload": json.dumps({"url": "bad"}), "attempts": 1},
    ])
    assert asyncio.run(effects.run_due(pool)) == 2
    assert ran == ["ok", "bad"] and pool.claims == 3
    (done, done_args), (failed, failed_args) = pool.updates
    assert done == "done_at" and done_args == (1, 2)
    assert failed == "last_error" and failed_args[0] == 2 and failed_args[-1] == 1


def test_a_blocked_webhook_stops_but_a_dns_failure_is_retried(monkeypatch) -> None:
    from holon_common.connector_safety import ConnectorSafetyError

    effects = _load_effects(monkeypatch)

    async def webhook(payload):
        if payload["url"] == "dns":
            raise ConnectorSafetyError("host 'hooks.example' could not be resolved")
        raise ConnectorSafetyError("host '127.0.0.1' is not allowed for connectors")

    monkeypatch.setattr(effects, "_run_webhook", webhook)
    pool = _EffectPool([
        {"id": 1, "tenant_id": "acme", "kind": "webhook", "payload": {"url": "dns"}, "attempts": 1},
        {"id": 2, "tenant_id": "acme", "kind": "webhook", "payload": {"url": "blocked"}, "attempts": 1},
    ])
    assert asyncio.run(effects.run_due(pool)) == 2
    (dns, dns_args), (blocked, blocked_args) = pool.updates
    assert dns == "last_error" and dns_args[0] == 1 and dns_args[-1] == 1
    assert blocked == "done_at" and blocked_args[0] == 2 and blocked_args[-1] == 1


class _Registry:
    def __init__(self, holder, row=None):
        self.holder, self.row, self.executed, self.claims = holder, row, [], []

    def acquire(self):
        registry = self

        class _Acquire:
            async def __aenter__(self):
                return registry

            async def __aexit__(self, *exc):
                return False

        return _Acquire()

    def transaction(self):
        return self.acquire()

    async def fetchval(self, sql, *args):
        self.claims.append(args)
        return self.holder

    async def fetchrow(self, sql, *args):
        return self.row

    async def execute(self, sql, *args):
        self.executed.append("LOCK" if "advisory" in sql else sql.split()[0] + " " + sql.split()[2])


@pytest.mark.parametrize("holder", ["other-scorer", None])
def test_a_plugin_claims_its_function_name_only_within_its_tenant(monkeypatch, holder) -> None:
    from holon_common.plugin import PluginConflictError

    from app import plugin_sandbox, plugin_tenancy

    async def describe(entry_point, *, tenant_id):
        return {
            "manifest": {
                "name": "scorer", "version": "1.0.0", "plugin_type": "function", "function_name": "score",
                "entry_point": entry_point,
            },
            "checksum": "code",
        }

    async def registration(pool, tenant_id, name):
        return {"name": name}

    monkeypatch.setenv("HOLON_PLUGIN_ENTRY_PREFIXES", "plugins.")
    monkeypatch.setattr(plugin_sandbox, "describe", describe)
    monkeypatch.setattr(plugin_tenancy, "registration_for_tenant", registration)
    pool = _Registry(holder)
    call = plugin_tenancy.register(pool, "acme", entry_point="plugins.score:Scorer", expected_plugin_type="function")
    if holder:
        with pytest.raises(PluginConflictError, match="already claimed by active plugin 'other-scorer'"):
            asyncio.run(call)
        assert pool.executed == ["LOCK"]
    else:
        assert asyncio.run(call) == {"name": "scorer"}
        assert pool.executed == ["LOCK", "INSERT plugin_tenant"]
    assert pool.claims == [("acme", "function", "function_name", "score", "scorer")]


@pytest.mark.parametrize(("status", "refused"), [("active", True), ("disabled", False)])
def test_enabling_a_plugin_checks_its_claim(status, refused) -> None:
    from holon_common.plugin import PluginConflictError

    from app import plugin_tenancy

    row = {"plugin_type": "function", "manifest": '{"function_name": "score"}'}
    pool = _Registry("other-scorer", row)
    call = plugin_tenancy.set_tenant_status(pool, "acme", "scorer", status)
    if refused:
        with pytest.raises(PluginConflictError):
            asyncio.run(call)
        assert pool.executed == ["LOCK"]
    else:
        asyncio.run(call)
        assert pool.executed == ["LOCK", "UPDATE SET"]


def test_a_status_change_for_an_unregistered_plugin_does_nothing() -> None:
    from app import plugin_tenancy

    pool = _Registry(None, None)
    asyncio.run(plugin_tenancy.set_tenant_status(pool, "acme", "scorer", "active"))
    assert pool.executed == ["LOCK"]
