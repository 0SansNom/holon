"""The shape of an Action's edits, checked when the Action is registered."""

from __future__ import annotations

from .errors import InvalidDefinition

_ALLOWED_EDIT_KINDS = frozenset({
    "modify_property",
    "create_link",
    "delete_link",
    "create_object",
    "delete_object",
})


def edit_kind(edit: dict) -> str:
    return edit.get("kind") or "modify_property"


def is_property_edit(edit: dict) -> bool:
    return edit_kind(edit) == "modify_property"


def validate_edit_declaration(edit: dict, *, parameter_names: set[str]) -> None:
    """Structural checks at Action Type registration time."""
    kind = edit_kind(edit)
    if kind not in _ALLOWED_EDIT_KINDS:
        raise InvalidDefinition(
            f"malformed edit: unknown kind {kind!r} (expected one of {sorted(_ALLOWED_EDIT_KINDS)})"
        )

    if kind == "modify_property":
        if "property" not in edit or "source" not in edit:
            raise InvalidDefinition(f"malformed edit: {edit!r} (expected 'property' and 'source')")
        if edit["source"] not in ("parameter", "literal"):
            raise InvalidDefinition(
                f"edit for {edit['property']!r} has unknown source {edit['source']!r} "
                f"(expected 'parameter' or 'literal')"
            )
        if edit["source"] == "parameter":
            if edit.get("parameter_name") not in parameter_names:
                raise InvalidDefinition(
                    f"edit for {edit['property']!r} references undeclared parameter "
                    f"{edit.get('parameter_name')!r}"
                )
        elif "value" not in edit:
            raise InvalidDefinition(f"edit for {edit['property']!r}: source='literal' requires a 'value'")
        return

    if kind in ("create_link", "delete_link"):
        if not edit.get("relation_type"):
            raise InvalidDefinition(f"malformed {kind} edit: expected non-empty 'relation_type'")
        # Ends: each is target_instance | parameter | literal
        for end in ("source", "target"):
            mode = edit.get(f"{end}_from") or ("target_instance" if end == "source" else "parameter")
            if mode not in ("target_instance", "parameter", "literal"):
                raise InvalidDefinition(f"malformed {kind} edit: {end}_from must be target_instance|parameter|literal")
            if mode == "parameter" and edit.get(f"{end}_parameter") not in parameter_names:
                raise InvalidDefinition(
                    f"malformed {kind} edit: {end}_parameter {edit.get(f'{end}_parameter')!r} undeclared"
                )
            if mode == "literal" and f"{end}_value" not in edit:
                raise InvalidDefinition(f"malformed {kind} edit: {end}_from=literal requires '{end}_value'")
        return

    if kind == "create_object":
        if not edit.get("object_type"):
            raise InvalidDefinition("malformed create_object edit: expected non-empty 'object_type'")
        pk = edit.get("primary_key") or {}
        pk_source = pk.get("source", "parameter")
        if pk_source not in ("parameter", "generate_uuid", "literal"):
            raise InvalidDefinition("create_object primary_key.source must be parameter|generate_uuid|literal")
        if pk_source == "parameter" and pk.get("parameter_name") not in parameter_names:
            raise InvalidDefinition(
                f"create_object primary_key references undeclared parameter {pk.get('parameter_name')!r}"
            )
        if pk_source == "literal" and "value" not in pk:
            raise InvalidDefinition("create_object primary_key.source=literal requires 'value'")
        for prop in edit.get("properties") or []:
            if "property" not in prop or "source" not in prop:
                raise InvalidDefinition(f"malformed create_object property mapping: {prop!r}")
            if prop["source"] == "parameter" and prop.get("parameter_name") not in parameter_names:
                raise InvalidDefinition(
                    f"create_object property {prop['property']!r} references undeclared parameter "
                    f"{prop.get('parameter_name')!r}"
                )
            if prop["source"] == "literal" and "value" not in prop:
                raise InvalidDefinition(f"create_object property {prop['property']!r}: literal requires 'value'")
        return

    if kind == "delete_object":
        mode = edit.get("target_from") or "target_instance"
        if mode not in ("target_instance", "parameter"):
            raise InvalidDefinition("delete_object target_from must be target_instance|parameter")
        if mode == "parameter" and edit.get("parameter_name") not in parameter_names:
            raise InvalidDefinition(
                f"delete_object references undeclared parameter {edit.get('parameter_name')!r}"
            )
        return
