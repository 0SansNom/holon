"""The one translation from an ontology refusal to an HTTP error."""

from __future__ import annotations

from holon_common import HolonError

from .ontology.errors import AlreadyExists, OntologyError


def ontology_http_error(exc: ValueError, error_name: str) -> HolonError:
    """`error_name` names the route's failure (`XValidationFailed`); the
    error's class sets the status and the `reason` clients branch on."""
    reason = exc.code if isinstance(exc, OntologyError) else OntologyError.code
    status = exc.status if isinstance(exc, OntologyError) else OntologyError.status
    if status == 404:
        name = error_name.removesuffix("ValidationFailed") + "NotFound" if error_name.endswith("ValidationFailed") else error_name
        return HolonError.not_found(name, str(exc), reason=reason)
    if status == 409:
        suffix = "AlreadyExists" if isinstance(exc, AlreadyExists) else "Conflict"
        name = error_name.removesuffix("ValidationFailed") + suffix if error_name.endswith("ValidationFailed") else error_name
        return HolonError.conflict(name, str(exc), reason=reason)
    return HolonError.invalid_argument(error_name, str(exc), reason=reason)
