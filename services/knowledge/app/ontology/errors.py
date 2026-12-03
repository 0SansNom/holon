"""Why an ontology write was refused, as a type rather than a sentence.

Every error is a `ValueError`, so code that only needs "refused" keeps
working. Routers translate them in one place
(`routers/ontology_admin/_errors.py`): the class decides the HTTP status and
the `reason` a client can branch on; the message is for people.
"""

from __future__ import annotations


class OntologyError(ValueError):
    code = "InvalidDefinition"
    status = 400


class InvalidDefinition(OntologyError):
    """The definition itself is malformed: a name, a shape, a value."""


class UnknownReference(OntologyError):
    """The definition names something that does not exist."""

    code = "UnknownReference"


class NotFound(OntologyError):
    """The definition the request addresses does not exist."""

    code = "NotFound"
    status = 404


class AlreadyExists(OntologyError):
    code = "AlreadyExists"
    status = 409


class StateConflict(OntologyError):
    """Valid on its own, but not against the current state: a stale draft, a
    branch that is not open, a definition still in use."""

    code = "StateConflict"
    status = 409


class RestoreBlocked(StateConflict):
    code = "RestoreBlocked"
