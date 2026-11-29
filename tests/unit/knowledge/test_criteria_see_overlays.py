"""Unit tests: submission criteria must see Action overlays."""

from __future__ import annotations

import json
import sys
import types
from pathlib import Path
from unittest.mock import MagicMock

REPO_ROOT = Path(__file__).resolve().parents[3]
KNOWLEDGE_DIR = REPO_ROOT / "services" / "knowledge"
LIBS = REPO_ROOT / "libs"
_STUBBED = ("asyncpg", "httpx", "pyiceberg", "pyiceberg.exceptions", "prometheus_client", "holon_common")


def _load():
    saved = {name: sys.modules.get(name) for name in _STUBBED}
    try:
        return _import_with_stubs()
    finally:
        # Later files in this directory import the real packages at collection.
        for name, module in saved.items():
            if module is None:
                sys.modules.pop(name, None)
            else:
                sys.modules[name] = module


def _import_with_stubs():
    sys.path.insert(0, str(LIBS))
    sys.path.insert(0, str(KNOWLEDGE_DIR))
    app = types.ModuleType("app")
    app.__path__ = [str(KNOWLEDGE_DIR / "app")]
    sys.modules.setdefault("app", app)
    for name in ("asyncpg", "httpx", "pyiceberg", "pyiceberg.exceptions", "prometheus_client"):
        sys.modules.setdefault(name, MagicMock())

    holon = types.ModuleType("holon_common")
    holon.HolonError = type("HolonError", (Exception,), {})
    holon.Principal = object
    holon.build_urn = lambda *a, **k: "urn"
    holon.outbox = MagicMock()
    holon.EventActor = object
    holon.EventEnvelope = object
    sys.modules.setdefault("holon_common", holon)

    actions_pkg = types.ModuleType("app.actions")
    actions_pkg.__path__ = [str(KNOWLEDGE_DIR / "app" / "actions")]
    sys.modules["app.actions"] = actions_pkg
    hardcoded = types.ModuleType("app.actions.hardcoded")
    hardcoded._event = lambda **k: k
    sys.modules["app.actions.hardcoded"] = hardcoded
    metrics = types.ModuleType("app.actions.metrics")
    metrics.ACTION_EVENTS = MagicMock()
    metrics.ACTION_EVENTS.labels.return_value.inc = lambda: None
    sys.modules["app.actions.metrics"] = metrics

    from app.actions.declarative import _evaluate_criteria  # noqa: E402
    from app.serving_store import overlay_edits  # noqa: E402

    return overlay_edits, _evaluate_criteria


overlay_edits, _evaluate_criteria = _load()


def test_overlay_merge_makes_cancelled_visible_to_criteria() -> None:
    base = {"id": 5, "status": "pending"}
    row = overlay_edits(base, {"cancelled": json.loads(json.dumps(True))}, {})
    assert row["cancelled"] is True

    criteria = [
        {
            "all": [
                {"property": "status", "operator": "eq", "value": "pending"},
                {"property": "cancelled", "operator": "neq", "value": True, "message": "already cancelled"},
            ],
            "message": "order is not cancellable",
        }
    ]
    # Without overlay → would pass; with overlay → refuse.
    assert _evaluate_criteria({"id": 5, "status": "pending"}, criteria) is None
    err = _evaluate_criteria(row, criteria)
    assert err == "order is not cancellable"


def test_closed_account_overlay_blocks_credit_hold() -> None:
    mapping = {"accountClosed": "account_closed"}
    row = overlay_edits({"id": 4, "account_closed": False}, {"accountClosed": True}, mapping)
    assert row["account_closed"] is True
    assert "accountClosed" not in row
    err = _evaluate_criteria(
        row,
        [
            {
                "property": "accountClosed",
                "operator": "neq",
                "value": True,
                "message": "cannot put a closed account on credit hold",
            }
        ],
        property_mapping=mapping,
    )
    assert err == "cannot put a closed account on credit hold"


def test_approver_recheck_skips_principal_criteria() -> None:
    criteria = [{"principal": "country", "operator": "eq", "value": "FR"}]
    assert _evaluate_criteria({}, criteria, principal=None) is not None
    assert _evaluate_criteria({}, criteria, principal=None, skip_principal=True) is None
