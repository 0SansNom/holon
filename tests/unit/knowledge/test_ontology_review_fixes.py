"""Value Type range bounds and format timeouts, cache drop on a failed
commit, and Shared Property Type detach formats."""

from __future__ import annotations

import asyncio

import pytest

from app.ontology import definition_cache, governance, shared_property_detach, value_type_validate, versions

pytestmark = pytest.mark.unit

T = "acme"


def _value_type(base_type: str, constraints: list, **extra) -> dict:
    return {"name": "V", "base_type": base_type, "constraints": constraints, **extra}


@pytest.mark.parametrize(
    "base_type,bound,message",
    [
        ("integer", "5", "must be a number"),
        ("integer", True, "must be a number"),
        ("string", -1, "non-negative integer length"),
        ("string", 2.5, "non-negative integer length"),
        ("date", 20240101, "ISO-8601 date string"),
        ("timestamp", "yesterday", "not a valid ISO-8601 timestamp"),
    ],
)
def test_range_bounds_must_compare_with_the_base_type(base_type, bound, message):
    with pytest.raises(ValueError, match=message):
        value_type_validate._validate_constraints(base_type, [{"kind": "range", "min": bound}])


def test_range_min_above_max_is_refused():
    with pytest.raises(ValueError, match="greater than 'max'"):
        value_type_validate._validate_constraints("integer", [{"kind": "range", "min": 5, "max": 1}])


def test_timestamp_range_compares_instants_not_text():
    row = _value_type("timestamp", [{"kind": "range", "max": "2024-01-01T12:00:00+00:00"}])
    assert value_type_validate.validate_value("2024-01-01T13:00:00+02:00", row) is None
    assert value_type_validate.validate_value("2024-01-01T11:00:00-02:00", row)
    assert value_type_validate.validate_value("2024-01-01T11:00:00", row) is None


def test_a_stored_bound_of_the_wrong_type_is_a_message_not_a_crash():
    row = _value_type("integer", [{"kind": "range", "min": "5"}])
    assert "cannot be compared" in value_type_validate.validate_value(3, row)


def test_a_slow_format_regex_is_reported_not_run_forever(monkeypatch):
    monkeypatch.setattr(value_type_validate, "FORMAT_REGEX_TIMEOUT_SECONDS", 0.01)
    row = _value_type("string", [], format_regex=r"(a|aa)+$")
    assert "took too long" in value_type_validate.validate_value("a" * 60 + "!", row)
    assert value_type_validate.validate_value("aaa", _value_type("string", [], format_regex=r"a+")) is None


class _Transaction:
    def __init__(self, events: list[str], fail_commit: bool):
        self.events = events
        self.fail_commit = fail_commit

    async def start(self):
        self.events.append("begin")

    async def commit(self):
        self.events.append("commit")
        if self.fail_commit:
            raise RuntimeError("deferred constraint")

    async def rollback(self):
        self.events.append("rollback")


class _Pool:
    def __init__(self, fail_commit: bool):
        self.events: list[str] = []
        self.fail_commit = fail_commit

    def transaction(self):
        return _Transaction(self.events, self.fail_commit)

    async def acquire(self):
        return self

    async def release(self, conn):
        pass

    async def fetchval(self, sql, key):
        return True

    async def execute(self, sql, key):
        pass


def test_a_failed_commit_drops_the_tenant_cache(monkeypatch):
    monkeypatch.setattr(versions, "record_ontology_version", lambda conn, tenant_id, **kw: asyncio.sleep(0))
    dropped: list[str] = []
    monkeypatch.setattr(definition_cache, "drop_tenant", dropped.append)
    pool = _Pool(fail_commit=True)

    async def _use():
        async with governance.ontology_write_lock(pool, T):
            pass

    with pytest.raises(RuntimeError, match="deferred constraint"):
        asyncio.run(_use())
    assert dropped == [T]
    assert pool.events == ["begin", "commit"]


def test_detached_formats_keep_explicit_ones_and_inherit_the_spt_format():
    property_types = {
        "price": {"kind": "shared_property_type", "shared_property_type": "Money"},
        "cost": {"kind": "shared_property_type", "shared_property_type": "Money"},
        "name": {"kind": "value_type", "value_type": "Text"},
    }
    spt = {"api_name": "Money", "value_type": "Decimal", "property_format": {"kind": "currency", "currency": "EUR"}}
    formats = shared_property_detach._detached_formats(
        property_types, '{"cost": {"kind": "numeric"}}', "Money", spt
    )
    assert formats == {"cost": {"kind": "numeric"}, "price": {"kind": "currency", "currency": "EUR"}}


def test_inlining_a_shared_property_keeps_local_settings_and_pins():
    spt = {"api_name": "amount", "value_type": "money_v2", "render_hints": ["sortable"], "visibility": "prominent"}
    pinned_body = {"api_name": "amount", "value_type": "money", "render_hints": [], "visibility": "normal"}
    property_types = {
        "total": {
            "kind": "shared_property_type",
            "shared_property_type": "amount",
            "shared_property_pin": pinned_body,
            "value_type_version": 3,
            "editable": False,
            "required": True,
        },
        "lines": {
            "kind": "array",
            "element": {"kind": "shared_property_type", "shared_property_type": "amount", "value_type_version": 3},
        },
        "draft_only": {"kind": "shared_property_type", "shared_property_type": "amount"},
    }

    detached = shared_property_detach._detach_spt_from_property_types(property_types, "amount", spt)

    assert detached["total"] == {
        "kind": "value_type",
        "value_type": "money",
        "render_hints": [],
        "value_type_version": 3,
        "editable": False,
        "required": True,
    }
    assert detached["lines"]["element"] == {"kind": "value_type", "value_type": "money_v2", "value_type_version": 3}
    assert detached["draft_only"] == {
        "kind": "value_type",
        "value_type": "money_v2",
        "visibility": "prominent",
        "render_hints": ["sortable"],
    }


def test_a_struct_shared_property_inlines_as_an_array_element_not_a_field():
    struct_spt = {"api_name": "address", "struct_properties": {"city": {"kind": "value_type", "value_type": "text"}}}
    reference = {"kind": "shared_property_type", "shared_property_type": "address"}
    array = {"kind": "array", "element": dict(reference)}
    assert shared_property_detach._detach_spt_from_rule(array, "address", struct_spt)["element"] == {
        "kind": "struct",
        "properties": {"city": {"kind": "value_type", "value_type": "text"}},
    }
    struct = {"kind": "struct", "properties": {"home": dict(reference)}}
    with pytest.raises(shared_property_detach.InvalidDefinition):
        shared_property_detach._detach_spt_from_rule(struct, "address", struct_spt)


def test_rollback_undoes_external_writes_under_the_lock(monkeypatch):
    events = []

    class _Tx:
        async def start(self):
            pass

        async def commit(self):
            raise RuntimeError("commit failed")

        async def rollback(self):
            events.append("rollback")

    class _Conn:
        def transaction(self):
            return _Tx()

        async def execute(self, sql, *args):
            if "advisory_unlock" in sql:
                events.append("unlock")

    class _Pool:
        async def release(self, conn):
            pass

    async def acquire(pool, key, deadline):
        return _Conn()

    async def record(conn, tenant_id, *, actor_urn):
        pass

    async def undo_ok():
        events.append("undo")

    async def undo_broken():
        raise RuntimeError("spicedb down")

    monkeypatch.setattr(governance, "_acquire", acquire)
    monkeypatch.setattr(versions, "record_ontology_version", record)

    async def run():
        with pytest.raises(RuntimeError, match="commit failed"):
            async with governance.ontology_write_lock(_Pool(), "acme"):
                governance.on_rollback(undo_ok)
                governance.on_rollback(undo_broken)

    asyncio.run(run())
    assert events == ["undo", "unlock"]

    class _DeadTx(_Tx):
        async def rollback(self):
            raise ConnectionError("connection lost")

    class _DeadConn(_Conn):
        def transaction(self):
            return _DeadTx()

    async def acquire_dead(pool, key, deadline):
        return _DeadConn()

    monkeypatch.setattr(governance, "_acquire", acquire_dead)
    events.clear()

    async def run_dead():
        with pytest.raises(ConnectionError):
            async with governance.ontology_write_lock(_Pool(), "acme"):
                governance.on_rollback(undo_ok)
                raise ValueError("write failed")

    asyncio.run(run_dead())
    assert events == ["undo", "unlock"]
    with pytest.raises(RuntimeError):
        governance.on_rollback(undo_ok)
