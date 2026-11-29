"""In-process cache for compiled ontology definitions (SAS R7.7).

The cache is per process. Knowledge runs more than one replica, so a
write on another pod is not visible here until `observe_epoch` sees a
new `ontology_epoch` for the tenant and drops that tenant's entries.
The TTL is only a backstop. Write paths still call
`invalidate_object_type` so the writer itself does not wait for the
epoch check.
"""

from __future__ import annotations

import copy
import time
from typing import Any, Optional

_DEFAULT_TTL_SECONDS = 30.0
_store: dict[str, tuple[Any, float]] = {}
_epochs: dict[str, int] = {}


def _now() -> float:
    return time.monotonic()


def has(key: str) -> bool:
    item = _store.get(key)
    if item is None:
        return False
    _, expires_at = item
    if _now() >= expires_at:
        _store.pop(key, None)
        return False
    return True


def cached_keys() -> set[str]:
    return {key for key in list(_store) if has(key)}


def get(key: str) -> Optional[Any]:
    item = _store.get(key)
    if item is None:
        return None
    value, expires_at = item
    if _now() >= expires_at:
        _store.pop(key, None)
        return None
    return copy.deepcopy(value)


def put(key: str, value: Any, *, ttl_seconds: float = _DEFAULT_TTL_SECONDS) -> None:
    _store[key] = (copy.deepcopy(value), _now() + ttl_seconds)


def invalidate(*keys: str) -> None:
    for key in keys:
        _store.pop(key, None)


def invalidate_prefix(prefix: str) -> None:
    for key in [key for key in _store if key.startswith(prefix)]:
        _store.pop(key, None)


def object_type_key(urn: str) -> str:
    return f"ot:{urn}"


def object_type_dataset_key(tenant_id: str, source_dataset_urn: str) -> str:
    return f"ot-ds:{tenant_id}:{source_dataset_urn}"


def object_type_name_key(tenant_id: str, name: str) -> str:
    return f"ot-name:{tenant_id}:{name}"


def object_type_list_key(tenant_id: str) -> str:
    return f"ot-list:{tenant_id}"


def property_classifications_key(urn: str) -> str:
    return f"ot-props:{urn}"


def invalidate_object_type(*, urn: str, tenant_id: str | None = None) -> None:
    """Drop every cached view of one ObjectType, plus the tenant list."""
    invalidate(object_type_key(urn), property_classifications_key(urn))
    if tenant_id:
        invalidate_prefix(f"ot-ds:{tenant_id}:")
        invalidate_prefix(f"ot-name:{tenant_id}:")
        invalidate(object_type_list_key(tenant_id))
    else:
        # Dataset and list keys are tenant-scoped; without a tenant, drop
        # every list/dataset entry so a publish cannot serve a stale row.
        invalidate_prefix("ot-ds:")
        invalidate_prefix("ot-name:")
        invalidate_prefix("ot-list:")


def _tenant_cached(tenant_id: str) -> bool:
    list_key = object_type_list_key(tenant_id)
    prefixes = (
        f"ot:hl:{tenant_id}:",
        f"ot-props:hl:{tenant_id}:",
        f"ot-ds:{tenant_id}:",
        f"ot-name:{tenant_id}:",
    )
    return any(key == list_key or key.startswith(prefixes) for key in _store)


def drop_tenant(tenant_id: str) -> None:
    """Drop every cached definition for one tenant."""
    invalidate_prefix(f"ot:hl:{tenant_id}:")
    invalidate_prefix(f"ot-props:hl:{tenant_id}:")
    invalidate_prefix(f"ot-ds:{tenant_id}:")
    invalidate_prefix(f"ot-name:{tenant_id}:")
    invalidate(object_type_list_key(tenant_id))


def observe_epoch(tenant_id: str, epoch: int) -> None:
    """Record the tenant's ontology epoch. A change drops that tenant's cache.

    The first observation also drops leftover entries, so a process that
    cached definitions before it knew the epoch cannot keep them.
    """
    previous = _epochs.get(tenant_id)
    if previous == epoch:
        return
    dirty = previous is not None or _tenant_cached(tenant_id)
    _epochs[tenant_id] = epoch
    if dirty:
        drop_tenant(tenant_id)


def clear() -> None:
    _store.clear()
    _epochs.clear()
