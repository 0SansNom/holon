"""Value Type constraint / value validation (create-time + read-time)."""
from __future__ import annotations

import json
import re
import uuid
from datetime import date, datetime, timezone
from typing import Any, Optional

import regex

from holon_common.urn import InvalidURNError, parse as parse_urn

from .errors import InvalidDefinition, UnknownReference
from .lifecycle import REGISTRY_LIFECYCLE_STATUSES


BASE_TYPES = {
    "string", "integer", "double", "boolean", "date", "timestamp",
    "short", "byte", "long", "decimal", "float", "geopoint", "geoshape", "vector",
}

LIFECYCLE_STATUSES = REGISTRY_LIFECYCLE_STATUSES
FORMAT_REGEX_MATCH_MODES = {"full", "substring"}

_INT_LIKE = {"integer", "short", "byte", "long"}
_FLOAT_LIKE = {"double", "decimal", "float"}
_NUMERIC = _INT_LIKE | _FLOAT_LIKE
# What `range` can meaningfully compare: numeric types directly, date/
# timestamp as parsed instants (naive timestamps read as UTC), string as
# a length constraint.
_RANGE_APPLICABLE = _NUMERIC | {"date", "timestamp", "string"}
_TEMPORAL = {"date", "timestamp"}
# `format_regex` is admin-supplied and runs on user values.
FORMAT_REGEX_TIMEOUT_SECONDS = 0.1

_ALLOWED_CONSTRAINT_KINDS = {"enum", "range", "rid", "uuid"}

_GEOPOINT_RE = re.compile(r"^-?\d+(\.\d+)?,-?\d+(\.\d+)?$")
_GEOJSON_TYPES = {"Point", "LineString", "Polygon", "MultiPoint", "MultiLineString", "MultiPolygon", "GeometryCollection"}

def _validate_constraints(base_type: str, constraints: list) -> None:
    """Structural check at creation time — same tier `format_regex`
    already gets (compiled once, up front) rather than only discovering a
    malformed or nonsensical constraint the first time `validate_value`
    happens to be called against real data.
    """
    for index, constraint in enumerate(constraints):
        if not isinstance(constraint, dict):
            raise InvalidDefinition(f"constraint #{index} must be an object")
        kind = constraint.get("kind")
        if kind not in _ALLOWED_CONSTRAINT_KINDS:
            raise UnknownReference(f"constraint #{index}: unknown kind {kind!r} (expected one of {sorted(_ALLOWED_CONSTRAINT_KINDS)})")
        if kind == "enum":
            values = constraint.get("values")
            if not isinstance(values, list) or not values:
                raise InvalidDefinition(f"constraint #{index}: 'enum' requires a non-empty 'values' list")
        elif kind == "range":
            if base_type not in _RANGE_APPLICABLE:
                raise InvalidDefinition(f"constraint #{index}: 'range' isn't meaningful for base_type {base_type!r}")
            if "min" not in constraint and "max" not in constraint:
                raise InvalidDefinition(f"constraint #{index}: 'range' requires 'min' and/or 'max'")
            bounds = {}
            for key in ("min", "max"):
                if constraint.get(key) is not None:
                    bounds[key] = _range_bound(base_type, constraint[key], f"constraint #{index}: '{key}'")
            if len(bounds) == 2 and bounds["min"] > bounds["max"]:
                raise InvalidDefinition(f"constraint #{index}: 'min' is greater than 'max'")
        elif kind in ("rid", "uuid"):
            if base_type != "string":
                raise InvalidDefinition(f"constraint #{index}: {kind!r} only applies to base_type='string'")

def _instant(raw: str, base_type: str):
    if base_type == "date":
        return date.fromisoformat(raw)
    parsed = datetime.fromisoformat(raw)
    return parsed if parsed.tzinfo is not None else parsed.replace(tzinfo=timezone.utc)


def _range_bound(base_type: str, raw: Any, label: str):
    """The comparable form of a `range` bound, refused when it can't be
    compared with the base type's values."""
    if base_type in _TEMPORAL:
        if not isinstance(raw, str):
            raise InvalidDefinition(f"{label} must be an ISO-8601 {base_type} string")
        try:
            return _instant(raw, base_type)
        except ValueError as exc:
            raise InvalidDefinition(f"{label} is not a valid ISO-8601 {base_type}") from exc
    if isinstance(raw, bool) or not isinstance(raw, (int, float)):
        raise InvalidDefinition(f"{label} must be a number")
    if base_type == "string" and (not isinstance(raw, int) or raw < 0):
        raise InvalidDefinition(f"{label} must be a non-negative integer length for base_type 'string'")
    return raw


def matches_format(format_regex: str, value: str, *, substring: bool) -> Optional[bool]:
    """None when the pattern takes too long on this value."""
    try:
        if substring:
            return regex.search(format_regex, value, timeout=FORMAT_REGEX_TIMEOUT_SECONDS) is not None
        return regex.fullmatch(format_regex, value, timeout=FORMAT_REGEX_TIMEOUT_SECONDS) is not None
    except TimeoutError:
        return None


def _check_base_type(value: Any, base_type: str, name: str) -> Optional[str]:
    if base_type == "string":
        if not isinstance(value, str):
            return f"{name!r} expects a string, got {type(value).__name__}"
        return None
    if base_type in _INT_LIKE:
        # bool is a subclass of int in Python — an actual boolean must
        # never silently pass an integer check.
        if isinstance(value, bool) or not isinstance(value, int):
            return f"{name!r} expects an integer, got {type(value).__name__}"
        return None
    if base_type in _FLOAT_LIKE:
        if isinstance(value, bool) or not isinstance(value, (int, float)):
            return f"{name!r} expects a number, got {type(value).__name__}"
        return None
    if base_type == "boolean":
        if not isinstance(value, bool):
            return f"{name!r} expects a boolean, got {type(value).__name__}"
        return None
    if base_type in ("date", "timestamp"):
        if not isinstance(value, str):
            return f"{name!r} expects an ISO-8601 {base_type} string, got {type(value).__name__}"
        try:
            (date if base_type == "date" else datetime).fromisoformat(value)
        except ValueError:
            return f"{value!r} is not a valid ISO-8601 {base_type} for {name!r}"
        return None
    if base_type == "geopoint":
        if not isinstance(value, str) or not _GEOPOINT_RE.match(value):
            return f"{name!r} expects a 'lat,lng' geopoint string, got {value!r}"
        return None
    if base_type == "geoshape":
        if not isinstance(value, str):
            return f"{name!r} expects a GeoJSON geometry string, got {type(value).__name__}"
        try:
            parsed = json.loads(value)
        except json.JSONDecodeError:
            return f"{name!r} expects a valid GeoJSON geometry, got invalid JSON"
        if not isinstance(parsed, dict) or parsed.get("type") not in _GEOJSON_TYPES:
            return f"{name!r} expects a GeoJSON geometry with a recognized 'type' (one of {sorted(_GEOJSON_TYPES)})"
        return None
    if base_type == "vector":
        if not isinstance(value, list) or not value or any(isinstance(v, bool) or not isinstance(v, (int, float)) for v in value):
            return f"{name!r} expects a non-empty array of numbers"
        return None
    return f"unknown base_type {base_type!r}"  # unreachable given create_value_type's own validation

def _check_constraint(value: Any, constraint: dict, base_type: str, name: str) -> Optional[str]:
    kind = constraint.get("kind")
    if kind == "enum":
        values = constraint.get("values", [])
        if constraint.get("caseSensitive", True):
            ok = value in values
        else:
            ok = isinstance(value, str) and value.lower() in {str(v).lower() for v in values}
        return None if ok else f"{value!r} is not one of {name!r}'s allowed values {values}"
    if kind == "range":
        minimum, maximum = constraint.get("min"), constraint.get("max")
        try:
            subject = len(value) if base_type == "string" else (
                _instant(value, base_type) if base_type in _TEMPORAL else value
            )
            low = _range_bound(base_type, minimum, "min") if minimum is not None else None
            high = _range_bound(base_type, maximum, "max") if maximum is not None else None
            if low is not None and subject < low:
                return f"{value!r} is below {name!r}'s minimum ({minimum})"
            if high is not None and subject > high:
                return f"{value!r} is above {name!r}'s maximum ({maximum})"
        except (InvalidDefinition, TypeError, ValueError):
            return f"{name!r} has a range constraint that cannot be compared with {value!r}"
        return None
    if kind == "rid":
        try:
            parse_urn(value)
        except InvalidURNError:
            return f"{value!r} is not a valid resource identifier for {name!r}"
        return None
    if kind == "uuid":
        try:
            uuid.UUID(str(value))
        except ValueError:
            return f"{value!r} is not a valid UUID for {name!r}"
        return None
    return None  # unreachable given create_value_type's own validation

def validate_value(value: Any, value_type_row: dict) -> Optional[str]:
    """Pure function: `None` means valid, otherwise a human-readable
    reason. Shared by `publishing.py` (structural-only, at publish time —
    it never has an actual data value to check, only the declaration
    itself) and `actions.py` (real values, at Action-invocation time —
    the point where a Value Type's constraints are actually enforced
    against real data, not just declared).
    """
    base_type = value_type_row["base_type"]
    name = value_type_row["name"]

    type_error = _check_base_type(value, base_type, name)
    if type_error:
        return type_error

    if base_type == "string":
        format_regex = value_type_row.get("format_regex")
        if format_regex:
            match_mode = value_type_row.get("format_regex_match") or "full"
            matched = matches_format(format_regex, value, substring=match_mode == "substring")
            if matched is None:
                return f"{name!r}'s required format took too long to check on this value"
            if not matched:
                mode_label = "substring" if match_mode == "substring" else "full"
                return (
                    f"{value!r} does not match {name!r}'s required format "
                    f"({format_regex!r}, {mode_label} match)"
                )

    for constraint in value_type_row.get("constraints") or []:
        error = _check_constraint(value, constraint, base_type, name)
        if error:
            return error
    return None

