"""An Action's `writeback_dataset` names a Connectivity write target.

Checked when the Action is registered, over HTTP and outside the ontology
lock, with the caller's own token: the target must exist, and at least one
of the Action's property edits must be on its allow-list, since Connectivity
drops the others and refuses a write with nothing left.
"""

from __future__ import annotations

import os
from typing import Optional

import httpx

CONNECTIVITY_URL = os.environ.get("HOLON_CONNECTIVITY_URL", "http://connectivity:8000")


def bearer_token(authorization: Optional[str]) -> Optional[str]:
    if authorization and authorization.lower().startswith("bearer "):
        return authorization[7:].strip() or None
    return None


def _edited_properties(edits: list[dict]) -> set[str]:
    return {
        edit["property"].split(".", 1)[0]
        for edit in edits or []
        if isinstance(edit, dict) and isinstance(edit.get("property"), str)
    }


async def check_writeback_target(
    writeback_dataset: Optional[str],
    edits: list[dict],
    token: Optional[str],
    *,
    base_url: str = CONNECTIVITY_URL,
) -> None:
    if not writeback_dataset:
        return
    if not token:
        raise ValueError("writeback_dataset needs the caller's bearer token to be checked against Connectivity")
    try:
        async with httpx.AsyncClient(timeout=10.0) as client:
            response = await client.get(
                f"{base_url}/write-targets/{writeback_dataset}",
                headers={"Authorization": f"Bearer {token}"},
            )
    except httpx.HTTPError as exc:
        raise ConnectionError(f"Connectivity is unreachable to check writeback_dataset: {exc}") from exc
    if response.status_code == 404:
        raise ValueError(f"writeback_dataset {writeback_dataset!r} is not a registered Connectivity write target")
    if response.status_code == 403:
        raise ValueError(f"writeback_dataset {writeback_dataset!r} is not readable by the caller in Connectivity")
    if response.status_code != 200:
        raise ConnectionError(f"Connectivity answered {response.status_code} for writeback_dataset {writeback_dataset!r}")
    allowed = set((response.json() or {}).get("allowed_properties") or {})
    edited = _edited_properties(edits)
    if edited and not edited & allowed:
        raise ValueError(
            f"writeback_dataset {writeback_dataset!r} allows {sorted(allowed)}; "
            f"none of this Action's edits ({sorted(edited)}) would be written back"
        )
