"""Application Builder form submission rules."""

from __future__ import annotations

import os
import sys
from pathlib import Path

import pytest

os.environ.setdefault("HOLON_WORKSPACE_ID", "main")

REPO = Path(__file__).resolve().parents[3]
sys.path.insert(0, str(REPO / "libs"))
sys.path.insert(0, str(REPO / "services" / "experience"))

from app import application_builder  # noqa: E402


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
