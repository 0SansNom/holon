"""ObjectType lifecycle: propose and publish versioned definitions."""

from __future__ import annotations

import json
import uuid
from typing import Optional

import asyncpg

from holon_common import EventActor, EventEnvelope, build_urn, outbox
from holon_common.correlation import current_correlation_id

from .errors import InvalidDefinition, StateConflict, UnknownReference
from . import markings as markings_module
from .events import emits
from .governance import governed
from .object_types import get_object_type, get_object_type_version, validate_ot_metadata
from .properties import (
    assert_unique_property_names,
    compose_renames,
    primary_key_column,
    rename_property_fields,
)
from .urns import local_name


from .publishing_validate import (
    _validate_implements,
    assert_interface_tighten_compatible as assert_interface_tighten_compatible,  # interfaces.py imports it from here
    _validate_derived_properties,
    _validate_property_formats,
    _validate_conditional_formats,
    _validate_property_types,
    _validate_project_scope,
)

@governed
async def propose_object_type_version(
    pool: asyncpg.Pool,
    *,
    object_type_urn: str,
    property_mapping: Optional[dict] = None,
    description: Optional[str] = None,
    implements: Optional[list[str]] = None,
    derived_properties: Optional[dict[str, str]] = None,
    project_urn: Optional[str] = None,
    markings: Optional[list[str]] = None,
    property_formats: Optional[dict[str, dict]] = None,
    conditional_formats: Optional[dict[str, list]] = None,
    property_types: Optional[dict[str, dict]] = None,
    link_constraint_bindings: Optional[dict] = None,
    interface_property_bindings: Optional[dict] = None,
    primary_key: Optional[str] = None,
    title_key: Optional[str] = None,
    plural_display_name: Optional[str] = None,
    lifecycle_status: Optional[str] = None,
    visibility: Optional[str] = None,
    icon: Optional[str] = None,
    deprecation_reason: Optional[str] = None,
    deprecation_deadline=None,
    replacement_urn: Optional[str] = None,
    carry_from_version: Optional[int] = None,
) -> dict:
    """Creates a `draft` version — never touches the live `object_type`
    row (everything else in this build keeps reading the current
    *published* state until `publish_object_type_version` says
    otherwise). A partial update (only `description`, say) carries the
    current published value forward for whatever isn't overridden, so
    proposing a version never silently blanks out the other field.

    `carry_from_version`: carry unspecified fields from that draft instead
    of from live (a branch revising its own draft), keeping its base.
    """
    live = await get_object_type(pool, object_type_urn)
    if live is None:
        raise UnknownReference(f"unknown ObjectType: {object_type_urn}")
    current = live
    base_version = live["version"]
    if carry_from_version is not None:
        carried = await get_object_type_version(pool, object_type_urn, carry_from_version)
        if carried is None:
            raise UnknownReference(f"no version {carry_from_version} found for {object_type_urn}")
        current = {**carried, "version": live["version"], "name": live["name"]}
        base_version = carried.get("base_version") or live["version"]

    next_version = await _next_version(pool, object_type_urn, live["version"])
    new_mapping = property_mapping if property_mapping is not None else current["property_mapping"]
    if isinstance(new_mapping, str):
        new_mapping = json.loads(new_mapping)
    new_description = description if description is not None else current["description"]
    new_implements = implements if implements is not None else (current.get("implements") or [])
    new_derived_properties = (
        derived_properties if derived_properties is not None else (current.get("derived_properties") or {})
    )
    new_project_urn = project_urn if project_urn is not None else current.get("project_urn")
    new_markings = markings if markings is not None else (current.get("markings") or [])
    new_property_formats = (
        property_formats if property_formats is not None else (current.get("property_formats") or {})
    )
    new_conditional_formats = (
        conditional_formats if conditional_formats is not None else (current.get("conditional_formats") or {})
    )
    new_property_types = (
        property_types if property_types is not None else (current.get("property_types") or {})
    )
    new_link_bindings = (
        link_constraint_bindings
        if link_constraint_bindings is not None
        else (current.get("link_constraint_bindings") or {})
    )
    new_iface_prop_bindings = (
        interface_property_bindings
        if interface_property_bindings is not None
        else (current.get("interface_property_bindings") or {})
    )
    new_primary_key = primary_key if primary_key is not None else (current.get("primary_key") or "id")
    new_title_key = title_key if title_key is not None else current.get("title_key")
    new_plural = plural_display_name if plural_display_name is not None else (current.get("plural_display_name") or "")
    new_lifecycle = lifecycle_status if lifecycle_status is not None else (current.get("lifecycle_status") or "experimental")
    new_visibility = visibility if visibility is not None else (current.get("visibility") or "normal")
    new_icon = icon if icon is not None else current.get("icon")
    # Deprecation fields: explicit override when provided; else carry forward
    # from live (normalize clears them when status ≠ deprecated).
    new_dep_reason = (
        deprecation_reason if deprecation_reason is not None else current.get("deprecation_reason")
    )
    new_dep_deadline = (
        deprecation_deadline if deprecation_deadline is not None else current.get("deprecation_deadline")
    )
    new_replacement = (
        replacement_urn if replacement_urn is not None else current.get("replacement_urn")
    )

    dep = validate_ot_metadata(
        property_mapping=new_mapping,
        primary_key=new_primary_key,
        title_key=new_title_key,
        lifecycle_status=new_lifecycle,
        visibility=new_visibility,
        deprecation_reason=new_dep_reason,
        deprecation_deadline=new_dep_deadline,
        replacement_urn=new_replacement,
    )

    fields = {
        "property_mapping": new_mapping, "description": new_description, "implements": new_implements,
        "derived_properties": new_derived_properties, "project_urn": new_project_urn, "markings": new_markings,
        "property_formats": new_property_formats, "conditional_formats": new_conditional_formats,
        "property_types": new_property_types, "link_constraint_bindings": new_link_bindings,
        "interface_property_bindings": new_iface_prop_bindings, "primary_key": new_primary_key,
        "title_key": new_title_key, "plural_display_name": new_plural, "visibility": new_visibility,
        "icon": new_icon, **dep,
        "renamed_properties": current.get("renamed_properties") or {},
    }
    return await _insert_draft(
        pool, object_type_urn=object_type_urn, tenant_id=current["tenant_id"], version=next_version,
        fields=fields, base_version=base_version,
    )


async def _next_version(pool: asyncpg.Pool, object_type_urn: str, live_version: int) -> int:
    # Drafts that fail publishing validation remain in `object_type_version`
    # as unpublished drafts; number past them to avoid UNIQUE collisions.
    highest_known_version = await pool.fetchval(
        "SELECT COALESCE(MAX(version), 0) FROM object_type_version WHERE object_type_urn = $1", object_type_urn
    )
    return max(live_version, highest_known_version) + 1


async def _insert_draft(
    pool: asyncpg.Pool, *, object_type_urn: str, tenant_id: str, version: int, fields: dict, base_version: int
) -> dict:
    f = fields
    await pool.execute(
        """
        INSERT INTO object_type_version
            (object_type_urn, tenant_id, version, property_mapping, description, implements, derived_properties,
             project_urn, markings, property_formats, conditional_formats, property_types,
             link_constraint_bindings, interface_property_bindings,
             primary_key, title_key, plural_display_name, lifecycle_status, visibility, icon,
             deprecation_reason, deprecation_deadline, replacement_urn, base_version, renamed_properties, status)
        VALUES ($1, $2, $3, $4::jsonb, $5, $6::jsonb, $7::jsonb, $8, $9::jsonb, $10::jsonb, $11::jsonb, $12::jsonb,
                $13::jsonb, $14::jsonb,
                $15, $16, $17, $18, $19, $20, $21, $22, $23, $24, $25::jsonb, 'draft')
        """,
        object_type_urn, tenant_id, version,
        json.dumps(f["property_mapping"]), f["description"], json.dumps(f["implements"] or []),
        json.dumps(f["derived_properties"] or {}), f["project_urn"], json.dumps(f["markings"] or []),
        json.dumps(f["property_formats"] or {}), json.dumps(f["conditional_formats"] or {}),
        json.dumps(f["property_types"] or {}), json.dumps(f["link_constraint_bindings"] or {}),
        json.dumps(f["interface_property_bindings"] or {}),
        f["primary_key"], f["title_key"], f["plural_display_name"] or "", f["lifecycle_status"],
        f["visibility"], f["icon"], f["deprecation_reason"], f["deprecation_deadline"], f["replacement_urn"],
        base_version, json.dumps(f.get("renamed_properties") or {}),
    )
    return await get_object_type_version(pool, object_type_urn, version)


# Every field a draft carries; the unit of the three-way merge.
_DRAFT_FIELDS: tuple[str, ...] = (
    "property_mapping", "description", "implements", "derived_properties", "project_urn", "markings",
    "property_formats", "conditional_formats", "property_types", "link_constraint_bindings",
    "interface_property_bindings", "primary_key", "title_key", "plural_display_name", "lifecycle_status",
    "visibility", "icon", "deprecation_reason", "deprecation_deadline", "replacement_urn", "renamed_properties",
)


def three_way_merge(base: dict, ours: dict, theirs: dict) -> tuple[dict, list[str]]:
    """Field-level merge of a draft (`ours`) onto live (`theirs`) from their
    common `base`. Returns `(merged, conflicting_fields)`."""
    merged: dict = {}
    conflicts: list[str] = []
    for field in _DRAFT_FIELDS:
        sides = [side.get(field) for side in (base, ours, theirs)]
        if field in _KEYED_FIELDS and all(v is None or isinstance(v, dict) for v in sides):
            merged[field], keyed_conflicts = _merge_keys(field, *sides)
            conflicts.extend(f"{field}.{key}" for key in keyed_conflicts)
            continue
        b, o, t = (_comparable(field, v) for v in sides)
        if o == b or o == t:
            merged[field] = theirs.get(field)
        elif t == b:
            merged[field] = ours.get(field)
        else:
            conflicts.append(field)
            merged[field] = ours.get(field)
    return merged, conflicts


# Maps keyed by property (or interface): merged key by key, so changes to
# different properties on each side do not conflict.
_KEYED_FIELDS = frozenset({
    "property_mapping", "derived_properties", "property_formats", "conditional_formats", "property_types",
    "link_constraint_bindings", "interface_property_bindings", "renamed_properties",
})
_ABSENT = object()


def _merge_keys(field: str, base, ours, theirs) -> tuple[dict, list[str]]:
    base, ours, theirs = base or {}, ours or {}, theirs or {}
    merged: dict = {}
    conflicts: list[str] = []
    for key in sorted(set(base) | set(ours) | set(theirs)):
        b, o, t = (side.get(key, _ABSENT) for side in (base, ours, theirs))
        cb, co, ct = (v if v is _ABSENT else _comparable(field, v) for v in (b, o, t))
        if co == cb or co == ct:
            chosen = t
        elif ct == cb:
            chosen = o
        else:
            conflicts.append(key)
            chosen = o
        if chosen is not _ABSENT:
            merged[key] = chosen
    return merged, conflicts


def _strip_pins(rule):
    if isinstance(rule, dict):
        return {k: _strip_pins(v) for k, v in rule.items() if k != "value_type_version"}
    if isinstance(rule, list):
        return [_strip_pins(v) for v in rule]
    return rule


def _comparable(field: str, value):
    """Publishing re-pins Value Type revisions; a pin alone is not an edit."""
    return _strip_pins(value) if field == "property_types" else value


def _assert_draft_is_current(object_type_urn: str, draft: dict, live_version: Optional[int]) -> None:
    base = draft.get("base_version")
    if base is None and live_version is not None:
        raise StateConflict(
            f"version {draft['version']} of {object_type_urn} predates base tracking, so what it "
            f"would overwrite is unknown — propose a fresh draft"
        )
    if base is not None and live_version is not None and base != live_version:
        raise InvalidDefinition(
            f"version {draft['version']} of {object_type_urn} was proposed against v{base}, "
            f"but live is now v{live_version} — rebase it first so v{live_version}'s changes aren't lost"
        )


@governed
async def rebase_object_type_version(pool: asyncpg.Pool, *, object_type_urn: str, version: int) -> dict:
    """New draft = live + the draft's own changes since its base. Refuses
    when the same field was changed on both sides."""
    draft = await get_object_type_version(pool, object_type_urn, version)
    if draft is None:
        raise UnknownReference(f"no version {version} found for {object_type_urn}")
    if draft["status"] == "published":
        raise StateConflict(f"version {version} of {object_type_urn} is already published")
    live = await get_object_type(pool, object_type_urn)
    if live is None:
        raise UnknownReference(f"unknown ObjectType: {object_type_urn}")
    base_version = draft.get("base_version")
    if base_version is None:
        raise StateConflict(f"version {version} predates base tracking — propose a fresh draft instead")
    if base_version == live["version"]:
        return draft
    base = await get_object_type_version(pool, object_type_urn, base_version)
    if base is None:
        raise InvalidDefinition(f"base v{base_version} of {object_type_urn} has no history row — propose a fresh draft")
    merged, conflicts = three_way_merge(base, draft, live)
    if conflicts:
        raise StateConflict(
            f"cannot rebase version {version} onto v{live['version']}: "
            f"both sides changed {conflicts} — propose a fresh draft"
        )
    dep = validate_ot_metadata(
        property_mapping=merged["property_mapping"],
        primary_key=merged["primary_key"] or "id",
        title_key=merged["title_key"],
        lifecycle_status=merged["lifecycle_status"] or "experimental",
        visibility=merged["visibility"] or "normal",
        deprecation_reason=merged["deprecation_reason"],
        deprecation_deadline=merged["deprecation_deadline"],
        replacement_urn=merged["replacement_urn"],
    )
    merged.update(dep)
    merged["primary_key"] = merged["primary_key"] or "id"
    merged["visibility"] = merged["visibility"] or "normal"
    return await _insert_draft(
        pool,
        object_type_urn=object_type_urn,
        tenant_id=live["tenant_id"],
        version=await _next_version(pool, object_type_urn, live["version"]),
        fields=merged,
        base_version=live["version"],
    )


@governed
async def propose_property_rename(
    pool: asyncpg.Pool, *, object_type_urn: str, old: str, new: str, from_version: Optional[int] = None
) -> dict:
    """A draft where `old` becomes `new` in every per-property map at once,
    starting from live or from an existing draft (`from_version`). The draft
    records the rename, and publishing it renames the property everywhere
    else too: relation keys, action edits, object set filters, instance
    edits and other ObjectTypes' link aggregates."""
    live = await get_object_type(pool, object_type_urn)
    if live is None:
        raise UnknownReference(f"unknown ObjectType: {object_type_urn}")
    source, base_version = live, live["version"]
    if from_version is not None:
        source = await get_object_type_version(pool, object_type_urn, from_version)
        if source is None:
            raise UnknownReference(f"no version {from_version} found for {object_type_urn}")
        if source["status"] != "draft":
            raise InvalidDefinition(f"version {from_version} of {object_type_urn} is not a draft")
        base_version = source.get("base_version") or live["version"]
    fields = {field: source.get(field) for field in _DRAFT_FIELDS}
    renamed = rename_property_fields(fields, old, new)
    renamed["renamed_properties"] = compose_renames(fields.get("renamed_properties") or {}, old, new)
    return await _insert_draft(
        pool,
        object_type_urn=object_type_urn,
        tenant_id=live["tenant_id"],
        version=await _next_version(pool, object_type_urn, live["version"]),
        fields=renamed,
        base_version=base_version,
    )


def _validated_renames(current: dict, draft: dict, derived_properties: Optional[dict]) -> dict:
    """The draft's renames, checked against live and the draft itself."""
    renames = draft.get("renamed_properties") or {}
    live_props = set(current.get("property_mapping") or {}) | set(current.get("derived_properties") or {})
    draft_props = set(draft["property_mapping"]) | set(derived_properties or {})
    for old, new in renames.items():
        if old not in live_props or new not in draft_props or old in draft_props:
            raise InvalidDefinition(
                f"rename {old!r} -> {new!r} no longer matches the draft (the old name must be live and gone "
                f"from the draft, the new one present) — propose the rename again"
            )
    return renames


def _rename_head(path, renames: dict):
    if not isinstance(path, str):
        return path
    head, sep, tail = path.partition(".")
    return f"{renames[head]}{sep}{tail}" if head in renames else path


def _rename_criteria(criteria, renames: dict):
    if isinstance(criteria, list):
        return [_rename_criteria(c, renames) for c in criteria]
    if not isinstance(criteria, dict):
        return criteria
    out = dict(criteria)
    for key in ("all", "any"):
        if key in out:
            out[key] = _rename_criteria(out[key], renames)
    if "property" in out:
        out["property"] = _rename_head(out["property"], renames)
    return out


def _criteria_properties(criteria) -> set[str]:
    if isinstance(criteria, list):
        return set().union(*(_criteria_properties(c) for c in criteria)) if criteria else set()
    if not isinstance(criteria, dict):
        return set()
    found = set().union(*(_criteria_properties(criteria.get(k) or []) for k in ("all", "any")))
    if isinstance(criteria.get("property"), str):
        found.add(criteria["property"].split(".", 1)[0])
    return found


def _object_set_groups(definition: dict) -> tuple[str, ...]:
    return tuple(key for key in ("all", "any") if key in definition)


async def _cascade_property_renames(conn, current: dict, renames: dict) -> list[str]:
    """Inside the publish transaction: every reference to a renamed
    property follows it. Returns other ObjectTypes republished."""
    from .object_types import snapshot_live_as_published

    urn, tenant_id, name = current["urn"], current["tenant_id"], current["name"]
    for old, new in renames.items():
        await conn.execute(
            "UPDATE relation_type SET source_property = $3 "
            "WHERE source_object_type_urn = $1 AND storage_kind = 'foreign_key' AND source_property = $2",
            urn, old, new,
        )
        for column in ("mid_source_property", "mid_target_property"):
            await conn.execute(
                f"UPDATE relation_type SET {column} = $3 WHERE mid_object_type_urn = $1 AND {column} = $2",
                urn, old, new,
            )
        await conn.execute(
            "UPDATE object_instance_edit SET property_name = $4 "
            "WHERE tenant_id = $1 AND object_type = $2 AND property_name = $3",
            tenant_id, name, old, new,
        )
    for row in await conn.fetch(
        "SELECT name, edits, submission_criteria FROM action_type "
        "WHERE tenant_id = $1 AND target_object_type = $2 FOR UPDATE",
        tenant_id, name,
    ):
        edits = json.loads(row["edits"]) if isinstance(row["edits"], str) else (row["edits"] or [])
        criteria = row["submission_criteria"]
        criteria = json.loads(criteria) if isinstance(criteria, str) else (criteria or [])
        rewritten = [
            {**e, "property": _rename_head(e.get("property"), renames)} if isinstance(e, dict) else e for e in edits
        ]
        rewritten_criteria = _rename_criteria(criteria, renames)
        if rewritten != edits or rewritten_criteria != criteria:
            await conn.execute(
                "UPDATE action_type SET edits = $3::jsonb, submission_criteria = $4::jsonb "
                "WHERE tenant_id = $1 AND name = $2",
                tenant_id, row["name"], json.dumps(rewritten), json.dumps(rewritten_criteria),
            )
    for row in await conn.fetch("SELECT urn, definition FROM object_set WHERE object_type_urn = $1 FOR UPDATE", urn):
        definition = json.loads(row["definition"]) if isinstance(row["definition"], str) else (row["definition"] or {})
        rewritten = {
            **definition,
            **{
                key: [
                    {**p, "property": _rename_head(p.get("property"), renames)} if isinstance(p, dict) else p
                    for p in definition.get(key) or []
                ]
                for key in _object_set_groups(definition)
            },
        }
        if rewritten != definition:
            await conn.execute(
                "UPDATE object_set SET definition = $2::jsonb WHERE urn = $1", row["urn"], json.dumps(rewritten)
            )
    relations = [dict(r) for r in await conn.fetch("SELECT * FROM relation_type WHERE tenant_id = $1", tenant_id)]
    republished: list[str] = []
    for row in await conn.fetch(
        "SELECT urn, name, version, derived_properties FROM object_type WHERE tenant_id = $1 AND urn <> $2 FOR UPDATE",
        tenant_id, urn,
    ):
        derived = json.loads(row["derived_properties"]) if isinstance(row["derived_properties"], str) else (
            row["derived_properties"] or {}
        )
        changed = False
        for rule in derived.values():
            if (
                isinstance(rule, dict) and rule.get("kind") == "link_aggregate" and rule.get("property") in renames
                and _link_aggregate_end(relations, row["name"], rule) == urn
            ):
                rule["property"] = renames[rule["property"]]
                changed = True
        if not changed:
            continue
        version = await conn.fetchval(
            "SELECT GREATEST(COALESCE(MAX(version), 0), $2::int) + 1 FROM object_type_version WHERE object_type_urn = $1",
            row["urn"], row["version"],
        )
        await conn.execute(
            "UPDATE object_type SET derived_properties = $2::jsonb, version = $3 WHERE urn = $1",
            row["urn"], json.dumps(derived), version,
        )
        await snapshot_live_as_published(conn, row["urn"])
        await enqueue_published_event(
            conn, tenant_id=tenant_id, object_type_urn=row["urn"], name=row["name"],
            version=version, previous_version=row["version"],
        )
        republished.append(row["urn"])
    return republished


async def instance_state_keyed_by_primary_key(pool: asyncpg.Pool, current: dict) -> list[str]:
    urn, tenant_id, name = current["urn"], current["tenant_id"], current["name"]
    checks = (
        ("instance markings", "SELECT EXISTS (SELECT 1 FROM instance_marking WHERE object_type_urn = $1)", (urn,)),
        (
            "action edits",
            "SELECT EXISTS (SELECT 1 FROM object_instance_edit WHERE tenant_id = $1 AND object_type = $2)",
            (tenant_id, name),
        ),
        (
            "materialised links",
            """
            SELECT EXISTS (
                SELECT 1 FROM relation_type rt
                WHERE (rt.source_object_type_urn = $1 OR rt.target_object_type_urn = $1 OR rt.mid_object_type_urn = $1)
                  AND (EXISTS (SELECT 1 FROM relation_link l WHERE l.relation_urn = rt.urn)
                       OR EXISTS (SELECT 1 FROM relation_link_overlay o WHERE o.relation_urn = rt.urn))
            )
            """,
            (urn,),
        ),
    )
    held: list[str] = []
    for label, sql, args in checks:
        if await pool.fetchval(sql, *args):
            held.append(label)
    return held


def _link_aggregate_end(relations: list[dict], start_name: str, rule: dict) -> Optional[str]:
    """URN of the ObjectType a `link_aggregate` path ends on, or None."""
    from .links import walk_link_path
    from .publishing_validate_derived import link_aggregate_path

    return walk_link_path(relations, start_name, link_aggregate_path(rule) or []).end_urn


async def _assert_removed_properties_unreferenced(pool: asyncpg.Pool, current: dict, removed: set[str]) -> None:
    """A property dropped from the mapping must not still back a link, an
    action edit or an object set filter."""
    from .action_types import list_action_types
    from .object_types import list_object_types
    from .relation_types import list_relation_types

    urn, tenant_id, name = current["urn"], current["tenant_id"], current["name"]
    refs: list[str] = []
    relations = await list_relation_types(pool, tenant_id)
    for rel in relations:
        storage = rel.get("storage_kind") or "foreign_key"
        if storage == "foreign_key" and rel["source_object_type_urn"] == urn and rel["source_property"] in removed:
            refs.append(f"RelationType {rel['name']} (foreign key {rel['source_property']!r})")
        if storage == "object_backed" and rel.get("mid_object_type_urn") == urn:
            for prop in (rel.get("mid_source_property"), rel.get("mid_target_property")):
                if prop in removed:
                    refs.append(f"RelationType {rel['name']} (mid property {prop!r})")
    from .interface_contract import expand_implements

    implemented = await expand_implements(pool, tenant_id, current.get("implements") or [])
    bindings = current.get("interface_property_bindings") or {}
    for action in await list_action_types(pool, tenant_id):
        interface = action.get("target_interface")
        if action.get("target_object_type") != name and interface not in implemented:
            continue
        if action.get("target_object_type") == name:
            for prop in sorted(_criteria_properties(action.get("submission_criteria") or []) & removed):
                refs.append(f"ActionType {action['name']} (submission criteria on {prop!r})")
        for edit in action.get("edits") or []:
            prop = str(edit.get("property") or "").split(".", 1)[0] if isinstance(edit, dict) else None
            if interface:
                # An interface action edits the interface property; this
                # ObjectType supplies it through its binding (or same name).
                bound = (bindings.get(interface) or {}).get(prop, prop)
                prop = str(bound).split(".", 1)[0]
            if prop in removed:
                refs.append(f"ActionType {action['name']} (edits {prop!r})")
    for other in await list_object_types(pool, tenant_id):
        for derived_name, rule in (other.get("derived_properties") or {}).items():
            if not (isinstance(rule, dict) and rule.get("kind") == "link_aggregate"):
                continue
            if rule.get("property") in removed and _link_aggregate_end(relations, other["name"], rule) == urn:
                refs.append(f"ObjectType {other['name']} (derived {derived_name!r} aggregates {rule['property']!r})")
    edited = await pool.fetch(
        "SELECT DISTINCT property_name FROM object_instance_edit "
        "WHERE tenant_id = $1 AND object_type = $2 AND property_name = ANY($3::text[])",
        tenant_id, name, sorted(removed),
    )
    for row in edited:
        refs.append(f"instance edits on {row['property_name']!r}")
    rows = await pool.fetch("SELECT name, definition FROM object_set WHERE object_type_urn = $1", urn)
    for row in rows:
        definition = row["definition"]
        if isinstance(definition, str):
            definition = json.loads(definition)
        used = {
            str(p.get("property") or "").split(".", 1)[0]
            for key in ("all", "any")
            for p in (definition or {}).get(key) or []
            if isinstance(p, dict)
        }
        for prop in sorted(used & removed):
            refs.append(f"ObjectSet {row['name']} (filters on {prop!r})")
    if refs:
        raise StateConflict(f"cannot remove propert{'y' if len(removed) == 1 else 'ies'} {sorted(removed)}: still used by {'; '.join(refs)}")


async def run_publish_validations(
    pool: asyncpg.Pool,
    *,
    draft: dict,
    current: dict | None,
    object_type_name: str,
    implements: list,
    derived_properties: dict,
    project_urn: Optional[str],
    markings: list,
    property_formats: dict,
    conditional_formats: dict,
    property_types: dict,
    link_constraint_bindings: Optional[dict] = None,
    interface_property_bindings: Optional[dict] = None,
    identity_url: Optional[str] = None,
    identity_token: Optional[str] = None,
    checked_project_urn: Optional[str] = None,
) -> None:
    """All publish-time validations, extracted so they run *outside* a
    database transaction. Some validations make HTTP calls (`_validate_project_scope`
    via httpx) — holding a DB connection open for the duration of a remote
    request would waste a pool slot unnecessarily. The two sync validators
    (`_validate_property_formats`, `_validate_conditional_formats`) are
    also called here without `await`.
    """
    primary_key = draft.get("primary_key") or "id"
    title_key = draft.get("title_key")
    lifecycle_status = draft.get("lifecycle_status") or "experimental"
    visibility = draft.get("visibility") or "normal"
    assert_unique_property_names(draft["property_mapping"], derived_properties or {})
    validate_ot_metadata(
        property_mapping=draft["property_mapping"],
        primary_key=primary_key,
        title_key=title_key,
        lifecycle_status=lifecycle_status,
        visibility=visibility,
        deprecation_reason=draft.get("deprecation_reason"),
        deprecation_deadline=draft.get("deprecation_deadline"),
        replacement_urn=draft.get("replacement_urn"),
    )
    if current:
        renames = _validated_renames(current, draft, derived_properties)
        live_pk = current.get("primary_key") or "id"
        # The key is the column instance ids come from; renaming the property
        # that exposes it does not change any instance id.
        if primary_key_column(current) != primary_key_column({**draft, "primary_key": primary_key}):
            if (current.get("lifecycle_status") or "experimental") == "active":
                raise StateConflict(
                    f"cannot change primary_key from {live_pk!r} to {primary_key!r} while "
                    f"lifecycle_status is active — deprecate or keep the existing key"
                )
            held = await instance_state_keyed_by_primary_key(pool, current)
            if held:
                raise StateConflict(
                    f"cannot change primary_key from {live_pk!r} to {primary_key!r}: "
                    f"{', '.join(held)} are keyed by the current instance ids"
                )
        removed = (
            set(current.get("property_mapping") or {}) | set(current.get("derived_properties") or {})
        ) - (set(draft["property_mapping"]) | set(derived_properties or {})) - set(renames)
        if removed:
            await _assert_removed_properties_unreferenced(pool, current, removed)
    if implements:
        await _validate_implements(
            pool,
            tenant_id=draft["tenant_id"],
            object_type_name=object_type_name,
            object_type_urn=draft["object_type_urn"],
            property_mapping=draft["property_mapping"],
            implements=implements,
            property_types=property_types,
            link_constraint_bindings=link_constraint_bindings or draft.get("link_constraint_bindings") or {},
            interface_property_bindings=(
                interface_property_bindings
                or draft.get("interface_property_bindings")
                or {}
            ),
        )
    if derived_properties:
        await _validate_derived_properties(
            pool,
            derived_properties=derived_properties,
            object_type_name=object_type_name,
            tenant_id=draft["tenant_id"],
            property_types=property_types,
        )
    if project_urn and project_urn != checked_project_urn:
        if identity_url is None or identity_token is None:
            raise InvalidDefinition("project_urn is set but no identity_url/identity_token was provided to validate it against")
        await _validate_project_scope(
            identity_url=identity_url, project_urn=project_urn, identity_token=identity_token,
            tenant_id=draft["tenant_id"],
        )
    if markings:
        await markings_module._validate_markings(pool, tenant_id=draft["tenant_id"], markings=markings)
    if property_formats:
        _validate_property_formats(
            property_mapping=draft["property_mapping"],
            derived_properties=derived_properties,
            property_formats=property_formats,
        )
    if conditional_formats:
        _validate_conditional_formats(
            property_mapping=draft["property_mapping"],
            derived_properties=derived_properties,
            conditional_formats=conditional_formats,
        )
    if property_types:
        await _validate_property_types(
            pool,
            tenant_id=draft["tenant_id"],
            property_mapping=draft["property_mapping"],
            derived_properties=derived_properties,
            property_types=property_types,
        )


async def _write_publish(
    conn: asyncpg.Connection,
    *,
    object_type_urn: str,
    version: int,
    draft: dict,
    current: dict | None,
    previous_version: Optional[int],
    implements: list,
    derived_properties: dict,
    project_urn: Optional[str],
    markings: list,
    property_formats: dict,
    conditional_formats: dict,
    property_types: dict,
) -> None:
    """Execute the publish writes inside an already-open transaction.

    Separated from validation so that callers can include additional writes
    (e.g. a branch-merge status update) in the same atomic transaction
    without duplicating the publish logic.

    Acquires a row-level lock (`FOR UPDATE`) on the `object_type` row first
    to serialise concurrent publishments on the same ObjectType — a second
    concurrent call will block here until this transaction commits or rolls
    back, preventing two concurrent callers from each validating against the
    same version and then both writing. Re-checks monotonicity under that
    lock so a stale draft (version ≤ live) cannot silently regress the
    published definition even if another publish raced ahead between the
    caller's pre-checks and this write.
    """
    locked = await conn.fetchrow("SELECT version FROM object_type WHERE urn = $1 FOR UPDATE", object_type_urn)
    live_version = locked["version"] if locked is not None else None
    if live_version is not None and version <= live_version:
        raise StateConflict(
            f"cannot publish version {version} of {object_type_urn}: "
            f"live is already at version {live_version}"
        )
    _assert_draft_is_current(object_type_urn, draft, live_version)
    # Prefer the locked read for the event payload — `previous_version`
    # passed by the caller may be stale after a concurrent publish.
    event_previous_version = live_version if live_version is not None else previous_version
    await conn.execute(
        "UPDATE object_type_version SET status = 'published', published_at = now() WHERE object_type_urn = $1 AND version = $2",
        object_type_urn, version,
    )
    from .value_types import pin_value_type_versions

    # Typed properties validate against the Value Type revisions current
    # at publish: a later Value Type edit reaches this ObjectType only
    # through its next reviewed publish.
    property_types = await pin_value_type_versions(conn, draft["tenant_id"], property_types)
    await conn.execute(
        "UPDATE object_type_version SET property_types = $1::jsonb WHERE object_type_urn = $2 AND version = $3",
        json.dumps(property_types), object_type_urn, version,
    )

    await conn.execute(
        """
        UPDATE object_type SET version = $1, property_mapping = $2::jsonb, description = $3,
            implements = $4::jsonb, derived_properties = $5::jsonb, project_urn = $6, markings = $7::jsonb,
            property_formats = $8::jsonb, conditional_formats = $9::jsonb, property_types = $10::jsonb,
            link_constraint_bindings = $11::jsonb, interface_property_bindings = $12::jsonb,
            primary_key = $13, title_key = $14, plural_display_name = $15,
            lifecycle_status = $16, visibility = $17, icon = $18,
            deprecation_reason = $19, deprecation_deadline = $20, replacement_urn = $21
        WHERE urn = $22
        """,
        version, json.dumps(draft["property_mapping"]), draft["description"],
        json.dumps(implements), json.dumps(derived_properties), project_urn, json.dumps(markings),
        json.dumps(property_formats), json.dumps(conditional_formats), json.dumps(property_types),
        json.dumps(draft.get("link_constraint_bindings") or {}),
        json.dumps(draft.get("interface_property_bindings") or {}),
        draft.get("primary_key") or "id", draft.get("title_key"), draft.get("plural_display_name") or "",
        draft.get("lifecycle_status") or "experimental", draft.get("visibility") or "normal", draft.get("icon"),
        draft.get("deprecation_reason"), draft.get("deprecation_deadline"), draft.get("replacement_urn"),
        object_type_urn,
    )
    from .object_types import sync_classifications

    await sync_classifications(conn, object_type_urn)
    renames = draft.get("renamed_properties") or {}
    if current and renames:
        from . import definition_cache

        for other in await _cascade_property_renames(conn, current, renames):
            definition_cache.invalidate_object_type(urn=other, tenant_id=draft["tenant_id"])
    await enqueue_published_event(
        conn,
        tenant_id=draft["tenant_id"],
        object_type_urn=object_type_urn,
        name=current["name"] if current else object_type_urn,
        version=version,
        previous_version=event_previous_version,
    )


async def enqueue_published_event(
    conn, *, tenant_id: str, object_type_urn: str, name: str, version: int, previous_version: Optional[int]
) -> None:
    event_id = uuid.uuid4().hex
    event = EventEnvelope(
        event_id=event_id,
        event_type="knowledge.objecttype.published",
        tenant_id=tenant_id,
        aggregate_type="ObjectType",
        aggregate_id=object_type_urn,
        correlation_id=current_correlation_id() or event_id,
        partition_key=f"{tenant_id}/{object_type_urn}",
        producer="knowledge-platform@0.1.0",
        actor=EventActor(type="service_account", urn=build_urn(tenant_id, "global", "service-account", "ontology-governance")),
        payload={
            "object_type_urn": object_type_urn,
            "name": name,
            "version": version,
            "previous_version": previous_version,
        },
    )
    await outbox.enqueue(conn, event)


def _invalidate_published_cache(object_type_urn: str, *, current: Optional[dict], draft: Optional[dict]) -> None:
    tenant_id = (current or {}).get("tenant_id") or (draft or {}).get("tenant_id")
    if not tenant_id and object_type_urn.startswith("hl:"):
        parts = object_type_urn.split(":")
        tenant_id = parts[1] if len(parts) > 1 else None
    from . import definition_cache

    definition_cache.invalidate_object_type(urn=object_type_urn, tenant_id=tenant_id)


async def publish_object_type_version(
    pool: asyncpg.Pool,
    *,
    object_type_urn: str,
    version: int,
    identity_url: Optional[str] = None,
    identity_token: Optional[str] = None,
) -> dict:
    checked = await precheck_project_scope(
        pool, object_type_urn=object_type_urn, version=version,
        identity_url=identity_url, identity_token=identity_token,
    )
    return await publish_checked_version(
        pool,
        object_type_urn=object_type_urn,
        version=version,
        identity_url=identity_url,
        identity_token=identity_token,
        checked_project_urn=checked,
    )


async def precheck_project_scope(
    pool: asyncpg.Pool,
    *,
    object_type_urn: str,
    version: int,
    identity_url: Optional[str],
    identity_token: Optional[str],
) -> Optional[str]:
    """The draft's project lives in Identity: check it over HTTP before the
    ontology lock is taken, so a slow Identity never holds the tenant's
    ontology. Drafts are immutable, so the answer still holds under the lock."""
    draft = await get_object_type_version(pool, object_type_urn, version)
    project_urn = (draft or {}).get("project_urn")
    if not project_urn:
        return None
    if identity_url is None or identity_token is None:
        raise InvalidDefinition("project_urn is set but no identity_url/identity_token was provided to validate it against")
    await _validate_project_scope(
        identity_url=identity_url, project_urn=project_urn, identity_token=identity_token,
        tenant_id=draft["tenant_id"],
    )
    return project_urn


async def _previous_object_type(arguments: dict) -> Optional[dict]:
    return await get_object_type(arguments["pool"], arguments["object_type_urn"])


@governed
@emits("object_types", "published", previous=_previous_object_type)
async def publish_checked_version(
    pool: asyncpg.Pool,
    *,
    object_type_urn: str,
    version: int,
    identity_url: Optional[str] = None,
    identity_token: Optional[str] = None,
    checked_project_urn: Optional[str] = None,
) -> dict:
    """Publishes a draft whose project was already checked against Identity
    (`checked_project_urn`, from `precheck_project_scope`). The writer of
    the live `object_type` row for publication and branch merges alike.
    Publishes `knowledge.objecttype.published` (transactional outbox).

    `identity_url`/`identity_token` are only required when the draft
    actually declares a `project_urn` — kept optional rather than forcing
    every caller to thread through a dependency it doesn't need.
    """
    draft = await get_object_type_version(pool, object_type_urn, version)
    if draft is None:
        raise UnknownReference(f"no version {version} found for {object_type_urn}")
    if draft["status"] == "published":
        raise StateConflict(f"version {version} of {object_type_urn} is already published")

    current = await get_object_type(pool, object_type_urn)
    previous_version = current["version"] if current else None
    # Fast-fail before expensive validations (and again under FOR UPDATE
    # in `_write_publish`) so publishing an older draft cannot silently
    # regress the live definition.
    if previous_version is not None and version <= previous_version:
        raise StateConflict(
            f"cannot publish version {version} of {object_type_urn}: "
            f"live is already at version {previous_version}"
        )
    _assert_draft_is_current(object_type_urn, draft, previous_version)
    object_type_name = current["name"] if current else local_name(object_type_urn)
    implements = draft.get("implements") or []
    derived_properties = draft.get("derived_properties") or {}
    project_urn = draft.get("project_urn")
    markings = draft.get("markings") or []
    property_formats = draft.get("property_formats") or {}
    conditional_formats = draft.get("conditional_formats") or {}
    property_types = draft.get("property_types") or {}
    link_constraint_bindings = draft.get("link_constraint_bindings") or {}
    interface_property_bindings = draft.get("interface_property_bindings") or {}

    await run_publish_validations(
        pool,
        draft=draft,
        current=current,
        object_type_name=object_type_name,
        implements=implements,
        derived_properties=derived_properties,
        project_urn=project_urn,
        markings=markings,
        property_formats=property_formats,
        conditional_formats=conditional_formats,
        property_types=property_types,
        link_constraint_bindings=link_constraint_bindings,
        interface_property_bindings=interface_property_bindings,
        identity_url=identity_url,
        identity_token=identity_token,
        checked_project_urn=checked_project_urn,
    )

    async with pool.acquire() as conn, conn.transaction():
        await _write_publish(
            conn,
            object_type_urn=object_type_urn,
            version=version,
            draft=draft,
            current=current,
            previous_version=previous_version,
            implements=implements,
            derived_properties=derived_properties,
            project_urn=project_urn,
            markings=markings,
            property_formats=property_formats,
            conditional_formats=conditional_formats,
            property_types=property_types,
        )

    _invalidate_published_cache(object_type_urn, current=current, draft=draft)
    return await get_object_type(pool, object_type_urn)
