"""Instance reads and relation-neighbor traversal."""

from __future__ import annotations

import asyncio
from datetime import datetime
from typing import Optional

from holon_common import HolonError, Principal

from . import core, ontology, serving_store
from .serving_store import instance_key


async def _with_edits(object_type: str, tenant_id: str, rows: list[dict]) -> list[dict]:
    """Pending Action edits laid over serving-store rows, on their columns —
    before markings and masking, so an edited value is protected exactly
    like a stored one."""
    if not rows:
        return rows
    definition = await ontology.get_object_type_by_name(core.pool, tenant_id, object_type)
    mapping = (definition or {}).get("property_mapping") or {}
    edits = await serving_store.load_edits(core.pool, object_type, tenant_id, [instance_key(r) for r in rows])
    if not edits:
        return rows
    return [serving_store.overlay_edits(r, edits.get(instance_key(r), {}), mapping) for r in rows]


def _fk_filtered_fetch(fetch_fn, filter_column: str):
    """Adapts a `fetch_generic` partial (which only understands
    `filter_column`/`filter_value`) to `_resolve_many`'s calling
    convention — `fetch_fn(**{filter_kwarg: filter_value}, **iceberg_config)`.
    """
    def _call(**kwargs):
        filter_value = kwargs.pop(filter_column, None)
        return fetch_fn(filter_column=filter_column, filter_value=filter_value, **kwargs)
    return _call


def _ids_page(ids: list, *, after_id: Optional[str]) -> list[str]:
    """Neighbor ids, unique, in keyset order, after `after_id`."""
    from .paging import _sort_key

    ordered = sorted({str(i) for i in ids}, key=_sort_key)
    if after_id is None:
        return ordered
    after = _sort_key(after_id)
    return [i for i in ordered if _sort_key(i) > after]


async def _resolve_ids_page(
    object_type: str, tenant_id: str, ids: list[str], *, principal: Principal, object_type_urn: str,
    limit: Optional[int],
) -> list[dict]:
    """Rows of `ids` in order, read in chunks until `limit` rows survive
    markings: only the rows of one page are read."""
    if limit is None:
        return await _resolve_many_by_ids(
            object_type, tenant_id, ids, principal=principal, object_type_urn=object_type_urn
        )
    collected: list[dict] = []
    start = 0
    while start < len(ids) and len(collected) < limit:
        chunk = ids[start : start + max((limit - len(collected)) * 2, 16)]
        start += len(chunk)
        collected.extend(await _resolve_many_by_ids(
            object_type, tenant_id, chunk, principal=principal, object_type_urn=object_type_urn
        ))
    return collected[:limit]


async def _is_property_masked(principal: Principal, object_type_urn: str, prop_name: str, column: str | None = None) -> bool:
    """True when `prop_name` (or its backing `column`) is classified at a level hidden from `principal`."""
    from . import policy

    hidden = await policy.hidden_levels(principal)
    if not hidden:
        return False
    classifications = await ontology.get_property_classifications(core.pool, object_type_urn)
    if classifications.get(prop_name) in hidden:
        return True
    if column and classifications.get(column) in hidden:
        return True
    return False


async def _resolve_relation_neighbors(
    relation: dict, current_type: str, current_id, current_row: dict, principal: Principal,
    *, authorized_types: set[str], property_mapping_cache: dict[str, dict],
    after_id: Optional[str] = None, limit: Optional[int] = None,
) -> Optional[tuple[str, list[dict], str]]:
    """Applies one RelationType to one instance, in whichever direction
    `current_type` sits on. Supports foreign_key, join_dataset (M:N), and
    object_backed storage kinds.

    With `limit`, at most `limit` neighbors after `after_id` are read, in
    keyset order.
    """
    source_name = relation["source_object_type_urn"].rsplit(":", 1)[-1]
    target_name = relation["target_object_type_urn"].rsplit(":", 1)[-1]
    if current_type not in (source_name, target_name):
        return None

    storage = relation.get("storage_kind") or "foreign_key"

    if storage == "join_dataset":
        return await _resolve_join_dataset_neighbors(
            relation, current_type, current_id, principal,
            source_name=source_name, target_name=target_name,
            authorized_types=authorized_types, after_id=after_id, limit=limit,
        )

    if storage == "object_backed":
        return await _resolve_object_backed_neighbors(
            relation, current_type, current_id, principal,
            source_name=source_name, target_name=target_name,
            authorized_types=authorized_types,
            property_mapping_cache=property_mapping_cache,
            after_id=after_id, limit=limit,
        )

    mapping = property_mapping_cache.get(relation["source_object_type_urn"])
    if mapping is None:
        source_definition = await ontology.get_object_type(core.pool, relation["source_object_type_urn"])
        if source_definition is None:
            return None
        mapping = source_definition["property_mapping"]
        property_mapping_cache[relation["source_object_type_urn"]] = mapping
    col = mapping.get(relation["source_property"])
    if col is None:
        return None

    if current_type == source_name:
        neighbor_type = target_name
        handle = await core._type_handle(neighbor_type, principal.tenant_id)
        if handle is None:
            return None
        fk_value = current_row.get(col)
        if fk_value is None:
            return None
        if after_id is not None:
            return neighbor_type, [], "toward_one"
        if neighbor_type not in authorized_types:
            if not await core._is_authorized_read(principal, handle["urn"]):
                return None
            authorized_types.add(neighbor_type)
        neighbor_row = await _resolve_one(
            neighbor_type, principal.tenant_id, fk_value, handle["fetch_fn"], handle["id_kwarg"], principal=principal,
        )
        return neighbor_type, ([neighbor_row] if neighbor_row is not None else []), "toward_one"

    neighbor_type = source_name
    handle = await core._type_handle(neighbor_type, principal.tenant_id)
    if handle is None:
        return None
    if neighbor_type not in authorized_types:
        if not await core._is_authorized_read(principal, handle["urn"]):
            return None
        authorized_types.add(neighbor_type)
    if await _is_property_masked(principal, handle["urn"], relation["source_property"], col):
        return neighbor_type, [], "toward_many"
    fetch_fn = _fk_filtered_fetch(handle["fetch_fn"], col)
    neighbor_rows = await _resolve_many(
        neighbor_type, principal.tenant_id, fetch_fn, principal=principal,
        filter_column=col, filter_kwarg=col, filter_value=current_id,
        filter_property=relation["source_property"],
        after_id=after_id, limit=limit,
    )
    return neighbor_type, neighbor_rows, "toward_many"


async def _resolve_join_dataset_neighbors(
    relation: dict, current_type: str, current_id, principal: Principal,
    *, source_name: str, target_name: str, authorized_types: set[str],
    after_id: Optional[str] = None, limit: Optional[int] = None,
) -> Optional[tuple[str, list[dict], str]]:
    from . import link_overlays, relation_links

    join_urn = relation.get("join_dataset_urn")
    src_col = relation.get("join_source_column")
    tgt_col = relation.get("join_target_column")
    if not join_urn or not src_col or not tgt_col:
        return None

    as_source = current_type == source_name
    neighbor_type = target_name if as_source else source_name
    direction = "toward_many"
    from . import catalog

    await catalog.ensure_join_links_materialized(core.pool, relation, core.iceberg_kwargs(principal.tenant_id))
    base_ids, overlays = await asyncio.gather(
        relation_links.list_neighbor_ids(
            core.pool,
            tenant_id=principal.tenant_id,
            relation_urn=relation["urn"],
            current_id=current_id,
            as_source=as_source,
        ),
        link_overlays.list_overlays_for_instance(
            core.pool,
            tenant_id=principal.tenant_id,
            relation_urn=relation["urn"],
            current_id=current_id,
            as_source=as_source,
        ),
    )
    current = str(current_id)
    base_pairs = (
        [(current, nid) for nid in base_ids] if as_source else [(nid, current) for nid in base_ids]
    )
    pairs = link_overlays.merge_pair_set(base_pairs, overlays)
    neighbor_ids = [t for s, t in pairs if s == current] if as_source else [s for s, t in pairs if t == current]

    handle = await core._type_handle(neighbor_type, principal.tenant_id)
    if handle is None:
        return None
    if neighbor_type not in authorized_types:
        if not await core._is_authorized_read(principal, handle["urn"]):
            return None
        authorized_types.add(neighbor_type)
    neighbors = await _resolve_ids_page(
        neighbor_type, principal.tenant_id, _ids_page(neighbor_ids, after_id=after_id),
        principal=principal, object_type_urn=handle["urn"], limit=limit,
    )
    return neighbor_type, neighbors, direction


async def _resolve_object_backed_neighbors(
    relation: dict, current_type: str, current_id, principal: Principal,
    *, source_name: str, target_name: str, authorized_types: set[str],
    property_mapping_cache: dict[str, dict],
    after_id: Optional[str] = None, limit: Optional[int] = None,
) -> Optional[tuple[str, list[dict], str]]:
    from . import link_overlays

    mid_urn = relation.get("mid_object_type_urn")
    mid_src_prop = relation.get("mid_source_property")
    mid_tgt_prop = relation.get("mid_target_property")
    if not mid_urn or not mid_src_prop or not mid_tgt_prop:
        return None
    mid_name = mid_urn.rsplit(":", 1)[-1]
    mid_def = await ontology.get_object_type(core.pool, mid_urn)
    if mid_def is None:
        return None
    mid_mapping = mid_def["property_mapping"]
    property_mapping_cache[mid_urn] = mid_mapping
    src_col = mid_mapping.get(mid_src_prop)
    tgt_col = mid_mapping.get(mid_tgt_prop)
    if not src_col or not tgt_col:
        return None

    mid_handle = await core._type_handle(mid_name, principal.tenant_id)
    if mid_handle is None:
        return None
    if mid_name not in authorized_types:
        if not await core._is_authorized_read(principal, mid_handle["urn"]):
            return None
        authorized_types.add(mid_name)

    if current_type == source_name:
        filter_col, filter_prop, project_col, neighbor_type = src_col, mid_src_prop, tgt_col, target_name
        project_prop = mid_tgt_prop
        filter_is_source = True
    else:
        filter_col, filter_prop, project_col, neighbor_type = tgt_col, mid_tgt_prop, src_col, source_name
        project_prop = mid_src_prop
        filter_is_source = False

    if (
        await _is_property_masked(principal, mid_handle["urn"], filter_prop, filter_col)
        or await _is_property_masked(principal, mid_handle["urn"], project_prop, project_col)
    ):
        return neighbor_type, [], "toward_many"

    fetch_fn = _fk_filtered_fetch(mid_handle["fetch_fn"], filter_col)
    mid_rows = await _resolve_many(
        mid_name, principal.tenant_id, fetch_fn, principal=principal,
        filter_column=filter_col, filter_kwarg=filter_col, filter_value=current_id,
        filter_property=filter_prop,
    )
    overlays = await link_overlays.list_overlays_for_instance(
        core.pool,
        tenant_id=principal.tenant_id,
        relation_urn=relation["urn"],
        current_id=current_id,
        as_source=filter_is_source,
    )
    mid_rows = link_overlays.filter_deleted_mids(mid_rows, overlays, src_col=src_col, tgt_col=tgt_col)
    mid_rows = mid_rows + link_overlays.overlay_mid_rows(
        overlays,
        src_col=src_col,
        tgt_col=tgt_col,
        current_id=current_id,
        filter_is_source=filter_is_source,
    )

    neighbor_ids = [r.get(project_col) for r in mid_rows if r.get(project_col) is not None]
    handle = await core._type_handle(neighbor_type, principal.tenant_id)
    if handle is None:
        return None
    if neighbor_type not in authorized_types:
        if not await core._is_authorized_read(principal, handle["urn"]):
            return None
        authorized_types.add(neighbor_type)
    neighbors = await _resolve_ids_page(
        neighbor_type, principal.tenant_id, _ids_page(neighbor_ids, after_id=after_id),
        principal=principal, object_type_urn=handle["urn"], limit=limit,
    )
    attached: list[dict] = []
    for row in neighbors:
        matching_mids = [m for m in mid_rows if str(m.get(project_col)) == instance_key(row)]
        if matching_mids:
            attached.append({**row, "_link_object": matching_mids[0], "_link_object_type": mid_name})
        else:
            attached.append(row)
    return neighbor_type, attached, "toward_many"


async def _grouped_visible(
    object_type: str, object_type_urn: str, tenant_id: str, rows: list[dict], principal: Principal,
    group_of,
) -> dict[str, list[dict]]:
    """Edits, markings and masking applied to `rows`, grouped by `group_of`
    taken before masking: a masked link column still links."""
    rows = await _with_edits(object_type, tenant_id, rows)
    rows = await core._filter_by_instance_markings(object_type_urn, tenant_id, principal, rows)
    if not rows:
        return {}
    groups = {instance_key(row): group_of(row) for row in rows}
    masked = await core._mask_and_derive(object_type_urn, principal, rows)
    out: dict[str, list[dict]] = {}
    for row in masked:
        for group in groups.get(instance_key(row)) or []:
            out.setdefault(group, []).append(row)
    return out


async def _readable_handle(neighbor_type: str, principal: Principal, authorized_types: set[str]) -> Optional[dict]:
    handle = await core._type_handle(neighbor_type, principal.tenant_id)
    if handle is None:
        return None
    if neighbor_type not in authorized_types:
        if not await core._is_authorized_read(principal, handle["urn"]):
            return None
        authorized_types.add(neighbor_type)
    return handle


async def _neighbors_by_ids(
    neighbor_type: str, handle: dict, wanted: dict[str, list[str]], principal: Principal,
) -> dict[str, list[dict]]:
    """`wanted` maps each current id to neighbor ids; one read for all of them."""
    ids = sorted({nid for nids in wanted.values() for nid in nids})
    rows = await _resolve_many_by_ids(
        neighbor_type, principal.tenant_id, ids, principal=principal, object_type_urn=handle["urn"]
    )
    by_id = {instance_key(row): row for row in rows}
    return {
        current: [by_id[nid] for nid in nids if nid in by_id]
        for current, nids in wanted.items()
    }


async def _resolve_relation_neighbors_many(
    relation: dict, current_type: str, current_rows: list[dict], principal: Principal,
    *, authorized_types: set[str], property_mapping_cache: dict[str, dict],
) -> Optional[tuple[str, dict[str, list[dict]]]]:
    """`_resolve_relation_neighbors` for a whole page: one read per hop
    instead of one per instance. Returns the neighbor type and each current
    instance's neighbors, by its instance id."""
    from . import link_overlays, relation_links

    source_name = relation["source_object_type_urn"].rsplit(":", 1)[-1]
    target_name = relation["target_object_type_urn"].rsplit(":", 1)[-1]
    if current_type not in (source_name, target_name):
        return None
    current_ids = [instance_key(row) for row in current_rows]
    storage = relation.get("storage_kind") or "foreign_key"
    tenant_id = principal.tenant_id

    if storage == "join_dataset":
        if not relation.get("join_dataset_urn") or not relation.get("join_source_column") or not relation.get("join_target_column"):
            return None
        as_source = current_type == source_name
        neighbor_type = target_name if as_source else source_name
        from . import catalog

        await catalog.ensure_join_links_materialized(core.pool, relation, core.iceberg_kwargs(tenant_id))
        base_pairs, overlays = await asyncio.gather(
            relation_links.list_neighbor_pairs(
                core.pool, tenant_id=tenant_id, relation_urn=relation["urn"], current_ids=current_ids, as_source=as_source,
            ),
            link_overlays.list_overlays_for_instances(
                core.pool, tenant_id=tenant_id, relation_urn=relation["urn"], current_ids=current_ids, as_source=as_source,
            ),
        )
        wanted: dict[str, list[str]] = {current: [] for current in current_ids}
        for s, t in link_overlays.merge_pair_set(base_pairs, overlays):
            current, neighbor = (s, t) if as_source else (t, s)
            if current in wanted:
                wanted[current].append(neighbor)
        handle = await _readable_handle(neighbor_type, principal, authorized_types)
        if handle is None:
            return None
        return neighbor_type, await _neighbors_by_ids(neighbor_type, handle, wanted, principal)

    if storage == "object_backed":
        mid_urn = relation.get("mid_object_type_urn")
        mid_src_prop = relation.get("mid_source_property")
        mid_tgt_prop = relation.get("mid_target_property")
        if not mid_urn or not mid_src_prop or not mid_tgt_prop:
            return None
        mid_name = mid_urn.rsplit(":", 1)[-1]
        mid_def = await ontology.get_object_type(core.pool, mid_urn)
        if mid_def is None:
            return None
        mid_mapping = mid_def["property_mapping"]
        property_mapping_cache[mid_urn] = mid_mapping
        src_col = mid_mapping.get(mid_src_prop)
        tgt_col = mid_mapping.get(mid_tgt_prop)
        if not src_col or not tgt_col:
            return None
        mid_handle = await _readable_handle(mid_name, principal, authorized_types)
        if mid_handle is None:
            return None
        filter_is_source = current_type == source_name
        filter_col, filter_prop, project_col = (
            (src_col, mid_src_prop, tgt_col) if filter_is_source else (tgt_col, mid_tgt_prop, src_col)
        )
        project_prop = mid_tgt_prop if filter_is_source else mid_src_prop
        neighbor_type = target_name if filter_is_source else source_name
        if (
            await _is_property_masked(principal, mid_handle["urn"], filter_prop, filter_col)
            or await _is_property_masked(principal, mid_handle["urn"], project_prop, project_col)
        ):
            return neighbor_type, {current: [] for current in current_ids}
        stored = await serving_store.list_instances_by_values(
            core.pool, mid_name, tenant_id, column=filter_col, values=current_ids, edit_property=filter_prop,
        )
        mids = await _grouped_visible(
            mid_name, mid_handle["urn"], tenant_id, stored, principal,
            lambda row: [str(row.get(filter_col))],
        )
        overlays = await link_overlays.list_overlays_for_instances(
            core.pool, tenant_id=tenant_id, relation_urn=relation["urn"], current_ids=current_ids,
            as_source=filter_is_source,
        )
        wanted = {}
        for current in current_ids:
            rows = link_overlays.filter_deleted_mids(mids.get(current, []), overlays, src_col=src_col, tgt_col=tgt_col)
            rows = rows + link_overlays.overlay_mid_rows(
                overlays, src_col=src_col, tgt_col=tgt_col, current_id=current, filter_is_source=filter_is_source,
            )
            wanted[current] = [str(r.get(project_col)) for r in rows if r.get(project_col) is not None]
        handle = await _readable_handle(neighbor_type, principal, authorized_types)
        if handle is None:
            return None
        return neighbor_type, await _neighbors_by_ids(neighbor_type, handle, wanted, principal)

    mapping = property_mapping_cache.get(relation["source_object_type_urn"])
    if mapping is None:
        source_definition = await ontology.get_object_type(core.pool, relation["source_object_type_urn"])
        if source_definition is None:
            return None
        mapping = source_definition["property_mapping"]
        property_mapping_cache[relation["source_object_type_urn"]] = mapping
    col = mapping.get(relation["source_property"])
    if col is None:
        return None

    if current_type == source_name:
        handle = await _readable_handle(target_name, principal, authorized_types)
        if handle is None:
            return None
        wanted = {
            instance_key(row): ([str(row[col])] if row.get(col) is not None else [])
            for row in current_rows
        }
        return target_name, await _neighbors_by_ids(target_name, handle, wanted, principal)

    handle = await _readable_handle(source_name, principal, authorized_types)
    if handle is None:
        return None
    if await _is_property_masked(principal, handle["urn"], relation["source_property"], col):
        return source_name, {current: [] for current in current_ids}
    stored = await serving_store.list_instances_by_values(
        core.pool, source_name, tenant_id, column=col, values=current_ids, edit_property=relation["source_property"],
    )
    children = await _grouped_visible(
        source_name, handle["urn"], tenant_id, stored, principal, lambda row: [str(row.get(col))],
    )
    return source_name, {current: children.get(current, []) for current in current_ids}


async def _resolve_many_by_ids(
    object_type: str,
    tenant_id: str,
    instance_ids: list,
    *,
    principal: Principal,
    object_type_urn: str,
) -> list[dict]:
    rows = await serving_store.get_instances(core.pool, object_type, tenant_id, instance_ids)
    if not rows:
        return []
    rows = await _with_edits(object_type, tenant_id, rows)
    filtered = await core._filter_by_instance_markings(object_type_urn, tenant_id, principal, rows)
    if not filtered:
        return []
    return await core._mask_and_derive(object_type_urn, principal, filtered)


async def _resolve_one(
    object_type: str,
    tenant_id: str,
    instance_id,
    fetch_fn,
    id_kwarg: str,
    *,
    principal: Principal,
    as_of: Optional[datetime] = None,
) -> Optional[dict]:
    """Serving-store read. A miss here means nothing has been
    materialized for this key yet — 404, not a live Iceberg scan.

    `as_of` historical read takes a different path entirely:
    a historical read either has recorded history to answer from or it
    doesn't.

    Property masking (and, after it, derived-property computation) is
    applied here unconditionally — this function (and `_resolve_many`
    below) is the single read choke point, so every one of the
    dozen-plus object-read endpoints gets it without a per-endpoint call.
    """
    object_type_urn = await core._object_type_urn_for(object_type, tenant_id)

    if as_of is not None:
        row = await serving_store.get_instance_as_of(core.pool, object_type, tenant_id, instance_id, as_of)
        if row is None:
            return None
        filtered = await core._filter_by_instance_markings(object_type_urn, tenant_id, principal, [row])
        if not filtered:
            return None
        return (await core._mask_and_derive(object_type_urn, principal, filtered))[0]

    data = await serving_store.get_instance(core.pool, object_type, tenant_id, instance_id)
    if data is not None:
        data = (await _with_edits(object_type, tenant_id, [data]))[0]
        filtered = await core._filter_by_instance_markings(object_type_urn, tenant_id, principal, [data])
        if not filtered:
            return None
        return (await core._mask_and_derive(object_type_urn, principal, filtered))[0]
    if await serving_store.is_tombstoned(core.pool, object_type, tenant_id, instance_id):
        return None
    return None


async def instance_not_found(
    object_type: str, tenant_id: str, instance_id, *, as_of: Optional[datetime] = None
) -> HolonError:
    """The 404 for a `_resolve_one` miss. Called only after the caller passed
    the ObjectType read check, so saying the type has no data yet reveals
    nothing about the instance; a marking-denied instance stays a plain miss.
    """
    if as_of is None and not await serving_store.is_materialized(core.pool, object_type, tenant_id):
        return HolonError.not_found(
            "ObjectTypeNotMaterialized",
            f"{object_type} has not been materialized yet; instances become readable after its first sync",
            object_type=object_type,
            instance_id=instance_id,
        )
    detail = f"{object_type}/{instance_id} not found"
    if as_of is not None:
        detail += f" as of {as_of.isoformat()} (no history recorded yet at that time)"
    return HolonError.not_found("ObjectInstanceNotFound", detail, object_type=object_type, instance_id=instance_id)


async def _resolve_many(
    object_type: str,
    tenant_id: str,
    fetch_fn,
    *,
    principal: Principal,
    filter_column: Optional[str] = None,
    filter_kwarg: Optional[str] = None,
    filter_value=None,
    filter_property: Optional[str] = None,
    after_id: Optional[str] = None,
    limit: Optional[int] = None,
) -> list[dict]:
    """Resolve instances, keyset-paged at the serving store.

    With `limit`, keeps reading until `limit` rows survive markings or the
    store is exhausted — a heavily marked type never ends a page early. A
    serving-store miss is an empty list; Iceberg is not scanned for
    instance reads.
    """
    object_type_urn = await core._object_type_urn_for(object_type, tenant_id)
    collected: list[dict] = []
    cursor = after_id
    while True:
        need = None if limit is None else limit - len(collected)
        batch_limit = 500 if need is None else max(need * 2, 16)
        batch = await serving_store.list_instances(
            core.pool,
            object_type,
            tenant_id,
            filter_column=filter_column,
            filter_value=filter_value,
            filter_property=filter_property,
            after_id=cursor,
            limit=batch_limit,
        )
        if not batch:
            break
        cursor = instance_key(batch[-1])
        batch = await _with_edits(object_type, tenant_id, batch)
        filtered = await core._filter_by_instance_markings(object_type_urn, tenant_id, principal, batch)
        collected.extend(await core._mask_and_derive(object_type_urn, principal, filtered))
        if limit is not None and len(collected) >= limit:
            return collected[:limit]
        if len(batch) < batch_limit:
            break
    return collected
