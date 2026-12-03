"""One declaration per registry: documents follow the writers, branches and
versions follow the declaration, and changes reach their subscribers."""

from __future__ import annotations

import asyncio
import inspect

import pytest

from app.ontology import events, governance, registry, versions
from app.ontology.errors import InvalidDefinition

pytestmark = pytest.mark.unit


def _parameters(fn) -> set[str]:
    return set(inspect.signature(inspect.unwrap(fn)).parameters) - {"pool", "tenant_id", "workspace_id"}


@pytest.mark.parametrize("entry", [r for r in registry.REGISTRIES if r.create is not None], ids=lambda r: r.key)
def test_documents_are_the_writers_parameters(entry) -> None:
    assert set(entry.create_document.model_fields) == _parameters(entry.create) - {entry.key_param}
    assert set(entry.update_document.model_fields) == _parameters(entry.update) - {entry.key_param}


def test_a_document_refuses_unknown_fields_and_requires_what_creation_needs() -> None:
    relations = registry.BY_RESOURCE_TYPE["relation_type"]
    with pytest.raises(InvalidDefinition, match="target_property"):
        relations.checked_create({"source_object_type": "Order", "target_object_type": "Customer"})
    with pytest.raises(InvalidDefinition, match="surprise"):
        relations.checked_update({"surprise": True})
    assert relations.checked_update({"cardinality": "one_to_one"})["cardinality"] == "one_to_one"


def test_every_branchable_registry_is_branchable_and_groups_and_sets_are_in() -> None:
    from app.ontology import resource_branching

    assert resource_branching.ALLOWED_RESOURCE_TYPES == set(registry.BY_RESOURCE_TYPE)
    assert {"object_type_group", "object_set", "action_type", "relation_type"} <= resource_branching.ALLOWED_RESOURCE_TYPES
    with pytest.raises(InvalidDefinition, match="unknown resource_type"):
        registry.by_resource_type("object_type")


def test_versions_snapshot_exactly_the_declared_registries() -> None:
    assert [r.key for r in versions._registries()] == [r.key for r in registry.REGISTRIES]


def test_stored_rows_become_creation_documents() -> None:
    relations = registry.BY_KEY["relation_types"]
    document = relations.document_from_row({
        "urn": "hl:acme:main:relation-type:Order.customer",
        "name": "Order.customer",
        "source_object_type_urn": "hl:acme:main:object-type:Order",
        "target_object_type_urn": "hl:acme:main:object-type:Customer",
        "mid_object_type_urn": None,
        "type_classes": '["core"]',
        "cardinality": "many_to_one",
        "target_property": "orders",
        "source_property": "customer_id",
    })
    assert document["source_object_type"] == "Order" and document["target_object_type"] == "Customer"
    assert document["type_classes"] == ["core"] and "urn" not in document and "mid_object_type" not in document
    sets = registry.BY_KEY["object_sets"]
    assert sets.document_from_row({"object_type_urn": "hl:acme:main:object-type:Order", "definition": {"all": []}})[
        "object_type"
    ] == "Order"


def test_missing_epoch_triggers_are_created_from_the_declaration() -> None:
    class _Pool:
        def __init__(self):
            self.created = []

        async def fetchval(self, sql, table, trigger):
            return table != "object_set"

        async def execute(self, sql):
            self.created.append(sql)

    pool = _Pool()
    assert asyncio.run(registry.ensure_epoch_triggers(pool)) == ["object_set"]
    assert pool.created == [
        "CREATE OR REPLACE TRIGGER holon_epoch_object_set AFTER INSERT OR UPDATE OR DELETE ON object_set "
        "FOR EACH ROW EXECUTE FUNCTION holon_bump_ontology_epoch()"
    ]


def test_changes_reach_subscribers_in_their_phase(monkeypatch) -> None:
    seen: list[tuple[str, str]] = []
    queued: dict[str, list] = {"before": [], "after": []}
    monkeypatch.setattr(governance, "before_commit", queued["before"].append)
    monkeypatch.setattr(governance, "after_commit", queued["after"].append)
    monkeypatch.setattr(events, "_handlers", type(events._handlers)(list))

    async def before(change):
        seen.append(("before", change.kind))

    async def after(change):
        seen.append(("after", change.kind))

    events.subscribe("relation_types", "before_commit", before)
    events.subscribe("relation_types", "before_commit", before)
    events.subscribe("relation_types", "after_commit", after)

    async def previous(arguments):
        return {"name": arguments["name"], "version": 1}

    @events.emits("relation_types", "updated", previous=previous)
    async def update(pool, *, tenant_id, workspace_id, name):
        return {"name": name, "version": 2}

    assert asyncio.run(update(None, tenant_id="acme", workspace_id="main", name="Order.customer"))["version"] == 2
    assert len(queued["before"]) == 1 and len(queued["after"]) == 1

    async def run_all():
        for step in queued["before"] + queued["after"]:
            await step()

    asyncio.run(run_all())
    assert seen == [("before", "updated"), ("after", "updated")]
    change = queued["before"][0].args[0]
    assert (change.previous, change.row, change.workspace_id) == (
        {"name": "Order.customer", "version": 1}, {"name": "Order.customer", "version": 2}, "main",
    )

    @events.emits("relation_types", "deleted")
    async def delete(pool, *, object_type_urn):
        return {"deleted": True}

    governance.set_ontology_workspace("sales")
    asyncio.run(delete(None, object_type_urn="hl:acme:main:object-type:Order"))
    deleted = queued["before"][-1].args[0]
    assert (deleted.row, deleted.tenant_id, deleted.workspace_id) == (None, "acme", "sales")
    events.unsubscribe_all()
    assert not events._handlers


def test_replayed_writes_queue_no_side_effects() -> None:
    class _Conn:
        def transaction(self):
            raise AssertionError("unused")

    hold = governance._Hold(governance.LockedPool(_Conn()))
    token = governance._held.set({"acme": hold})

    async def step():
        return None

    async def scenario():
        async with governance.replaying():
            governance.before_commit(step)
            governance.after_commit(step)
        governance.before_commit(step)

    try:
        asyncio.run(scenario())
    finally:
        governance._held.reset(token)
    assert hold.after_commit == [] and hold.before_commit == [step]
    with pytest.raises(RuntimeError, match="before_commit outside"):
        governance.before_commit(step)


async def _fake_create(pool, *, tenant_id, workspace_id, name, colour, size=1):
    pool.calls.append(("create", tenant_id, workspace_id, name, colour, size))
    return {"name": name}


async def _fake_update(pool, *, tenant_id, name, size=None):
    pool.calls.append(("update", tenant_id, name, size))
    return {"name": name}


class _Store:
    def __init__(self, existing=()):
        self.existing = set(existing)
        self.calls: list = []


async def _fake_get(pool, tenant_id, name):
    return {"name": name} if name in pool.existing else None


_THING = registry.Registry(
    "things", "thing", "name", resource_type="thing", get=_fake_get, create=_fake_create, update=_fake_update,
    replay_cleanup=("DELETE FROM thing_history WHERE tenant_id = $1 AND name = $2",),
)


def test_write_creates_or_updates_through_the_registry_writer() -> None:
    store = _Store()
    asyncio.run(_THING.write(store, tenant_id="acme", workspace_id="sales", name="a", definition={"colour": "red"}))
    store.existing.add("a")
    asyncio.run(_THING.write(store, tenant_id="acme", workspace_id="sales", name="a", definition={"size": 3}))
    assert store.calls == [("create", "acme", "sales", "a", "red", 1), ("update", "acme", "a", 3)]
    with pytest.raises(InvalidDefinition, match="colour"):
        _THING.checked_update({"colour": "blue"})


def test_replay_runs_the_writer_in_a_rolled_back_savepoint() -> None:
    class _Savepoint:
        def __init__(self, conn):
            self.conn = conn

        async def __aenter__(self):
            self.conn.events.append("savepoint")

        async def __aexit__(self, exc_type, exc, tb):
            self.conn.events.append(f"rollback:{exc_type.__name__}" if exc_type else "release")
            return False

    class _Conn:
        def __init__(self):
            self.events: list[str] = []
            self.calls: list = []
            self.existing: set = set()

        def transaction(self):
            return _Savepoint(self)

        async def execute(self, sql, *args):
            self.events.append(sql.split()[0] + " " + sql.split()[2])

    conn = _Conn()

    async def create(pool, *, tenant_id, workspace_id, name, colour, size=1):
        conn.events.append(f"create {name} in {workspace_id}")
        return {}

    thing = registry.Registry(
        "things", "thing", "name", resource_type="thing", get=_fake_get, create=create, update=_fake_update,
        replay_cleanup=_THING.replay_cleanup,
    )
    asyncio.run(registry.replay_create(
        conn, thing, tenant_id="acme", name="a",
        body={"urn": "hl:acme:sales:thing:a", "name": "a", "colour": '{"r": 1}', "size": "[2"},
    ))
    assert conn.events == [
        "savepoint", "DELETE thing", "DELETE thing_history", "create a in sales", "rollback:_ReplayDone",
    ]


def test_registries_without_writers_have_no_documents() -> None:
    object_types = registry.BY_KEY["object_types"]
    assert object_types.create_document is None and object_types.update_document is None
    assert registry.by_resource_type("relation_type") is registry.BY_KEY["relation_types"]
    mid = registry.BY_KEY["relation_types"].document_from_row({
        "source_object_type_urn": "hl:acme:main:object-type:A",
        "target_object_type_urn": "hl:acme:main:object-type:B",
        "mid_object_type_urn": "hl:acme:main:object-type:AB",
    })
    assert mid["mid_object_type"] == "AB"
