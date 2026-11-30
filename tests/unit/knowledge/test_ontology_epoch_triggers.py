"""Every ontology registry moves the cross-replica clock when it changes."""

from __future__ import annotations

import re
from pathlib import Path

import pytest

from app.ontology import versions

pytestmark = pytest.mark.unit

MIGRATIONS = Path(__file__).resolve().parents[3] / "services" / "knowledge" / "app" / "migrations"
_TRIGGER = re.compile(
    r"CREATE TRIGGER\s+\w+\s+AFTER\s+INSERT OR UPDATE OR DELETE\s+ON\s+(\w+)\s+"
    r"FOR EACH ROW EXECUTE FUNCTION holon_bump_ontology_epoch\(\)",
    re.IGNORECASE,
)


def _epoch_tables() -> set[str]:
    tables: set[str] = set()
    for migration in sorted(MIGRATIONS.glob("*.sql")):
        tables.update(_TRIGGER.findall(migration.read_text()))
    return tables


def test_every_registry_and_property_table_bumps_the_epoch() -> None:
    registry_tables = {table for _key, table, _column, _excluded in versions._REGISTRIES}
    missing = (registry_tables | {"object_type_property"}) - _epoch_tables()
    assert not missing, f"add an ontology_epoch trigger for {sorted(missing)}"
