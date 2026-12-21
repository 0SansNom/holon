"""Cross-registry ontology rules: computed lifecycle, draft rebasing,
relation semantics, interface contracts, Value Type pinning."""

from __future__ import annotations

import asyncio
from datetime import date

import pytest

from app.ontology import (
    interface_contract,
    lifecycle,
    object_types,
    properties,
    publishing,
    publishing_validate_implements as implements,
    relation_type_validate as relations,
    typed_values,
    urns,
    value_types,
    versions,
)

pytestmark = pytest.mark.unit

T = "acme"


def _run(coro):
    return asyncio.run(coro)


def _ot_urn(name: str, workspace: str = "main") -> str:
    return f"hl:{T}:{workspace}:object-type:{name}"


# --- computed lifecycle ---


@pytest.mark.parametrize(
    ("own", "parents", "expected"),
    [
        ("active", ("active",), "active"),
        ("active", ("experimental",), "experimental"),
        ("active", ("deprecated",), "deprecated"),
        ("experimental", ("active",), "experimental"),
        ("deprecated", ("active",), "deprecated"),
        ("experimental", ("deprecated",), "deprecated"),
        (None, (), "experimental"),
    ],
)
def test_effective_lifecycle(own, parents, expected):
    assert lifecycle.effective_lifecycle(own, *parents) == expected


def test_property_lifecycle_is_computed_not_overwritten():
    parsed = object_types._with_effective_lifecycle({
        "lifecycle_status": "experimental",
        "property_mapping": {"email": "email", "old": "old", "plain": "plain"},
        "property_types": {
            "email": {"kind": "value_type", "value_type": "Email", "lifecycle_status": "active"},
            "old": {"lifecycle_status": "deprecated"},
            "plain": {"visibility": "hidden"},
        },
    })
    assert parsed["effective_property_lifecycle"] == {
        "email": "experimental",
        "old": "deprecated",
        "plain": "experimental",
    }
    assert parsed["property_types"]["email"]["lifecycle_status"] == "active"


def test_relation_effective_lifecycle_uses_joined_endpoints_only():
    joined = relations._row_to_dict({
        "lifecycle_status": "active", "mid_object_type_urn": None,
        "_source_status": "active", "_target_status": "deprecated", "_mid_status": None,
    })
    assert joined["effective_lifecycle_status"] == "deprecated"
    assert "_source_status" not in joined

    unjoined = relations._row_to_dict({"lifecycle_status": "active"})
    assert unjoined["effective_lifecycle_status"] == "active"


# --- drafts: staleness and three-way rebase ---


def test_stale_draft_is_refused():
    publishing._assert_draft_is_current("urn", {"version": 4, "base_version": 3}, 3)
    with pytest.raises(ValueError, match="predates base tracking"):
        publishing._assert_draft_is_current("urn", {"version": 4, "base_version": None}, 3)
    with pytest.raises(ValueError, match="rebase it first"):
        publishing._assert_draft_is_current("urn", {"version": 4, "base_version": 2}, 3)


def _fields(**overrides):
    base = {field: None for field in publishing._DRAFT_FIELDS}
    base.update(description="d", property_mapping={"id": "id"}, primary_key="id")
    base.update(overrides)
    return base


def test_three_way_merge_keeps_both_sides():
    base = _fields()
    ours = _fields(description="draft edit")
    theirs = _fields(property_mapping={"id": "id", "email": "email"})
    merged, conflicts = publishing.three_way_merge(base, ours, theirs)
    assert conflicts == []
    assert merged["description"] == "draft edit"
    assert merged["property_mapping"] == {"id": "id", "email": "email"}


def test_three_way_merge_keeps_an_explicit_clear():
    base = _fields(title_key="name", icon="star")
    ours = _fields(title_key=None, icon="star")
    theirs = _fields(title_key="name", icon="moon")
    merged, conflicts = publishing.three_way_merge(base, ours, theirs)
    assert conflicts == []
    assert merged["title_key"] is None
    assert merged["icon"] == "moon"


def test_three_way_merge_reports_conflicts():
    base = _fields(deprecation_deadline=date(2026, 1, 1))
    ours = _fields(description="mine", deprecation_deadline=date(2026, 1, 1))
    theirs = _fields(description="theirs", deprecation_deadline=date(2026, 1, 1))
    _, conflicts = publishing.three_way_merge(base, ours, theirs)
    assert conflicts == ["description"]


# --- relation semantics ---


def _storage(**kwargs):
    args = dict(
        storage_kind="foreign_key", cardinality="many_to_one", source_property="customer_id",
        join_dataset_urn=None, join_source_column=None, join_target_column=None,
        mid_object_type_urn=None, mid_source_property=None, mid_target_property=None,
    )
    args.update(kwargs)
    relations._validate_storage(**args)


def test_foreign_key_cardinality_must_match_key_on_source():
    _storage(cardinality="many_to_one")
    _storage(cardinality="one_to_one")
    for bad in ("one_to_many", "many_to_many"):
        with pytest.raises(ValueError, match="foreign_key storage"):
            _storage(cardinality=bad)


def test_self_relation_offers_both_directions():
    employee = _ot_urn("Employee")
    manager = {"source_object_type_urn": employee, "target_object_type_urn": employee, "cardinality": "many_to_one"}
    assert interface_contract.relation_traversals(manager, employee) == [("one", employee), ("many", employee)]


def test_relation_endpoints_compare_by_urn_not_name():
    rel = {
        "source_object_type_urn": _ot_urn("Order", "sales"),
        "target_object_type_urn": _ot_urn("Customer", "sales"),
        "cardinality": "many_to_one",
    }
    assert interface_contract.relation_traversals(rel, _ot_urn("Order", "support")) == []
    assert interface_contract.outbound_cardinality_from_relation(rel, _ot_urn("Order", "sales")) == "one"
    assert interface_contract.relation_other_endpoint(rel, _ot_urn("Customer", "sales")) == _ot_urn("Order", "sales")


# --- interface contracts ---


def _patch_registry(monkeypatch, *, object_types_list, relations_list, interface, actions=(), spts=None):
    from app.ontology import action_types, interfaces, object_types as ot_module, relation_types, shared_property_types

    async def _list_ots(pool, tenant_id):
        return object_types_list

    async def _list_rels(pool, tenant_id):
        return relations_list

    async def _contract(pool, tenant_id, name, overrides=None, override=None):
        return interface

    async def _expand(pool, tenant_id, names):
        return set(names)

    async def _list_actions(pool, tenant_id):
        return list(actions)

    async def _get_spt(pool, tenant_id, name):
        return (spts or {}).get(name)

    monkeypatch.setattr(ot_module, "list_object_types", _list_ots)
    monkeypatch.setattr(relation_types, "list_relation_types", _list_rels)
    monkeypatch.setattr(interfaces, "effective_interface_contract", _contract)
    monkeypatch.setattr(interfaces, "expand_implements", _expand)
    monkeypatch.setattr(action_types, "list_action_types", _list_actions)
    monkeypatch.setattr(shared_property_types, "get_shared_property_type", _get_spt)


def _contract(**overrides):
    contract = {"required_properties": [], "required_actions": [], "property_types": {}, "link_constraints": []}
    contract.update(overrides)
    return contract


def _validate(ot_urn, name="Employee", **kwargs):
    return _run(implements._validate_implements(
        None, tenant_id=T, object_type_name=name, object_type_urn=ot_urn,
        property_mapping=kwargs.pop("property_mapping", {"id": "id"}), implements=["Managed"], **kwargs,
    ))


def test_self_relation_satisfies_a_many_link_through_its_reverse_side(monkeypatch):
    employee = _ot_urn("Employee")
    _patch_registry(
        monkeypatch,
        object_types_list=[{"urn": employee, "name": "Employee", "implements": ["Managed"]}],
        relations_list=[{
            "name": "Employee.manager", "source_object_type_urn": employee,
            "target_object_type_urn": employee, "cardinality": "many_to_one",
        }],
        interface=_contract(link_constraints=[{
            "api_name": "reports", "target_kind": "object_type", "target": "Employee",
            "cardinality": "many", "required": True,
        }]),
    )
    _validate(employee, link_constraint_bindings={"Managed": {"reports": "Employee.manager"}})


def test_link_target_is_resolved_by_tenant_wide_name(monkeypatch):
    order = _ot_urn("Order")
    customer_elsewhere = _ot_urn("Customer", "other")
    supplier = _ot_urn("Supplier")
    _patch_registry(
        monkeypatch,
        object_types_list=[
            {"urn": order, "name": "Order"},
            {"urn": customer_elsewhere, "name": "Customer"},
            {"urn": supplier, "name": "Supplier"},
        ],
        relations_list=[
            {
                "name": "Order.customer", "source_object_type_urn": order,
                "target_object_type_urn": customer_elsewhere, "cardinality": "many_to_one",
            },
            {
                "name": "Order.supplier", "source_object_type_urn": order,
                "target_object_type_urn": supplier, "cardinality": "many_to_one",
            },
        ],
        interface=_contract(link_constraints=[{
            "api_name": "buyer", "target_kind": "object_type", "target": "Customer",
            "cardinality": "one", "required": True,
        }]),
    )
    _validate(order, name="Order", link_constraint_bindings={"Managed": {"buyer": "Order.customer"}})
    with pytest.raises(ValueError, match="requires target ObjectType"):
        _validate(order, name="Order", link_constraint_bindings={"Managed": {"buyer": "Order.supplier"}})


def test_shared_property_wrapping_the_value_type_satisfies_typed_binding(monkeypatch):
    employee = _ot_urn("Employee")
    _patch_registry(
        monkeypatch,
        object_types_list=[{"urn": employee, "name": "Employee"}],
        relations_list=[],
        interface=_contract(
            required_properties=["email"],
            property_types={"email": {"kind": "value_type", "value_type": "Email"}},
        ),
        spts={"work_email": {"api_name": "work_email", "value_type": "Email"}},
    )
    _validate(
        employee,
        property_mapping={"id": "id", "email": "email"},
        property_types={"email": {"kind": "shared_property_type", "shared_property_type": "work_email"}},
    )
    with pytest.raises(ValueError, match="must be typed as value_type"):
        _validate(
            employee,
            property_mapping={"id": "id", "email": "email"},
            property_types={"email": {"kind": "value_type", "value_type": "Text"}},
        )


def test_action_change_only_blocks_on_newly_broken_implementers(monkeypatch):
    calls = []

    async def _fake(pool, *, tenant_id, object_types, **overrides):
        calls.append(overrides)
        if overrides:
            return {"urn:a": "A breaks", "urn:legacy": "legacy already broken"}
        return {"urn:legacy": "legacy already broken"}

    monkeypatch.setattr(implements, "_revalidate_implementers", _fake)
    broken = _run(implements._newly_broken(
        None, tenant_id=T, object_types=[{"urn": "urn:a"}, {"urn": "urn:legacy"}], action_types=[],
    ))
    assert broken == ["A breaks"]


# --- Value Type pinning ---


class _FakeConn:
    def __init__(self, value_types, spts):
        self.value_types = value_types
        self.spts = spts

    async def fetchval(self, sql, tenant_id, name):
        return self.value_types.get(name)

    async def fetchrow(self, sql, tenant_id, name):
        if name not in self.spts:
            return None
        return {
            "api_name": name, "display_name": name.title(), "value_type": self.spts[name],
            "struct_properties": None, "render_hints": '["searchable"]', "aliases": [],
            "property_format": None, "visibility": "normal",
        }


def test_publish_pins_every_leaf_to_the_current_value_type_revision():
    conn = _FakeConn({"Email": 3, "Zip": 1}, {"work_email": "Email"})
    property_types = {
        "email": {"kind": "value_type", "value_type": "Email", "value_type_version": 1},
        "alt": {"kind": "shared_property_type", "shared_property_type": "work_email"},
        "address": {"kind": "struct", "properties": {"zip": {"kind": "value_type", "value_type": "Zip"}}},
        "tags": {"kind": "array", "element": {"kind": "value_type", "value_type": "Gone", "value_type_version": 2}},
        "flag": {"visibility": "hidden"},
    }
    pinned = _run(value_types.pin_value_type_versions(conn, T, property_types))
    assert pinned["email"]["value_type_version"] == 3
    assert pinned["alt"]["value_type_version"] == 3
    assert pinned["alt"]["shared_property_pin"]["value_type"] == "Email"
    assert pinned["alt"]["shared_property_pin"]["render_hints"] == ["searchable"]
    assert pinned["address"]["properties"]["zip"]["value_type_version"] == 1
    assert "value_type_version" not in pinned["tags"]["element"]
    assert pinned["flag"] == {"visibility": "hidden"}
    assert property_types["email"]["value_type_version"] == 1


def test_runtime_validation_uses_the_pinned_revision(monkeypatch):
    live = {"name": "Code", "base_type": "string", "format_regex": "^[A-Z]{3}$", "constraints": [], "format_regex_match": "full"}
    revision = {**live, "format_regex": "^[A-Z]{2}$"}

    async def _get_live(pool, tenant_id, name):
        return live

    async def _get_revision(pool, tenant_id, name, version):
        return revision if version == 1 else None

    monkeypatch.setattr(value_types, "get_value_type", _get_live)
    monkeypatch.setattr(value_types, "get_value_type_revision", _get_revision)

    pinned_rule = {"kind": "value_type", "value_type": "Code", "value_type_version": 1}
    assert _run(typed_values.validate_typed_property_value(None, T, pinned_rule, "AB", property_name="code")) is None
    assert _run(typed_values.validate_typed_property_value(None, T, pinned_rule, "ABC", property_name="code"))
    unpinned = {"kind": "value_type", "value_type": "Code"}
    assert _run(typed_values.validate_typed_property_value(None, T, unpinned, "ABC", property_name="code")) is None


# --- governance lock ---


class _Transaction:
    def __init__(self, pool):
        self.pool = pool

    async def start(self):
        self.pool.events.append("begin")

    async def commit(self):
        self.pool.events.append("commit")

    async def rollback(self):
        self.pool.events.append("rollback")


class _LockPool:
    """Fake pool: one tenant lock, counts connections in use, logs the
    transaction the lock's connection holds."""

    def __init__(self, busy_attempts: int):
        self.busy_attempts = busy_attempts
        self.in_use = 0
        self.max_in_use = 0
        self.unlocked = False
        self.events: list[str] = []

    def transaction(self):
        return _Transaction(self)

    async def acquire(self):
        self.in_use += 1
        self.max_in_use = max(self.max_in_use, self.in_use)
        return self

    async def release(self, conn):
        self.in_use -= 1

    async def fetchval(self, sql, key):
        if self.busy_attempts:
            self.busy_attempts -= 1
            return False
        return True

    async def execute(self, sql, key):
        self.unlocked = "unlock" in sql


def test_lock_waiters_give_their_connection_back(monkeypatch):
    from app.ontology import governance

    monkeypatch.setattr(governance, "_FIRST_BACKOFF", 0)
    monkeypatch.setattr(versions, "record_ontology_version", lambda conn, tenant_id, **kw: asyncio.sleep(0))
    pool = _LockPool(busy_attempts=3)

    async def _use():
        async with governance.ontology_write_lock(pool, T):
            assert pool.in_use == 1

    _run(_use())
    assert pool.max_in_use == 1
    assert pool.in_use == 0
    assert pool.unlocked


def test_lock_gives_up_after_the_deadline(monkeypatch):
    from app.ontology import governance

    monkeypatch.setattr(governance, "_FIRST_BACKOFF", 0)
    pool = _LockPool(busy_attempts=10**6)

    async def _use():
        async with governance.ontology_write_lock(pool, T, wait_seconds=0):
            pass

    with pytest.raises(governance.OntologyBusyError, match="retry shortly"):
        _run(_use())
    assert pool.in_use == 0


def test_value_type_repin_alone_is_not_a_conflict():
    base = _fields(property_types={"email": {"kind": "value_type", "value_type": "Email", "value_type_version": 1}})
    theirs = _fields(property_types={"email": {"kind": "value_type", "value_type": "Email", "value_type_version": 2}})
    ours = _fields(property_types={
        "email": {"kind": "value_type", "value_type": "Email", "value_type_version": 1},
        "phone": {"kind": "value_type", "value_type": "Phone"},
    })
    merged, conflicts = publishing.three_way_merge(base, ours, theirs)
    assert conflicts == []
    assert set(merged["property_types"]) == {"email", "phone"}


# --- properties as one thing ---


def _definition():
    return {
        "property_mapping": {"id": "order_id", "total": "amount", "lines": "lines_json"},
        "derived_properties": {
            "line_count": {"kind": "struct_reducer", "property": "lines", "reducer": "count"},
            "customer_total": {"kind": "link_aggregate", "path": ["customer"], "aggregate": "sum", "property": "total"},
        },
        "property_types": {"total": {"kind": "value_type", "value_type": "Money", "lifecycle_status": "deprecated"}},
        "property_formats": {"total": {"kind": "currency", "currency": "EUR"}},
        "conditional_formats": {"id": [{"condition": {"type": "number-range", "min": 1}, "compareTo": {"kind": "property", "property": "total"}}]},
        "interface_property_bindings": {"Billable": {"amount": "total", "label": "id"}},
        "column_classification": {"amount": "confidential"},
        "primary_key": "id",
        "title_key": "total",
        "lifecycle_status": "active",
    }


def test_property_view_joins_every_map():
    view = {p["name"]: p for p in properties.property_view(_definition())}
    assert list(view) == ["id", "total", "lines", "line_count", "customer_total"]
    total = view["total"]
    assert total["kind"] == "mapped" and total["column"] == "amount"
    assert total["format"] == {"kind": "currency", "currency": "EUR"}
    assert total["classification"] == "confidential"
    assert total["lifecycle_status"] == "deprecated"
    assert total["effective_lifecycle_status"] == "deprecated"
    assert total["is_title_key"] and not total["is_primary_key"]
    assert view["id"]["is_primary_key"] and len(view["id"]["conditional_formats"]) == 1
    assert view["line_count"]["kind"] == "derived" and view["line_count"]["column"] is None
    assert view["line_count"]["classification"] is None


def test_rename_rekeys_every_map_and_internal_reference():
    renamed = properties.rename_property_fields(_definition(), "total", "grand_total")
    assert renamed["property_mapping"] == {"id": "order_id", "grand_total": "amount", "lines": "lines_json"}
    assert "grand_total" in renamed["property_types"] and "total" not in renamed["property_types"]
    assert "grand_total" in renamed["property_formats"]
    assert renamed["conditional_formats"]["id"][0]["compareTo"]["property"] == "grand_total"
    assert renamed["interface_property_bindings"]["Billable"] == {"amount": "grand_total", "label": "id"}
    assert renamed["title_key"] == "grand_total"
    # A link_aggregate's property lives on the related ObjectType.
    assert renamed["derived_properties"]["customer_total"]["property"] == "total"


def test_rename_follows_struct_reducer_and_keys():
    d = _definition()
    d["interface_property_bindings"] = {"Billable": {"street": "lines.street"}, "Bad": "nope"}
    renamed = properties.rename_property_fields(d, "lines", "items")
    assert renamed["derived_properties"]["line_count"]["property"] == "items"
    assert renamed["interface_property_bindings"] == {"Billable": {"street": "items.street"}, "Bad": "nope"}
    assert properties.rename_property_fields(d, "id", "key")["primary_key"] == "key"
    assert properties.rename_property_fields(d, "line_count", "n")["derived_properties"]["n"]["reducer"] == "count"
    assert properties.rename_property_fields({"property_mapping": {"a": "a"}, "property_types": None}, "a", "b")["property_types"] is None


def test_rename_refuses_unknown_clashing_or_malformed_names():
    with pytest.raises(ValueError, match="unknown property"):
        properties.rename_property_fields(_definition(), "nope", "x")
    with pytest.raises(ValueError, match="already exists"):
        properties.rename_property_fields(_definition(), "total", "id")
    with pytest.raises(ValueError, match="invalid property name"):
        properties.rename_property_fields(_definition(), "total", "a:b")


def test_mapped_and_derived_names_must_not_overlap():
    properties.assert_unique_property_names({"a": "a"}, {"b": "x"})
    with pytest.raises(ValueError, match="both mapped and derived"):
        properties.assert_unique_property_names({"a": "a"}, {"a": "x"})


@pytest.mark.parametrize("name", ["Customer", "order_line", "v2.Order", "a-b"])
def test_definition_names_accepted(name):
    assert urns.validate_definition_name(name, kind="ObjectType") == name


@pytest.mark.parametrize("name", ["", "_x", "a:b", "a@1", "a b", "x" * 129, None])
def test_definition_names_that_would_break_urns_are_refused(name):
    with pytest.raises(ValueError, match="invalid ObjectType name"):
        urns.validate_definition_name(name, kind="ObjectType")


def test_source_dataset_urn_of_the_callers_tenant_is_accepted():
    urn = f"hl:{T}:main:dataset:orders"
    assert urns.validate_source_dataset_urn(urn, tenant_id=T) == urn


@pytest.mark.parametrize(
    ("urn", "message"),
    [
        ("hl:globex:main:dataset:orders", "does not belong to tenant"),
        ("orders", "invalid source_dataset_urn"),
        (None, "invalid source_dataset_urn"),
    ],
)
def test_source_dataset_urn_outside_the_callers_tenant_is_refused(urn, message):
    with pytest.raises(urns.InvalidDefinition, match=message):
        urns.validate_source_dataset_urn(urn, tenant_id=T)


# --- whole-ontology versions ---


def test_snapshot_diff_reports_added_removed_and_changed_fields():
    old = {"object_types": {"Order": {"description": "a", "version": 1}, "Gone": {}}, "interfaces": {}}
    new = {"object_types": {"Order": {"description": "b", "version": 2}, "Customer": {}}, "interfaces": {}}
    assert versions.diff_snapshots(old, new) == {
        "object_types": {"added": ["Customer"], "removed": ["Gone"], "changed": {"Order": ["description", "version"]}},
    }
    assert versions.diff_snapshots(None, {"value_types": {"Email": {}}}) == {
        "value_types": {"added": ["Email"], "removed": [], "changed": {}},
    }
    assert versions.diff_snapshots(new, new) == {}
    assert versions.diff_snapshots(old, new, with_values=True)["object_types"]["changed"] == {
        "Order": {"description": {"before": "a", "after": "b"}, "version": {"before": 1, "after": 2}},
    }


def test_content_hash_ignores_key_order():
    assert versions.content_hash({"a": {"x": 1, "y": 2}}) == versions.content_hash({"a": {"y": 2, "x": 1}})
    manifest = versions.manifest_of({"object_types": {"Order": {"x": 1}}, "interfaces": {}})
    assert manifest == {"object_types": {"Order": versions.content_hash({"x": 1})}, "interfaces": {}}
    assert versions.content_hash({"a": 1}) != versions.content_hash({"a": 2})


def test_lock_is_reentrant_and_records_once_inside_the_transaction(monkeypatch):
    from app.ontology import governance

    pool = _LockPool(busy_attempts=0)

    async def _record(conn, tenant_id, **kwargs):
        pool.events.append(f"record {tenant_id}")

    monkeypatch.setattr(versions, "record_ontology_version", _record)

    async def _use():
        async with governance.ontology_write_lock(pool, T) as outer:
            async with governance.ontology_write_lock(pool, T) as inner:
                assert pool.in_use == 1 and inner is outer
            assert pool.events == ["begin"]

    _run(_use())
    assert pool.events == ["begin", f"record {T}", "commit"] and pool.in_use == 0


def test_failed_write_rolls_back_records_nothing_and_drops_the_cache(monkeypatch):
    from app.ontology import definition_cache, governance

    pool = _LockPool(busy_attempts=0)
    recorded: list[str] = []
    after: list[str] = []

    async def _record(conn, tenant_id, **kwargs):
        recorded.append(tenant_id)

    async def _after():
        after.append("ran")

    monkeypatch.setattr(versions, "record_ontology_version", _record)
    definition_cache.put(definition_cache.object_type_name_key(T, "Read"), "inside the transaction")

    async def _use():
        async with governance.ontology_write_lock(pool, T):
            governance.after_commit(_after)
            raise ValueError("refused")

    with pytest.raises(ValueError, match="refused"):
        _run(_use())
    assert recorded == [] and after == [] and pool.events == ["begin", "rollback"]
    assert not definition_cache.has(definition_cache.object_type_name_key(T, "Read"))


def test_a_write_whose_version_cannot_be_recorded_is_rolled_back(monkeypatch):
    from app.ontology import governance

    pool = _LockPool(busy_attempts=0)

    async def _boom(conn, tenant_id, **kwargs):
        raise RuntimeError("db down")

    monkeypatch.setattr(versions, "record_ontology_version", _boom)

    async def _use():
        async with governance.ontology_write_lock(pool, T):
            return "ok"

    with pytest.raises(RuntimeError, match="db down"):
        _run(_use())
    assert pool.events == ["begin", "rollback"] and pool.unlocked


def test_after_commit_steps_run_once_committed_and_unlocked(monkeypatch):
    from app.ontology import governance

    pool = _LockPool(busy_attempts=0)

    async def _record(conn, tenant_id, **kwargs):
        return None

    async def _step():
        pool.events.append(f"after, locked={governance.locked_pool(T) is not None}")

    async def _failing():
        raise RuntimeError("catalog down")

    monkeypatch.setattr(versions, "record_ontology_version", _record)

    async def _use():
        async with governance.ontology_write_lock(pool, T):
            governance.after_commit(_failing)
            governance.after_commit(_step)

    _run(_use())
    assert pool.events == ["begin", "commit", "after, locked=False"]
    with pytest.raises(RuntimeError, match="outside a governed write"):
        governance.after_commit(_step)


def test_governed_functions_write_on_the_lock_connection(monkeypatch):
    from app.ontology import governance

    pool = _LockPool(busy_attempts=0)
    seen = {}

    async def _record(conn, tenant_id, **kwargs):
        return None

    monkeypatch.setattr(versions, "record_ontology_version", _record)

    @governance.governed
    async def write(pool, *, tenant_id):
        seen["pool"] = pool
        async with pool.acquire() as conn:
            seen["conn"] = conn
        return "written"

    assert _run(write(pool, tenant_id=T)) == "written"
    assert isinstance(seen["pool"], governance.LockedPool) and seen["conn"] is pool


def test_governed_resolves_the_tenant_from_arguments(monkeypatch):
    from app.ontology import governance

    seen: list[str] = []

    class _Lock:
        def __init__(self, pool, tenant_id):
            seen.append(tenant_id)

        async def __aenter__(self):
            return None

        async def __aexit__(self, *exc):
            return False

    monkeypatch.setattr(governance, "ontology_write_lock", _Lock)

    @governance.governed
    async def by_tenant(pool, tenant_id, name):
        return name

    @governance.governed
    async def by_urn(pool, urn):
        return urn

    assert _run(by_tenant("pool", "globex", name="x")) == "x"
    _run(by_urn("pool", urn=_ot_urn("Order")))
    assert seen == ["globex", T]


def test_lock_probe_failure_gives_the_connection_back():
    from app.ontology import governance

    class _Broken(_LockPool):
        async def fetchval(self, sql, key):
            raise ConnectionError("gone")

    pool = _Broken(busy_attempts=0)

    async def _use():
        async with governance.ontology_write_lock(pool, T):
            pass

    with pytest.raises(ConnectionError):
        _run(_use())
    assert pool.in_use == 0



def test_lock_hold_does_not_outlive_the_lock(monkeypatch):
    from app.ontology import governance

    monkeypatch.setattr(versions, "record_ontology_version", lambda conn, tenant_id, **kw: asyncio.sleep(0))
    pool = _LockPool(busy_attempts=0)
    leaked = {}

    async def _use():
        async with governance.ontology_write_lock(pool, T):
            leaked["held"] = governance._held.get()
        # A task spawned inside the write still sees the hold, but inactive.
        assert not leaked["held"][T].active

    _run(_use())


def test_waiters_are_served_in_arrival_order(monkeypatch):
    from app.ontology import governance

    monkeypatch.setattr(versions, "record_ontology_version", lambda conn, tenant_id, **kw: asyncio.sleep(0))
    pool = _LockPool(busy_attempts=0)
    order: list[int] = []

    async def _writer(i: int):
        async with governance.ontology_write_lock(pool, T):
            order.append(i)
            await asyncio.sleep(0)

    async def _all():
        await asyncio.gather(*(_writer(i) for i in range(5)))

    _run(_all())
    assert order == [0, 1, 2, 3, 4] and pool.max_in_use == 1


def test_busy_lock_is_a_503_with_retry_after(monkeypatch):
    from app.ontology import governance

    error = governance.OntologyBusyError()
    assert error.status_code == 503 and error.headers == {"Retry-After": str(governance.RETRY_AFTER_SECONDS)}

    async def _blocked():
        local = governance._local_lock(T)
        await local.acquire()
        try:
            async with governance.ontology_write_lock(_LockPool(busy_attempts=0), T, wait_seconds=0.01):
                pass
        finally:
            local.release()

    with pytest.raises(governance.OntologyBusyError):
        _run(_blocked())


def test_actor_defaults_to_system():
    from app.ontology import governance

    async def _check():
        assert governance.current_actor() == governance.SYSTEM_ACTOR
        governance.set_ontology_actor("hl:acme:global:user:msmith")
        return governance.current_actor()

    assert _run(_check()) == "hl:acme:global:user:msmith"


def test_merge_is_per_key_inside_property_maps():
    base = _fields(property_mapping={"id": "id", "a": "a"}, property_formats={"a": {"kind": "numeric"}})
    ours = _fields(property_mapping={"id": "id", "a": "a", "b": "b"}, property_formats={"a": {"kind": "numeric"}})
    theirs = _fields(property_mapping={"id": "id", "a": "a", "c": "c"}, property_formats={})
    merged, conflicts = publishing.three_way_merge(base, ours, theirs)
    assert conflicts == []
    assert merged["property_mapping"] == {"id": "id", "a": "a", "b": "b", "c": "c"}
    assert merged["property_formats"] == {}
    ours = _fields(property_mapping={"id": "id", "a": "x"})
    theirs = _fields(property_mapping={"id": "id", "a": "y"})
    _, conflicts = publishing.three_way_merge(base, ours, theirs)
    assert conflicts == ["property_mapping.a"]


def test_rename_composition_and_primary_key_column():
    assert properties.compose_renames({}, "total", "amount") == {"total": "amount"}
    assert properties.compose_renames({"total": "amount"}, "amount", "sum") == {"total": "sum"}
    assert properties.compose_renames({"total": "amount"}, "amount", "total") == {}
    definition = {"primary_key": "key", "property_mapping": '{"key": "order_id"}'}
    assert properties.primary_key_column(definition) == "order_id"
    assert properties.primary_key_column({"property_mapping": {}}) == "id"


def test_renames_are_checked_against_live_and_draft():
    current = {"property_mapping": {"id": "id", "total": "amount"}}
    draft = {"property_mapping": {"id": "id", "grand_total": "amount"}, "renamed_properties": {"total": "grand_total"}}
    assert publishing._validated_renames(current, draft, {}) == {"total": "grand_total"}
    stale = {**draft, "property_mapping": {"id": "id", "total": "amount", "grand_total": "amount"}}
    with pytest.raises(ValueError, match="no longer matches"):
        publishing._validated_renames(current, stale, {})
    assert publishing._rename_head("total.cents", {"total": "grand_total"}) == "grand_total.cents"
    assert publishing._rename_head("other", {"total": "grand_total"}) == "other"
    assert publishing._rename_head(None, {"total": "grand_total"}) is None


def test_successful_recording_uses_the_request_actor(monkeypatch):
    from app.ontology import governance

    calls: list[tuple] = []

    async def _record(conn, tenant_id, *, actor_urn):
        calls.append((tenant_id, actor_urn))

    monkeypatch.setattr(versions, "record_ontology_version", _record)

    async def _use():
        governance.set_ontology_actor("hl:acme:global:user:msmith")
        async with governance.ontology_write_lock(_LockPool(busy_attempts=0), T):
            pass

    _run(_use())
    assert calls == [(T, "hl:acme:global:user:msmith")]


def test_the_locked_pool_forwards_to_the_lock_connection(monkeypatch):
    from app.ontology import governance

    class _Conn:
        def __init__(self):
            self.calls = []

        def __getattr__(self, name):
            async def call(*args, **kwargs):
                self.calls.append(name)
                return name
            return call

        def transaction(self, **kwargs):
            self.calls.append("transaction")
            return "tx"

    conn = _Conn()
    db = governance.LockedPool(conn)

    async def _use():
        for name in ("execute", "executemany", "fetch", "fetchrow", "fetchval"):
            assert await getattr(db, name)("SELECT 1") == name
        assert db.transaction() == "tx"

    _run(_use())
    assert conn.calls == ["execute", "executemany", "fetch", "fetchrow", "fetchval", "transaction"]

    async def _other_tenant():
        async with governance.ontology_write_lock(db, "globex"):
            pass

    with pytest.raises(RuntimeError, match="cannot lock globex"):
        _run(_other_tenant())


def test_before_commit_steps_run_last_inside_the_write_and_can_roll_it_back(monkeypatch):
    from app.ontology import governance

    async def _record(conn, tenant_id, **kwargs):
        pool.events.append("record")

    monkeypatch.setattr(versions, "record_ontology_version", _record)

    pool = _LockPool(busy_attempts=0)

    async def _parent():
        pool.events.append("authz parent")

    async def _write():
        async with governance.ontology_write_lock(pool, T):
            governance.before_commit(_parent)
            pool.events.append("write")

    _run(_write())
    assert pool.events == ["begin", "write", "authz parent", "record", "commit"]

    pool = _LockPool(busy_attempts=0)

    async def _spicedb_down():
        raise RuntimeError("spicedb down")

    async def _refused():
        async with governance.ontology_write_lock(pool, T):
            governance.before_commit(_spicedb_down)

    with pytest.raises(RuntimeError, match="spicedb down"):
        _run(_refused())
    assert pool.events == ["begin", "rollback"]
