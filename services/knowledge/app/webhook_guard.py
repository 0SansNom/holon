"""Where a tenant-configured webhook may point."""

from __future__ import annotations

import os

from holon_common.connector_safety import assert_http_url


def assert_webhook_allowed(url: str, *, resolve: bool = True) -> None:
    """A tenant's webhook gets the connectors' HTTP URL guard: http/https only,
    no platform, private or loopback target. The operator's own fallback URL is trusted."""
    if url == (os.environ.get("HOLON_ACTION_NOTIFY_WEBHOOK") or "").strip():
        return
    assert_http_url(url, resolve=resolve)
