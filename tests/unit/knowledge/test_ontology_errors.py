"""An ontology refusal carries its kind; the router translates it in one place."""

from __future__ import annotations

import pytest

from app.ontology import errors
from app.ontology_http import ontology_http_error

pytestmark = pytest.mark.unit


@pytest.mark.parametrize(
    ("exc", "status", "name", "reason"),
    [
        (errors.InvalidDefinition("bad name"), 400, "ThingValidationFailed", "InvalidDefinition"),
        (errors.UnknownReference("unknown value type"), 400, "ThingValidationFailed", "UnknownReference"),
        (errors.NotFound("unknown thing"), 404, "ThingNotFound", "NotFound"),
        (errors.AlreadyExists("thing exists"), 409, "ThingAlreadyExists", "AlreadyExists"),
        (errors.StateConflict("still used"), 409, "ThingConflict", "StateConflict"),
        (errors.RestoreBlocked("orphans"), 409, "ThingConflict", "RestoreBlocked"),
        (ValueError("plain"), 400, "ThingValidationFailed", "InvalidDefinition"),
    ],
)
def test_the_error_class_decides_status_name_and_reason(exc, status, name, reason) -> None:
    http = ontology_http_error(exc, "ThingValidationFailed")
    assert (http.status_code, http.error_name, http.parameters["reason"]) == (status, name, reason)
    assert str(exc) in http.detail


def test_a_route_specific_name_is_kept_for_conflicts() -> None:
    http = ontology_http_error(errors.RestoreBlocked("orphans"), "OntologyRestoreBlocked")
    assert (http.status_code, http.error_name) == (409, "OntologyRestoreBlocked")


def test_every_ontology_error_is_still_a_value_error() -> None:
    assert all(issubclass(cls, ValueError) for cls in (
        errors.InvalidDefinition, errors.UnknownReference, errors.NotFound,
        errors.AlreadyExists, errors.StateConflict, errors.RestoreBlocked,
    ))
