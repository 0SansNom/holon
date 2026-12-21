"""Application Builder: draft/promote races and form submission rules."""

from __future__ import annotations

import asyncio
import os
import sys
from pathlib import Path
from unittest.mock import AsyncMock

import pytest

os.environ.setdefault("HOLON_WORKSPACE_ID", "main")

REPO = Path(__file__).resolve().parents[3]
sys.path.insert(0, str(REPO / "libs"))
sys.path.insert(0, str(REPO / "services" / "experience"))

from app import application_builder  # noqa: E402


class FakePool:
    """Scripted `fetchrow` results and `execute` command tags."""

    def __init__(self, rows: list, tags: list[str]) -> None:
        self.rows = list(rows)
        self.tags = list(tags)
        self.executed: list[str] = []

    async def fetchrow(self, sql: str, *args):
        return self.rows.pop(0)

    async def execute(self, sql: str, *args) -> str:
        self.executed.append(sql)
        return self.tags.pop(0)


def _row(version: int, status: str, definition: dict | None = None) -> dict:
    return {
        "id": version * 10,
        "tenant_id": "acme",
        "name": "crm",
        "version": version,
        "status": status,
        "definition": definition or {"surfaces": []},
        "dependencies": {},
        "urn": "hl:acme:main:application:crm",
        "project_urn": None,
    }


@pytest.fixture(autouse=True)
def valid_definitions(monkeypatch):
    monkeypatch.setattr(application_builder, "_validate_definition", AsyncMock(return_value={}))


def _save(pool: FakePool):
    return asyncio.run(
        application_builder.create_or_update_draft(
            pool, None, tenant_id="acme", workspace_id="main", name="crm", definition={"surfaces": []},
            knowledge_url="k", intelligence_url="i", authorization="",
        )
    )


def _promote(pool: FakePool):
    return asyncio.run(
        application_builder.promote(
            pool, None, tenant_id="acme", name="crm", knowledge_url="k", intelligence_url="i", authorization="",
        )
    )


def test_draft_update_only_touches_a_row_still_in_draft() -> None:
    pool = FakePool([_row(1, "draft"), _row(1, "draft")], ["UPDATE 1"])
    _save(pool)
    assert "AND status = 'draft'" in pool.executed[0]


def test_save_racing_a_promote_creates_a_new_version_instead_of_rewriting_it() -> None:
    pool = FakePool(
        [_row(1, "draft"), _row(1, "promoted"), _row(2, "draft")],
        ["UPDATE 0", "INSERT 0 1"],
    )
    saved = _save(pool)
    assert pool.executed[0].startswith("UPDATE")
    assert pool.executed[1].startswith("INSERT") and "ON CONFLICT DO NOTHING" in pool.executed[1]
    assert saved["version"] == 2


def test_concurrent_first_saves_do_not_fail_on_the_unique_key() -> None:
    pool = FakePool([None, _row(1, "draft"), _row(1, "draft")], ["INSERT 0 0", "UPDATE 1"])
    saved = _save(pool)
    assert "ON CONFLICT DO NOTHING" in pool.executed[0]
    assert saved["version"] == 1


def test_save_gives_up_with_a_conflict_after_repeated_races() -> None:
    pool = FakePool([_row(1, "draft")] * 3, ["UPDATE 0"] * 3)
    with pytest.raises(application_builder.ConcurrentApplicationEdit):
        _save(pool)


def test_promote_is_conditional_on_the_validated_draft() -> None:
    pool = FakePool([_row(1, "draft"), _row(1, "promoted")], ["UPDATE 1"])
    promoted = _promote(pool)
    assert "status = 'draft'" in pool.executed[0] and "definition = $3::jsonb" in pool.executed[0]
    assert promoted["status"] == "promoted"


def test_promote_losing_a_race_is_a_conflict() -> None:
    pool = FakePool([_row(1, "draft")], ["UPDATE 0"])
    with pytest.raises(application_builder.ConcurrentApplicationEdit):
        _promote(pool)


_FORM = {"action": "Customer.setLimit", "fields": [{"name": "limit", "type": "integer", "required": True}]}


def test_form_integer_field_rejects_booleans() -> None:
    with pytest.raises(application_builder.FormValidationError):
        application_builder.validate_form_submission(_FORM, {"limit": True})
    application_builder.validate_form_submission(_FORM, {"limit": 5})


def test_form_action_request_wraps_fields_as_parameters() -> None:
    assert application_builder.form_action_request("crm", {"limit": 5}) == {
        "reason": "submitted from application 'crm' form",
        "parameters": {"limit": 5},
    }
    assert application_builder.form_action_request("crm", {"reason": "late payer"}) == {
        "reason": "late payer",
        "parameters": {"reason": "late payer"},
    }
