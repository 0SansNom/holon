"""Lifecycle status and deprecation metadata helpers."""

from __future__ import annotations

from .errors import InvalidDefinition

from datetime import date, datetime
from typing import Any, Literal, Optional

LifecycleTarget = Literal["object_type", "property", "registry"]

# One axis: maturity. Whether a definition is a demo or endorsed is not a
# stage it moves through, so it has no place here.
VALID_LIFECYCLE_STATUSES = frozenset({"experimental", "active", "deprecated"})
PROPERTY_LIFECYCLE_STATUSES = VALID_LIFECYCLE_STATUSES
REGISTRY_LIFECYCLE_STATUSES = VALID_LIFECYCLE_STATUSES
OBJECT_TYPE_LIFECYCLE_STATUSES = VALID_LIFECYCLE_STATUSES
NON_DELETABLE_OBJECT_TYPE_STATUSES = frozenset({"active"})


def normalize_lifecycle_status(lifecycle_status: str) -> str:
    if lifecycle_status not in VALID_LIFECYCLE_STATUSES:
        raise InvalidDefinition(
            f"invalid lifecycle_status: {lifecycle_status!r} "
            f"(must be one of {sorted(VALID_LIFECYCLE_STATUSES)})"
        )
    return lifecycle_status


def assert_lifecycle_for_target(lifecycle_status: str, *, target: LifecycleTarget) -> str:
    """Validate a status is allowed on the given ontology target."""
    return normalize_lifecycle_status(lifecycle_status)


def effective_lifecycle(own: Optional[str], *parents: Optional[str]) -> str:
    """A definition is never more mature than what it depends on.

    Computed on read rather than written back, so a parent moving back to
    `active` restores every child's own status instead of leaving it
    overwritten.
    """
    status = own or "experimental"
    parent_statuses = [p or "experimental" for p in parents]
    if status == "deprecated" or "deprecated" in parent_statuses:
        return "deprecated"
    if status == "active" and "experimental" in parent_statuses:
        return "experimental"
    return status


def deprecation_blocks_use(lifecycle_status: Optional[str], deprecation_deadline: Any) -> bool:
    """A deprecated definition stays readable. The day after its deadline,
    new use (an Action invocation, a new dependency) is refused."""
    if lifecycle_status != "deprecated":
        return False
    try:
        deadline = _parse_deadline(deprecation_deadline)
    except ValueError:
        return False
    if deadline is None:
        return False
    return date.today() > deadline


def _parse_deadline(raw: Any) -> Optional[date]:
    if raw is None or raw == "":
        return None
    if isinstance(raw, date) and not isinstance(raw, datetime):
        return raw
    if isinstance(raw, datetime):
        return raw.date()
    if isinstance(raw, str):
        cleaned = raw.strip()
        if not cleaned:
            return None
        # Accept YYYY-MM-DD or full ISO datetime.
        try:
            return date.fromisoformat(cleaned[:10])
        except ValueError as exc:
            raise InvalidDefinition(
                f"deprecation_deadline must be an ISO date (YYYY-MM-DD), got {raw!r}"
            ) from exc
    raise InvalidDefinition(f"deprecation_deadline must be an ISO date, got {type(raw).__name__}")


def normalize_deprecation_metadata(
    lifecycle_status: str,
    *,
    deprecation_reason: Optional[str] = None,
    deprecation_deadline: Any = None,
    replacement_urn: Optional[str] = None,
    target: LifecycleTarget = "registry",
) -> dict[str, Any]:
    """Return `{lifecycle_status, deprecation_reason, deprecation_deadline, replacement_urn}`.

    When status is deprecated, reason and deadline are required (
    prompts for both); replacement is optional. Otherwise all three are
    cleared so stale deprecate metadata cannot linger after reactivation.
    """
    status = assert_lifecycle_for_target(lifecycle_status, target=target)
    if status != "deprecated":
        return {
            "lifecycle_status": status,
            "deprecation_reason": None,
            "deprecation_deadline": None,
            "replacement_urn": None,
        }

    reason = (deprecation_reason or "").strip()
    if not reason:
        raise InvalidDefinition("deprecation_reason is required when lifecycle_status is deprecated")
    if len(reason) > 2000:
        raise InvalidDefinition("deprecation_reason is too long (max 2000 characters)")

    deadline = _parse_deadline(deprecation_deadline)
    if deadline is None:
        raise InvalidDefinition("deprecation_deadline is required when lifecycle_status is deprecated")

    repl = (replacement_urn or "").strip() or None
    if repl is not None and len(repl) > 512:
        raise InvalidDefinition("replacement_urn is too long (max 512 characters)")

    return {
        "lifecycle_status": status,
        "deprecation_reason": reason,
        "deprecation_deadline": deadline,
        "replacement_urn": repl,
    }
