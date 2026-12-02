"""Where a tenant-configured webhook may point."""

from __future__ import annotations

import os
from urllib.parse import urlsplit

from holon_common.connector_safety import assert_connector_host


def assert_webhook_allowed(url: str, *, resolve: bool = True) -> None:
    """A tenant's webhook gets the connectors' host guard: no platform,
    private or loopback target. The operator's own fallback URL is trusted."""
    if url == (os.environ.get("HOLON_ACTION_NOTIFY_WEBHOOK") or "").strip():
        return
    assert_connector_host(urlsplit(url).hostname or "", resolve=resolve)
