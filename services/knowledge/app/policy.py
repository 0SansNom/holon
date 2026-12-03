"""Live confidential-visibility decision.

One question, one clock: can this principal's country see property values
of a protected classification (``confidential``, ``restricted``)? Asked of
OPA through ``check_abac``, cached five seconds per level and country.
OPA unreachable, or the circuit open, answers no — the caller masks.
"""

from __future__ import annotations

import logging
import time
from typing import Optional

from holon_common import Principal

logger = logging.getLogger("knowledge.policy")

_TTL_SECONDS = 5.0
PROTECTED_LEVELS = ("confidential", "restricted")

# (level, country) -> (visible, expires_at). ``None`` country is its own key.
_cache: dict[tuple[str, Optional[str]], tuple[bool, float]] = {}
_authz = None


def _now() -> float:
    return time.monotonic()


def bind_authz(authz) -> None:
    """Lifespan hook. Tests bind a fake; production binds PermissionClient."""
    global _authz
    _authz = authz
    clear_visibility_cache()


def clear_visibility_cache() -> None:
    _cache.clear()


async def level_visible(principal: Principal, level: str) -> bool:
    """True when this principal may read property values classified `level`."""
    if level not in PROTECTED_LEVELS:
        return True
    key = (level, principal.country)
    now = _now()
    cached = _cache.get(key)
    if cached is not None and now < cached[1]:
        return cached[0]

    authz = _authz
    if authz is None:
        return False
    try:
        visible = bool(await authz.check_abac(principal, {"classification": level}))
    except Exception:
        logger.warning(
            "%s visibility check failed for country %s; masking",
            level,
            principal.country,
            exc_info=True,
        )
        visible = False
    _cache[key] = (visible, now + _TTL_SECONDS)
    return visible


async def hidden_levels(principal: Principal) -> set[str]:
    """Protected classification levels this principal may not read."""
    return {level for level in PROTECTED_LEVELS if not await level_visible(principal, level)}


async def confidential_visible(principal: Principal) -> bool:
    return await level_visible(principal, "confidential")
