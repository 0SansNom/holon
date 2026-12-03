"""Changes to definitions that the rest of the service reacts to.

The ontology does not call the catalog or the authorization graph. A writer
announces what changed (`@emits`); the service subscribes once at startup
(`ontology_effects.py`). The same reactions then follow a change whether it
came from a route or a branch merge.

Two phases, both tied to the governed write that made the change:
- `before_commit`: runs inside the write, last; a failure rolls the change
  back. For external state the definition must not exist without.
- `after_commit`: runs once the change is visible to others; a failure is
  logged, the change stays.
"""

from __future__ import annotations

import functools
import inspect
from collections import defaultdict
from dataclasses import dataclass
from typing import Awaitable, Callable, Literal, Optional

from . import governance

Phase = Literal["before_commit", "after_commit"]
Kind = Literal["created", "updated", "deleted", "published"]


@dataclass(frozen=True)
class Change:
    registry: str
    kind: Kind
    row: Optional[dict]
    previous: Optional[dict]
    tenant_id: str
    workspace_id: Optional[str]


Handler = Callable[[Change], Awaitable[None]]
_handlers: dict[tuple[str, Phase], list[Handler]] = defaultdict(list)


def subscribe(registry: str, phase: Phase, handler: Handler) -> None:
    if handler not in _handlers[(registry, phase)]:
        _handlers[(registry, phase)].append(handler)


def unsubscribe_all() -> None:
    _handlers.clear()


def emit(change: Change) -> None:
    for phase, queue in (("before_commit", governance.before_commit), ("after_commit", governance.after_commit)):
        for handler in _handlers[(change.registry, phase)]:
            queue(functools.partial(handler, change))


def emits(
    registry: str,
    kind: Kind,
    *,
    previous: Optional[Callable[[dict], Awaitable[Optional[dict]]]] = None,
):
    """Announces the decorated writer's change once it has returned. Put it
    under `@governed`, so the change is announced inside that write.
    `previous` reads the definition before the write, from the call's
    arguments."""

    def decorate(fn):
        signature = inspect.signature(fn)

        @functools.wraps(fn)
        async def wrapper(*args, **kwargs):
            arguments = signature.bind(*args, **kwargs)
            arguments.apply_defaults()
            values = dict(arguments.arguments)
            before = await previous(values) if previous is not None else None
            result = await fn(*args, **kwargs)
            tenant_id = values.get("tenant_id") or governance.tenant_of(
                values.get("urn") or values["object_type_urn"]
            )
            emit(Change(
                registry=registry,
                kind=kind,
                row=result if isinstance(result, dict) and kind != "deleted" else None,
                previous=before,
                tenant_id=tenant_id,
                workspace_id=values.get("workspace_id") or governance.current_workspace(),
            ))
            return result

        return wrapper

    return decorate
