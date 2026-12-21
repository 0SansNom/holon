"""Python dialect catalog stays aligned with the SQL connection dialog."""

from __future__ import annotations

import sys
from pathlib import Path
from unittest.mock import MagicMock

import pytest

REPO = Path(__file__).resolve().parents[3]
sys.modules.setdefault("asyncpg", MagicMock())
sys.path.insert(0, str(REPO / "libs"))
sys.path.insert(0, str(REPO / "services" / "connectivity"))

from app import sql_drivers  # noqa: E402
from holon_common.sql_ident import quote_identifier  # noqa: E402

_DIALOG_TSX = REPO / "services/experience/web/src/components/Sources/SqlConnectionDialog.tsx"


def test_frontend_new_connections_default_to_tls() -> None:
    """The dialog checks TLS for every new connection; the API default (TLS_BY_DEFAULT) stays per dialect."""
    source = _DIALOG_TSX.read_text()
    assert "editing.use_tls === true : true)" in source
    assert "TLS_BY_DEFAULT" not in source
    assert sql_drivers.resolve_use_tls("snowflake", True) is False


def test_wire_dialects_are_quote_dialects() -> None:
    for wire in sql_drivers.WIRE_DIALECTS:
        quote_identifier("orders", dialect=wire)
    with pytest.raises(ValueError):
        quote_identifier("orders", dialect="azure_synapse")
