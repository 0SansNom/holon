"""Pure URN builders — no I/O, no DB, imported by every other module in
this package (and by `core.py`/routers outside it). Kept separate so
nothing here can accidentally grow a dependency on anything that isn't
itself equally dependency-free.
"""

from __future__ import annotations

from .errors import InvalidDefinition

import re

from holon_common import build_urn, parse_urn

_DEFINITION_NAME = re.compile(r"[A-Za-z0-9][A-Za-z0-9_.\-]{0,127}")


def validate_definition_name(name: str, *, kind: str) -> str:
    """Names are the tenant-wide key and the URN's last segment, so they
    must survive `parse_urn` unchanged."""
    if not isinstance(name, str) or not _DEFINITION_NAME.fullmatch(name):
        raise InvalidDefinition(
            f"invalid {kind} name {name!r}: use letters, digits, '_', '-' or '.', "
            f"starting with a letter or digit (max 128)"
        )
    return name


def object_type_urn(tenant_id: str, workspace_id: str, name: str) -> str:
    return build_urn(tenant_id, workspace_id, "object-type", name)


def relation_type_urn(tenant_id: str, workspace_id: str, name: str) -> str:
    return build_urn(tenant_id, workspace_id, "relation-type", name)


def workspace_urn(tenant_id: str, workspace_id: str) -> str:
    return build_urn(tenant_id, "global", "workspace", workspace_id)


def tenant_of(urn: str) -> str:
    return parse_urn(urn).tenant


def workspace_of(urn: str) -> str:
    return parse_urn(urn).workspace


def local_name(urn: str) -> str:
    return parse_urn(urn).id
