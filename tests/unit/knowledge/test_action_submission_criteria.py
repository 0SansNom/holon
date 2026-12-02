"""Unit tests for P2b submission criteria validation + evaluation."""

from __future__ import annotations

import os

import pytest

for _key, _value in {
    "HOLON_TENANT_ID": "acme", "HOLON_WORKSPACE_ID": "main", "HOLON_JWT_SECRET": "unit-test-jwt-secret-must-be-long",
    "HOLON_ICEBERG_CATALOG_URI": "http://localhost:8181", "HOLON_ICEBERG_WAREHOUSE": "s3://warehouse",
    "HOLON_S3_ENDPOINT": "http://localhost:9000", "AWS_ACCESS_KEY_ID": "test", "AWS_SECRET_ACCESS_KEY": "test",
    "AWS_REGION": "us-east-1",
}.items():
    os.environ.setdefault(_key, _value)

from app.actions.declarative import _evaluate_criteria  # noqa: E402
from app.ontology.action_types import validate_submission_criterion  # noqa: E402
from holon_common.auth import Principal  # noqa: E402

pytestmark = pytest.mark.unit


def test_validate_all_any_and_message() -> None:
    validate_submission_criterion(
        {
            "any": [
                {"property": "status", "operator": "eq", "value": "open"},
                {"property": "status", "operator": "eq", "value": "pending"},
            ],
            "message": "must be open or pending",
        }
    )
    validate_submission_criterion(
        {"principal": "type", "operator": "eq", "value": "user", "message": "humans only"}
    )


def test_evaluate_any_and_principal() -> None:
    principal = Principal(
        urn="hl:acme:user:jdoe",
        type="user",
        tenant_id="acme",
        display_name="Jane",
    )
    assert (
        _evaluate_criteria(
            {"status": "closed"},
            [
                {
                    "any": [
                        {"property": "status", "operator": "eq", "value": "open"},
                        {"property": "status", "operator": "eq", "value": "closed"},
                    ]
                }
            ],
            principal=principal,
        )
        is None
    )
    err = _evaluate_criteria(
        {"status": "open"},
        [{"principal": "type", "operator": "eq", "value": "agent", "message": "agents only"}],
        principal=principal,
    )
    assert err == "agents only"


def test_approval_window_cannot_outlive_the_cap() -> None:
    from datetime import timedelta

    from app.actions.approval import APPROVAL_TTL, assert_not_self_approval, bounded_approval_ttl

    assert bounded_approval_ttl(None) == APPROVAL_TTL
    assert bounded_approval_ttl(30) == timedelta(seconds=30)
    assert bounded_approval_ttl(10**9) == APPROVAL_TTL
    with pytest.raises(ValueError):
        bounded_approval_ttl(0)
    with pytest.raises(ValueError):
        assert_not_self_approval("hl:acme:global:user:jdoe", "hl:acme:global:user:jdoe")


def test_failure_message_does_not_include_the_stored_value() -> None:
    err = _evaluate_criteria(
        {"salary": "84000"},
        [{"property": "salary", "operator": "eq", "value": "1"}],
        principal=None,
    )
    assert err is not None
    assert "84000" not in err
    assert "salary" in err


def test_reject_bad_group() -> None:
    with pytest.raises(ValueError, match="exactly one"):
        validate_submission_criterion({"all": [], "any": []})
