"""The scheduler's per-minute lookups have indexes, added by a bounded migration."""

from __future__ import annotations

import re
from pathlib import Path

import pytest

pytestmark = pytest.mark.unit

_MIGRATION = (
    Path(__file__).resolve().parents[3]
    / "services" / "connectivity" / "app" / "migrations" / "0013_scheduler_lookup_indexes.sql"
)


def _statements() -> list[str]:
    text = "\n".join(line for line in _MIGRATION.read_text().splitlines() if not line.startswith("--"))
    return [" ".join(part.split()) for part in text.split(";") if part.strip()]


def test_timeouts_come_first() -> None:
    statements = _statements()
    assert statements[0].startswith("SET LOCAL lock_timeout")
    assert statements[1].startswith("SET LOCAL statement_timeout")


@pytest.mark.parametrize(
    "table, columns",
    [
        ("sync_run", "tenant_id, dataset_urn, finished_at DESC"),
        ("sync_failure", "tenant_id, dataset_urn, finished_at DESC"),
        ("pipeline_run", "tenant_id, pipeline_name, id DESC"),
    ],
)
def test_scheduler_lookups_are_indexed(table: str, columns: str) -> None:
    pattern = re.compile(rf"CREATE INDEX IF NOT EXISTS \w+ ON {table} \({re.escape(columns)}\)")
    assert any(pattern.fullmatch(statement) for statement in _statements())
