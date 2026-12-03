"""The ontology's registries, declared once.

Each entry says where a registry is stored (for versions and the epoch
trigger), how it is read and written, and what its definition document is.
The document is generated from the registry's own write function, so the
fields a route, a branch, or a restore pass are the writer's parameters and
cannot drift from them.

- `versions` snapshots and restores every registry listed here, and a
  restore replays each restored definition through its own `create`;
- branches (`resource_branching`) work for every registry with a
  `resource_type`;
- `ensure_epoch_triggers` gives every table here the ontology clock.
"""

from __future__ import annotations

import inspect
import typing
from dataclasses import dataclass, field
from functools import cached_property
from typing import Any, Awaitable, Callable, Optional

from pydantic import BaseModel, ConfigDict, ValidationError, create_model

from . import action_types, interfaces, markings, object_sets, object_type_groups, object_types
from . import relation_types, shared_property_types, value_types
from .errors import InvalidDefinition
from .urns import local_name, workspace_of

_CONTEXT = ("pool", "tenant_id", "workspace_id")


def _decode(value: Any) -> Any:
    import json

    if isinstance(value, str) and value[:1] in ("[", "{"):
        try:
            return json.loads(value)
        except ValueError:
            return value
    return value


def document_model(fn: Callable, *, model_name: str, key: Optional[str]) -> type[BaseModel]:
    """A Pydantic model of `fn`'s parameters, less the context ones and the
    registry key: unknown fields are refused, required ones required."""
    target = inspect.unwrap(fn)
    hints = typing.get_type_hints(target)
    fields: dict[str, Any] = {}
    for parameter in inspect.signature(target).parameters.values():
        if parameter.name in _CONTEXT or parameter.name == key:
            continue
        default = ... if parameter.default is inspect.Parameter.empty else parameter.default
        fields[parameter.name] = (hints.get(parameter.name, Any), default)
    return create_model(model_name, __config__=ConfigDict(extra="forbid"), **fields)


def _validated(model: type[BaseModel], definition: dict, what: str) -> dict:
    try:
        return model.model_validate(definition).model_dump()
    except ValidationError as exc:
        problems = "; ".join(
            f"{'.'.join(str(p) for p in error['loc']) or what}: {error['msg']}" for error in exc.errors()
        )
        raise InvalidDefinition(f"{what}: {problems}") from exc


@dataclass(frozen=True)
class Registry:
    key: str
    table: str
    key_column: str
    excluded: tuple[str, ...] = ()
    resource_type: Optional[str] = None
    get: Optional[Callable[..., Awaitable[Optional[dict]]]] = None
    create: Optional[Callable[..., Awaitable[dict]]] = None
    update: Optional[Callable[..., Awaitable[dict]]] = None
    key_param: str = "name"
    from_row: Optional[Callable[[dict], dict]] = None
    replay_cleanup: tuple[str, ...] = ()
    renamed: dict[str, str] = field(default_factory=dict)

    @cached_property
    def create_document(self) -> Optional[type[BaseModel]]:
        if self.create is None:
            return None
        return document_model(self.create, model_name=f"{self._title}Document", key=self.key_param)

    @cached_property
    def update_document(self) -> Optional[type[BaseModel]]:
        if self.update is None:
            return None
        return document_model(self.update, model_name=f"{self._title}Update", key=self.key_param)

    @property
    def _title(self) -> str:
        return "".join(part.title() for part in (self.resource_type or self.key).split("_"))

    def _call_args(self, fn: Callable, *, tenant_id: str, workspace_id: str, name: str) -> dict:
        accepted = inspect.signature(inspect.unwrap(fn)).parameters
        args: dict[str, Any] = {"tenant_id": tenant_id, self.key_param: name}
        if "workspace_id" in accepted:
            args["workspace_id"] = workspace_id
        return args

    def checked_create(self, definition: dict) -> dict:
        return _validated(self.create_document, definition, f"{self.resource_type or self.key}")

    def checked_update(self, definition: dict) -> dict:
        return _validated(self.update_document, definition, f"{self.resource_type or self.key}")

    async def exists(self, pool, tenant_id: str, name: str) -> bool:
        return await self.get(pool, tenant_id, name) is not None

    async def write(self, pool, *, tenant_id: str, workspace_id: str, name: str, definition: dict) -> dict:
        """Creates `name` from `definition`, or updates it when it exists —
        through the registry's own writer, with all of its checks."""
        if await self.exists(pool, tenant_id, name) and self.update is not None:
            fields = self.checked_update(definition)
            fn = self.update
        else:
            fields = self.checked_create(definition)
            fn = self.create
        return await fn(pool, **self._call_args(fn, tenant_id=tenant_id, workspace_id=workspace_id, name=name), **fields)

    def document_from_row(self, body: dict) -> dict:
        """A stored definition (a snapshot body) as this registry's create document."""
        row = {self.renamed.get(k, k): _decode(v) for k, v in body.items()}
        if self.from_row is not None:
            row = self.from_row(row)
        wanted = set(self.create_document.model_fields)
        return {k: v for k, v in row.items() if k in wanted}


def _relation_from_row(row: dict) -> dict:
    out = dict(row)
    out["source_object_type"] = local_name(row["source_object_type_urn"])
    out["target_object_type"] = local_name(row["target_object_type_urn"])
    if row.get("mid_object_type_urn"):
        out["mid_object_type"] = local_name(row["mid_object_type_urn"])
    return out


def _object_set_from_row(row: dict) -> dict:
    return {**row, "object_type": local_name(row["object_type_urn"])}


def _workspace(body: dict, default: str) -> str:
    urn = body.get("urn")
    return workspace_of(urn) if urn else default


REGISTRIES: tuple[Registry, ...] = (
    # `classification` is recomputed from the source data on every sync.
    Registry("object_types", "object_type", "name", ("classification",), get=object_types.get_object_type_by_name),
    Registry(
        "relation_types", "relation_type", "name", resource_type="relation_type",
        get=relation_types.get_relation_type_by_name, create=relation_types.create_relation_type,
        update=relation_types.update_relation_type, from_row=_relation_from_row,
    ),
    Registry(
        "interfaces", "interface_type", "name", resource_type="interface_type",
        get=interfaces.get_interface_type, create=interfaces.create_interface_type,
        update=interfaces.update_interface_type,
    ),
    Registry(
        "action_types", "action_type", "name", resource_type="action_type",
        get=action_types.get_action_type, create=action_types.create_action_type,
        update=action_types.create_action_type,
    ),
    Registry(
        "value_types", "value_type", "name", resource_type="value_type",
        get=value_types.get_value_type, create=value_types.create_value_type,
        update=value_types.update_value_type,
        replay_cleanup=("DELETE FROM value_type_revision WHERE tenant_id = $1 AND name = $2",),
    ),
    Registry(
        "shared_property_types", "shared_property_type", "api_name", resource_type="shared_property_type",
        get=shared_property_types.get_shared_property_type, create=shared_property_types.create_shared_property_type,
        update=shared_property_types.update_shared_property_type, key_param="api_name",
    ),
    Registry(
        "object_type_groups", "object_type_group", "name", resource_type="object_type_group",
        get=object_type_groups.get_object_type_group, create=object_type_groups.create_object_type_group,
        update=object_type_groups.update_object_type_group,
    ),
    Registry(
        "object_sets", "object_set", "name", resource_type="object_set",
        get=object_sets.get_object_set_by_name, create=object_sets.create_object_set,
        update=object_sets.update_object_set, from_row=_object_set_from_row,
    ),
    Registry("marking_categories", "marking_category", "name", get=markings.get_marking_category),
    Registry("markings", "marking", "name", get=markings.get_marking),
)

BY_KEY = {registry.key: registry for registry in REGISTRIES}
BY_RESOURCE_TYPE = {registry.resource_type: registry for registry in REGISTRIES if registry.resource_type}


def by_resource_type(resource_type: str) -> Registry:
    registry = BY_RESOURCE_TYPE.get(resource_type)
    if registry is None:
        raise InvalidDefinition(f"unknown resource_type: {resource_type!r} (expected one of {sorted(BY_RESOURCE_TYPE)})")
    return registry


class _ReplayDone(Exception):
    pass


async def replay_create(conn, registry: Registry, *, tenant_id: str, name: str, body: dict) -> None:
    """Runs `registry.create` for a restored definition, as if it were new,
    in a savepoint that is always rolled back: the restored state passes the
    same checks a creation does. Foreign keys between definitions are
    deferred, so removing the row for the replay does not trip them."""
    from .governance import replaying

    document = registry.document_from_row(body)
    fields = registry.checked_create(document)
    args = registry._call_args(
        registry.create, tenant_id=tenant_id, workspace_id=_workspace(body, "main"), name=name,
    )
    try:
        async with conn.transaction(), replaying():
            await conn.execute(
                f'DELETE FROM {registry.table} WHERE tenant_id = $1 AND "{registry.key_column}" = $2', tenant_id, name,
            )
            for sql in registry.replay_cleanup:
                await conn.execute(sql, tenant_id, name)
            from .governance import LockedPool

            await registry.create(LockedPool(conn), **args, **fields)
            raise _ReplayDone
    except _ReplayDone:
        pass


async def ensure_epoch_triggers(pool) -> list[str]:
    """Every registry table moves the ontology clock when it changes. The
    list above is the declaration: a registry added there gets its trigger
    at the next start, without a migration. Returns the tables it fixed."""
    fixed: list[str] = []
    for registry in REGISTRIES:
        trigger = f"holon_epoch_{registry.table}"
        present = await pool.fetchval(
            "SELECT EXISTS (SELECT 1 FROM pg_trigger t JOIN pg_class c ON c.oid = t.tgrelid "
            "WHERE c.relname = $1 AND t.tgname = $2 AND NOT t.tgisinternal)",
            registry.table, trigger,
        )
        if present:
            continue
        await pool.execute(
            f"CREATE OR REPLACE TRIGGER {trigger} AFTER INSERT OR UPDATE OR DELETE ON {registry.table} "
            "FOR EACH ROW EXECUTE FUNCTION holon_bump_ontology_epoch()"
        )
        fixed.append(registry.table)
    return fixed
