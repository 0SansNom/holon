"""Action Type registry — declarative action rules, parameter validation, and submission criteria."""

from __future__ import annotations

import json
from typing import Optional

import asyncpg

from .errors import InvalidDefinition, UnknownReference
from .urns import validate_definition_name
from .governance import governed
from .type_classes import normalize_type_classes
from .lifecycle import normalize_deprecation_metadata
from .action_edits import is_property_edit, validate_edit_declaration

_ALLOWED_OPERATORS = {"eq", "neq", "gt", "gte", "lt", "lte"}
_ALLOWED_RISK_LEVELS = {"low", "high"}
_ALLOWED_EDIT_SOURCES = {"parameter", "literal"}
# "value_type" (default, omittable): a scalar validated against a named
# Value Type. "object_reference": the submitted value must be a real
# instance id of the declared `object_type` — checked at invocation time
# (`declarative.request_generic_action`), not here, same "structural now,
# real references at invocation" split every other cross-reference in
# this module already follows.
_ALLOWED_PARAMETER_KINDS = {"value_type", "object_reference"}
_ALLOWED_PARAMETER_DEFAULT_KINDS = {"static", "current_object", "object_property"}
_ALLOWED_PRINCIPAL_FIELDS = {"urn", "type"}

# `actions.py`'s `_apply_now`/`approve_action` splat a declarative
# Action's edit results (`{property: newValue}`) straight into their own
# top-level response dict — an edit named e.g. "status" would silently
# overwrite the response's own "status" control field. Rejected at
# registration (top-level key only; nested paths use the first segment).
_RESERVED_RESPONSE_KEYS = {"status", "action", "riskLevel", "approvalId", "sagaStatus", "invocationId"}


def validate_submission_criterion(criterion: dict) -> None:
    """Structural check for submission criteria (P2b).

    Supported shapes (recursive):
    - leaf property: ``{property, operator, value, message?}``
    - leaf principal: ``{principal: urn|type, operator, value, message?}``
    - group: ``{all|any: [criterion, ...], message?}``
    """
    if not isinstance(criterion, dict):
        raise InvalidDefinition(f"malformed submission criterion: {criterion!r}")
    if "message" in criterion and criterion["message"] is not None and not isinstance(criterion["message"], str):
        raise InvalidDefinition("submission criterion message must be a string")

    if "all" in criterion or "any" in criterion:
        if ("all" in criterion) == ("any" in criterion):
            raise InvalidDefinition("submission criterion group must have exactly one of 'all' or 'any'")
        key = "all" if "all" in criterion else "any"
        children = criterion[key]
        if not isinstance(children, list) or not children:
            raise InvalidDefinition(f"submission criterion '{key}' must be a non-empty list")
        for child in children:
            validate_submission_criterion(child)
        return

    if "principal" in criterion:
        if criterion["principal"] not in _ALLOWED_PRINCIPAL_FIELDS:
            raise InvalidDefinition(
                f"submission criterion principal must be one of {sorted(_ALLOWED_PRINCIPAL_FIELDS)}, "
                f"got {criterion.get('principal')!r}"
            )
        op = criterion.get("operator")
        if op not in _ALLOWED_OPERATORS and op != "in":
            raise UnknownReference(
                f"submission criterion for principal has unknown operator {op!r}"
            )
        if "value" not in criterion:
            raise InvalidDefinition(f"malformed principal criterion: {criterion!r} (expected 'value')")
        if op == "in" and not isinstance(criterion["value"], list):
            raise InvalidDefinition("principal operator 'in' requires value to be a list")
        return

    op = criterion.get("operator")
    if op not in _ALLOWED_OPERATORS and op != "in":
        raise UnknownReference(
            f"submission criterion for {criterion.get('property')!r} has unknown operator "
            f"{op!r} (expected one of {sorted(_ALLOWED_OPERATORS | {'in'})})"
        )
    if "property" not in criterion or "value" not in criterion:
        raise InvalidDefinition(f"malformed submission criterion: {criterion!r} (expected 'property', 'operator', 'value')")
    if op == "in" and not isinstance(criterion["value"], list):
        raise InvalidDefinition("property operator 'in' requires value to be a list")


def validate_parameter_default(
    parameter: dict,
    *,
    earlier_object_reference_names: set[str],
) -> None:
    """Form defaults — structural check at Action Type registration.

    Kinds:
    - ``static``: fixed ``value``
    - ``current_object``: the Action's target instance id
    - ``object_property``: a property of ``object`` (``"current"`` or an
      earlier ``object_reference`` parameter name)
    """
    default = parameter.get("default")
    if default is None:
        return
    if not isinstance(default, dict):
        raise InvalidDefinition(
            f"parameter {parameter.get('name')!r}: default must be an object, got {default!r}"
        )
    kind = default.get("kind")
    if kind not in _ALLOWED_PARAMETER_DEFAULT_KINDS:
        raise UnknownReference(
            f"parameter {parameter.get('name')!r}: unknown default.kind {kind!r} "
            f"(expected one of {sorted(_ALLOWED_PARAMETER_DEFAULT_KINDS)})"
        )
    if kind == "static":
        if "value" not in default:
            raise InvalidDefinition(
                f"parameter {parameter.get('name')!r}: default.kind='static' requires 'value'"
            )
        return
    if kind == "current_object":
        return
    # object_property
    prop = default.get("property")
    if not prop or not isinstance(prop, str):
        raise InvalidDefinition(
            f"parameter {parameter.get('name')!r}: default.kind='object_property' requires non-empty 'property'"
        )
    source = default.get("object", "current")
    if not isinstance(source, str) or not source:
        raise InvalidDefinition(
            f"parameter {parameter.get('name')!r}: default.object must be 'current' or an object_reference parameter name"
        )
    if source != "current" and source not in earlier_object_reference_names:
        raise InvalidDefinition(
            f"parameter {parameter.get('name')!r}: default.object {source!r} must be 'current' or an "
            f"object_reference parameter declared earlier (order rule)"
        )


@governed
async def create_action_type(
    pool: asyncpg.Pool,
    *,
    tenant_id: str,
    name: str,
    target_object_type: Optional[str] = None,
    target_interface: Optional[str] = None,
    required_permission: str,
    risk_level: str,
    description: str,
    parameters: list[dict],
    edits: list[dict],
    submission_criteria: Optional[list[dict]] = None,
    function_side_effect: Optional[str] = None,
    writeback_dataset: Optional[str] = None,
    edit_function: Optional[str] = None,
    sections: Optional[list[dict]] = None,
    type_classes: Optional[list[str]] = None,
    lifecycle_status: str = "experimental",
    deprecation_reason: Optional[str] = None,
    deprecation_deadline=None,
    replacement_urn: Optional[str] = None,
    notify_webhook: Optional[str] = None,
) -> dict:
    """Ontology references are checked here, under the ontology lock: the
    target, a parameter's Value Type, ObjectType and object set, and an
    edit of a property declared non-editable. An edit may write a property
    the source does not have. Functions (`edit_function`,
    `function_side_effect`) may be registered after the Action: they are
    resolved at invocation and reported by the ontology health check. `writeback_dataset` names
    a Connectivity `write_target` and is resolved when the saga runs.

    `writeback_dataset` requires `risk_level == "high"` — the saga that
    actually performs a writeback (Automation's `consume_events`) only
    ever triggers for an *approved* invocation (`approval_id is not
    None`); a low-risk Action never creates one, so declaring a
    writeback target on one would silently never fire. Rejected here
    rather than accepted and quietly ignored.
    """
    validate_definition_name(name, kind="ActionType")
    if (target_object_type is None) == (target_interface is None):
        raise InvalidDefinition("exactly one of target_object_type or target_interface is required")
    if target_object_type is not None and not await pool.fetchval(
        "SELECT EXISTS (SELECT 1 FROM object_type WHERE tenant_id = $1 AND name = $2)", tenant_id, target_object_type
    ):
        raise UnknownReference(f"target_object_type does not exist: {target_object_type}")
    if target_interface is not None and not await pool.fetchval(
        "SELECT EXISTS (SELECT 1 FROM interface_type WHERE tenant_id = $1 AND name = $2)", tenant_id, target_interface
    ):
        raise UnknownReference(f"target_interface does not exist: {target_interface}")
    if risk_level not in _ALLOWED_RISK_LEVELS:
        raise UnknownReference(f"unknown risk_level: {risk_level!r} (expected one of {sorted(_ALLOWED_RISK_LEVELS)})")
    if not description:
        raise InvalidDefinition("description is required")
    # Function-backed Actions (Object App inline logic that must compute
    # its own edits — see `edit_function`'s docstring at the DDL) declare
    # no static `edits` at all; a purely declarative Action Type still
    # needs at least one. Never both — a function's output would have no
    # defined precedence against a static list.
    if bool(edits) == bool(edit_function):
        raise InvalidDefinition("exactly one of edits or edit_function is required")
    if writeback_dataset is not None and risk_level != "high":
        raise InvalidDefinition("writeback_dataset requires risk_level='high' — a low-risk Action's saga never triggers")
    if notify_webhook is not None:
        if not isinstance(notify_webhook, str) or not notify_webhook.strip():
            raise InvalidDefinition("notify_webhook must be a non-empty URL when set")
        if not notify_webhook.strip().startswith(("http://", "https://")):
            raise InvalidDefinition("notify_webhook must be an http(s) URL")
        notify_webhook = notify_webhook.strip()
        from holon_common.connector_safety import ConnectorSafetyError

        from ..webhook_guard import assert_webhook_allowed

        try:
            assert_webhook_allowed(notify_webhook, resolve=False)
        except ConnectorSafetyError as exc:
            raise InvalidDefinition(f"notify_webhook: {exc}") from exc

    classes = normalize_type_classes(type_classes)
    dep = normalize_deprecation_metadata(
        lifecycle_status,
        deprecation_reason=deprecation_reason,
        deprecation_deadline=deprecation_deadline,
        replacement_urn=replacement_urn,
    )

    parameter_names = set()
    earlier_object_refs: set[str] = set()
    for parameter in parameters:
        if "name" not in parameter:
            raise InvalidDefinition(f"malformed parameter declaration: {parameter!r} (expected 'name')")
        kind = parameter.get("kind", "value_type")
        if kind not in _ALLOWED_PARAMETER_KINDS:
            raise UnknownReference(f"parameter {parameter['name']!r}: unknown kind {kind!r} (expected one of {sorted(_ALLOWED_PARAMETER_KINDS)})")
        if kind == "value_type" and "value_type" not in parameter:
            raise InvalidDefinition(f"malformed parameter declaration: {parameter!r} (expected 'value_type')")
        if kind == "object_reference" and "object_type" not in parameter:
            raise InvalidDefinition(f"malformed parameter declaration: {parameter!r} (expected 'object_type' for kind='object_reference')")
        if kind == "object_reference" and parameter.get("object_set") is not None:
            if not isinstance(parameter["object_set"], str) or not parameter["object_set"].strip():
                raise InvalidDefinition(
                    f"parameter {parameter['name']!r}: object_set must be a non-empty Object Set name"
                )
            parameter["object_set"] = parameter["object_set"].strip()
        if kind != "object_reference" and parameter.get("object_set") is not None:
            raise InvalidDefinition(
                f"parameter {parameter['name']!r}: object_set is only valid on kind='object_reference'"
            )
        if "type_classes" in parameter:
            parameter["type_classes"] = normalize_type_classes(parameter.get("type_classes"))
        validate_parameter_default(parameter, earlier_object_reference_names=earlier_object_refs)
        parameter_names.add(parameter["name"])
        if kind == "object_reference":
            earlier_object_refs.add(parameter["name"])

    # A top-level property must be either fully replaced (plain edit) or
    # merged into (one or more dotted-path edits), never both — declarative.py's
    # _write_instance_edits collapses dotted paths onto a plain edit for the
    # same top-level key by insertion order, so whichever kind appears last
    # in `edits` silently wins and the other is discarded at apply time.
    # Caught here instead, at registration, before that ambiguity can ever
    # be applied against real data.
    top_property_kinds: dict[str, set[str]] = {}
    for edit in edits:
        # "reason" is always available as an implicit edit source (the
        # invocation's own top-level reason, see declarative.py's
        # _apply_declarative_edits) — never a declared parameter.
        validate_edit_declaration(edit, parameter_names=parameter_names | {"reason"})
        if is_property_edit(edit):
            top_property = edit["property"].split(".", 1)[0]
            kind = "dotted" if "." in edit["property"] else "plain"
            top_property_kinds.setdefault(top_property, set()).add(kind)
            if top_property in _RESERVED_RESPONSE_KEYS:
                raise InvalidDefinition(
                    f"edit property {edit['property']!r} collides with a reserved response field "
                    f"(one of {sorted(_RESERVED_RESPONSE_KEYS)}) — rename the property"
                )
            if edit["source"] not in _ALLOWED_EDIT_SOURCES:
                raise UnknownReference(
                    f"edit for {edit['property']!r} has unknown source {edit['source']!r} "
                    f"(expected one of {sorted(_ALLOWED_EDIT_SOURCES)})"
                )
    for top_property, kinds in top_property_kinds.items():
        if len(kinds) > 1:
            raise InvalidDefinition(
                f"edits mix a plain edit for {top_property!r} with a dotted-path edit into one of its "
                f"fields — pick one: either replace {top_property!r} wholesale, or only merge into its fields"
            )

    for criterion in submission_criteria or []:
        validate_submission_criterion(criterion)

    # form ("Sections") — structurally checked against the same
    # `parameter_names` set built above, never against live state, since
    # it never affects what gets submitted/applied.
    seen_in_section: set = set()
    for section in sections or []:
        if not section.get("name"):
            raise InvalidDefinition(f"malformed section: {section!r} (expected non-empty 'name')")
        for parameter_name in section.get("parameter_names", []):
            if parameter_name not in parameter_names:
                raise InvalidDefinition(f"section {section['name']!r} references undeclared parameter {parameter_name!r}")
            if parameter_name in seen_in_section:
                raise InvalidDefinition(f"parameter {parameter_name!r} appears in more than one section")
            seen_in_section.add(parameter_name)

    new_action = {
        "name": name, "target_object_type": target_object_type, "target_interface": target_interface,
    }
    await _assert_parameter_references(pool, tenant_id, parameters)
    await _assert_edit_references(pool, tenant_id, target_object_type, edits)
    if await get_action_type(pool, tenant_id, name) is not None:
        from .publishing_validate_implements import assert_action_change_compatible

        await assert_action_change_compatible(
            pool, tenant_id=tenant_id, action_name=name, new_action=new_action,
        )
    if writeback_dataset:
        from ..writeback_targets import validate_writeback_dataset

        try:
            validate_writeback_dataset(writeback_dataset)
        except ValueError as exc:
            raise InvalidDefinition(str(exc)) from exc
    await _write_action_type(
        pool, tenant_id, name, target_object_type, target_interface, required_permission, risk_level,
        description, parameters, edits, submission_criteria, function_side_effect, writeback_dataset,
        edit_function, sections, classes, dep, notify_webhook,
    )
    return await get_action_type(pool, tenant_id, name)


async def _assert_parameter_references(pool: asyncpg.Pool, tenant_id: str, parameters: list[dict]) -> None:
    """Ontology names a parameter points at have to exist when the Action
    is registered. Invocation still checks them, because a later delete
    can remove the target."""
    for parameter in parameters:
        name = parameter["name"]
        kind = parameter.get("kind", "value_type")
        if kind == "value_type":
            exists = await pool.fetchval(
                "SELECT EXISTS (SELECT 1 FROM value_type WHERE tenant_id = $1 AND name = $2)",
                tenant_id, parameter["value_type"],
            )
            if not exists:
                raise UnknownReference(
                    f"parameter {name!r} references unknown value_type {parameter['value_type']!r}"
                )
        if kind != "object_reference":
            continue
        object_type = parameter["object_type"]
        exists = await pool.fetchval(
            "SELECT EXISTS (SELECT 1 FROM object_type WHERE tenant_id = $1 AND name = $2)",
            tenant_id, object_type,
        )
        if not exists:
            raise UnknownReference(f"parameter {name!r} references unknown object_type {object_type!r}")
        object_set = parameter.get("object_set")
        if not object_set:
            continue
        urn = await pool.fetchval(
            "SELECT object_type_urn FROM object_set WHERE tenant_id = $1 AND name = $2",
            tenant_id, object_set,
        )
        if urn is None:
            raise UnknownReference(f"parameter {name!r} references unknown object_set {object_set!r}")
        if str(urn).rsplit(":", 1)[-1] != object_type:
            raise InvalidDefinition(
                f"parameter {name!r}: object_set {object_set!r} is not a set of {object_type!r}"
            )


async def _assert_edit_references(
    pool: asyncpg.Pool, tenant_id: str, target_object_type: Optional[str], edits: list[dict]
) -> None:
    if target_object_type is None:
        return
    from .object_types import get_object_type_by_name

    definition = await get_object_type_by_name(pool, tenant_id, target_object_type) or {}
    property_types = definition.get("property_types") or {}
    for edit in edits:
        if not is_property_edit(edit):
            continue
        top_property = edit["property"].split(".", 1)[0]
        if (property_types.get(top_property) or {}).get("editable") is False:
            raise InvalidDefinition(f"edit targets {top_property!r}, which is not editable on {target_object_type!r}")


async def _write_action_type(
    pool, tenant_id, name, target_object_type, target_interface, required_permission, risk_level,
    description, parameters, edits, submission_criteria, function_side_effect, writeback_dataset,
    edit_function, sections, classes, dep, notify_webhook,
) -> None:
    await pool.execute(
        """
        INSERT INTO action_type
            (tenant_id, name, target_object_type, target_interface, required_permission, risk_level, description,
             parameters, edits, submission_criteria, function_side_effect, writeback_dataset, edit_function, sections,
             type_classes, lifecycle_status, deprecation_reason, deprecation_deadline, replacement_urn, notify_webhook)
        VALUES ($1, $2, $3, $4, $5, $6, $7, $8::jsonb, $9::jsonb, $10::jsonb, $11, $12, $13, $14::jsonb, $15::jsonb,
                $16, $17, $18, $19, $20)
        ON CONFLICT (tenant_id, name) DO UPDATE SET
            target_object_type = EXCLUDED.target_object_type,
            target_interface = EXCLUDED.target_interface,
            required_permission = EXCLUDED.required_permission,
            risk_level = EXCLUDED.risk_level,
            description = EXCLUDED.description,
            parameters = EXCLUDED.parameters,
            edits = EXCLUDED.edits,
            submission_criteria = EXCLUDED.submission_criteria,
            function_side_effect = EXCLUDED.function_side_effect,
            writeback_dataset = EXCLUDED.writeback_dataset,
            edit_function = EXCLUDED.edit_function,
            sections = EXCLUDED.sections,
            type_classes = EXCLUDED.type_classes,
            lifecycle_status = EXCLUDED.lifecycle_status,
            deprecation_reason = EXCLUDED.deprecation_reason,
            deprecation_deadline = EXCLUDED.deprecation_deadline,
            replacement_urn = EXCLUDED.replacement_urn,
            notify_webhook = EXCLUDED.notify_webhook
        """,
        tenant_id, name, target_object_type, target_interface, required_permission, risk_level, description,
        json.dumps(parameters), json.dumps(edits), json.dumps(submission_criteria or []), function_side_effect,
        writeback_dataset, edit_function, json.dumps(sections or []), json.dumps(classes),
        dep["lifecycle_status"], dep["deprecation_reason"], dep["deprecation_deadline"], dep["replacement_urn"],
        notify_webhook,
    )


def _parse_action_type_row(row: asyncpg.Record) -> dict:
    result = dict(row)
    for key in ("parameters", "edits", "submission_criteria", "sections", "type_classes"):
        if key in result and isinstance(result[key], str):
            result[key] = json.loads(result[key])
    if result.get("type_classes") is None:
        result["type_classes"] = []
    return result


async def get_action_type(pool: asyncpg.Pool, tenant_id: str, name: str) -> Optional[dict]:
    row = await pool.fetchrow("SELECT * FROM action_type WHERE tenant_id = $1 AND name = $2", tenant_id, name)
    return _parse_action_type_row(row) if row else None


async def list_action_types(pool: asyncpg.Pool, tenant_id: str) -> list[dict]:
    rows = await pool.fetch("SELECT * FROM action_type WHERE tenant_id = $1 ORDER BY name", tenant_id)
    return [_parse_action_type_row(row) for row in rows]


