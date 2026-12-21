"""Renders an `OntologySchema` (see `schema.py`) into typed TypeScript —
one `interface` per ObjectType (nested one-level `interface` for a
`struct` property, `Array<...>` for `array`), plus one typed function
per Action Type. Plain f-strings, no templating dependency, matching
`emit_python.py`'s own approach and this build's general
"stdlib/dependency-light where it's genuinely enough" convention.

Field names stay in the wire format's own snake_case rather than being
converted to camelCase — the same convention `services/experience/web/
src/api/knowledge.ts`'s hand-written interfaces already use, so this
generator's output looks like more of the same, not a second style.
"""

from __future__ import annotations

from .schema import (
    ActionTypeSchema,
    InterfaceTypeSchema,
    ObjectTypeSchema,
    OntologySchema,
    PropertyType,
    RelationTypeSchema,
    SharedPropertyType,
    ValueType,
)

_BASE_TYPE_TO_TS = {
    "string": "string",
    "integer": "number",
    "double": "number",
    "boolean": "boolean",
    # ISO-8601 strings — same "never silently parsed into a different
    # runtime shape than the wire format" reasoning as `emit_python.py`.
    "date": "string",
    "timestamp": "string",
}

# ObjectType names are user-chosen ontology strings, not reserved for this
# generator's benefit — an `interface {ObjectTypeName} {...}` that happens
# to share a name with one of TS's own global generic utility types
# shadows it for the rest of the *whole generated file*, breaking every
# other, unrelated `Record<...>`/`Array<...>` usage with a confusing
# "Type 'Record' is not generic" error far from the actual cause. Struct
# interface names (`_struct_interface_name`) are always namespaced with
# the property name and never hit this.
_RESERVED_TS_GLOBALS = {
    "Array", "Record", "Map", "Set", "Promise", "Date", "Object", "String",
    "Number", "Boolean", "Function", "Symbol", "RegExp", "Error", "JSON",
    "Math", "WeakMap", "WeakSet",
}


def _safe_interface_name(name: str) -> str:
    return f"{name}_" if name in _RESERVED_TS_GLOBALS else name


def _struct_interface_name(object_type_name: str, property_name: str) -> str:
    return f"{object_type_name}_{property_name[0].upper()}{property_name[1:]}"


def _ts_type_for(
    prop: PropertyType,
    value_types: dict[str, ValueType],
    shared_property_types: dict[str, SharedPropertyType],
    *,
    struct_interface_name: str = "",
) -> str:
    if prop.kind == "value_type":
        return _BASE_TYPE_TO_TS[value_types[prop.value_type].base_type]
    if prop.kind == "shared_property_type":
        # Resolves through to the wrapped Value Type's base type, same
        # as `emit_python.py`'s `_python_type_for`. Struct-typed SPTs
        # surface as a Record of field leaves (codegen keeps them flat).
        spt = shared_property_types[prop.shared_property_type]
        if spt.struct_properties:
            field_types = []
            for field_name, leaf in spt.struct_properties.items():
                leaf_prop = PropertyType(
                    kind=leaf["kind"],
                    value_type=leaf.get("value_type"),
                    shared_property_type=leaf.get("shared_property_type"),
                )
                field_types.append(f"{field_name}: {_ts_type_for(leaf_prop, value_types, shared_property_types)}")
            return "{ " + "; ".join(field_types) + " }"
        if not spt.value_type:
            raise ValueError(f"shared property type {spt.api_name!r} has neither value_type nor struct_properties")
        return _BASE_TYPE_TO_TS[value_types[spt.value_type].base_type]
    if prop.kind == "struct":
        return struct_interface_name
    if prop.kind == "array":
        # `_emit_object_type` special-cases array-of-struct before ever
        # reaching here (it needs to emit a *named* nested interface, not
        # just a type string) — this branch only ever sees a
        # value_type/shared_property_type element in practice.
        return f"Array<{_ts_type_for(prop.element, value_types, shared_property_types)}>"
    raise ValueError(f"unknown property_types kind: {prop.kind!r}")


def _escape_jsdoc(text: str) -> str:
    return (
        text.replace("\r\n", " ")
        .replace("\r", " ")
        .replace("\n", " ")
        .replace("*/", "*\\/")
    )


def _field_doc(prop: PropertyType, shared_property_types: dict[str, SharedPropertyType]) -> str:
    """Same reasoning as `emit_python.py`'s `_field_comment`: a Shared
    Property Type's `display_name`/`description` has to surface
    somewhere in the generated field, or it's lost.
    """
    if prop.kind != "shared_property_type":
        return ""
    spt = shared_property_types[prop.shared_property_type]
    text = spt.display_name + (f" — {spt.description}" if spt.description else "")
    return f"  /** {_escape_jsdoc(text)} */\n"


def _emit_object_type(
    object_type: ObjectTypeSchema, value_types: dict[str, ValueType], shared_property_types: dict[str, SharedPropertyType]
) -> str:
    struct_interfaces: list[str] = []
    field_lines: list[str] = []

    for property_name in object_type.property_mapping:
        prop = object_type.property_types.get(property_name)
        if prop is None:
            field_lines.append(f"  {property_name}?: unknown;")
            continue
        # A struct can appear as a top-level property or as an array's
        # element (a struct reducer's source column, e.g.
        # `TestPriorityTarget.segment`) — both need the same named nested
        # interface, since `_ts_type_for`'s `struct` case has no name of
        # its own to fall back on.
        struct_element = prop if prop.kind == "struct" else (prop.element if prop.kind == "array" and prop.element.kind == "struct" else None)
        if struct_element is not None:
            interface_name = _struct_interface_name(object_type.name, property_name)
            nested_fields = "\n".join(
                f"{_field_doc(leaf, shared_property_types)}  {name}: {_ts_type_for(leaf, value_types, shared_property_types)};"
                for name, leaf in struct_element.properties.items()
            )
            struct_interfaces.append(f"export interface {interface_name} {{\n{nested_fields}\n}}\n")
            ts_type = interface_name if prop.kind == "struct" else f"Array<{interface_name}>"
            field_lines.append(f"  {property_name}?: {ts_type};")
        else:
            field_lines.append(
                f"{_field_doc(prop, shared_property_types)}  {property_name}?: {_ts_type_for(prop, value_types, shared_property_types)};"
            )

    body = "\n".join(field_lines)
    doc = f"/** {_escape_jsdoc(object_type.description)} */\n" if object_type.description else ""
    interface_def = f"{doc}export interface {_safe_interface_name(object_type.name)} {{\n{body}\n}}\n"
    return "\n".join(struct_interfaces) + interface_def


def _emit_action_function(action: ActionTypeSchema) -> str:
    # Every Action Type is declarative — the generic
    # `/api/ontologies/{ontology}/objects/{object_type}/{id}/actions/{full_name}`
    # route is the only shape.
    url_action_name = action.name
    # Two different ObjectTypes can both declare an action with the same
    # `local_name` (e.g. "archive") — a bare function name would be a
    # TypeScript compile error (`Cannot redeclare exported variable`),
    # confirmed by actually running `tsc --noEmit` against generated
    # output. Namespacing by `target_object_type` keeps every emitted
    # function name unique.
    function_name = f"{action.target_object_type}_{action.local_name}"
    typed_params = ", ".join(f"{p.name}: unknown" for p in action.parameters)
    params_object = ", ".join(f"{p.name}" for p in action.parameters)
    signature_tail = f", {typed_params}" if typed_params else ""
    body_params = f"{{ {params_object} }}" if params_object else "{}"
    body_literal = f"{{ reason, parameters: {body_params} }}"
    return (
        f"/** {_escape_jsdoc(action.description)} */\n"
        f"export async function {function_name}(\n"
        f"  knowledgeUrl: string, token: string, instanceId: string, reason: string{signature_tail}\n"
        f"): Promise<Record<string, unknown>> {{\n"
        # Uses `_response` instead of `response` to avoid variable shadowing
        # if an Action parameter is named "response".
        f"  const _response = await fetch(\n"
        f'    `${{knowledgeUrl}}/api/ontologies/main/objects/{action.target_object_type}/${{instanceId}}/actions/{url_action_name}`,\n'
        f"    {{\n"
        f'      method: "POST",\n'
        f"      headers: {{ \"Content-Type\": \"application/json\", Authorization: `Bearer ${{token}}` }},\n"
        f"      body: JSON.stringify({body_literal}),\n"
        f"    }},\n"
        f"  );\n"
        f"  if (!_response.ok) {{\n"
        f'    throw new Error(`{action.name} failed (${{_response.status}}): ${{await _response.text()}}`);\n'
        f"  }}\n"
        f"  return _response.json();\n"
        f"}}\n"
    )


def _safe_fn_token(name: str) -> str:
    return "".join(ch if ch.isalnum() or ch == "_" else "_" for ch in name)


def _emit_link_accessors(relation: RelationTypeSchema, emitted: set[str]) -> str:
    blocks: list[str] = []
    fwd = _safe_fn_token(f"{relation.source_object_type}_{relation.source_api_name}")
    if fwd not in emitted:
        emitted.add(fwd)
        blocks.append(
            f"/** Traverse `{relation.name}` forward ({relation.source_api_name}). */\n"
            f"export async function get_{fwd}(\n"
            f"  knowledgeUrl: string, token: string, instanceId: string\n"
            f"): Promise<Record<string, unknown>> {{\n"
            f"  const _response = await fetch(\n"
            f'    `${{knowledgeUrl}}/api/ontologies/main/objects/{relation.source_object_type}/${{instanceId}}/links/{relation.source_api_name}`,\n'
            f"    {{ headers: {{ Authorization: `Bearer ${{token}}` }} }},\n"
            f"  );\n"
            f"  if (!_response.ok) {{\n"
            f'    throw new Error(`get_{fwd} failed (${{_response.status}}): ${{await _response.text()}}`);\n'
            f"  }}\n"
            f"  return _response.json();\n"
            f"}}\n"
        )
    rev = _safe_fn_token(f"{relation.target_object_type}_{relation.target_api_name}")
    if rev not in emitted:
        emitted.add(rev)
        blocks.append(
            f"/** Traverse `{relation.name}` reverse ({relation.target_api_name}). */\n"
            f"export async function get_{rev}(\n"
            f"  knowledgeUrl: string, token: string, instanceId: string\n"
            f"): Promise<Record<string, unknown>> {{\n"
            f"  const _response = await fetch(\n"
            f'    `${{knowledgeUrl}}/api/ontologies/main/objects/{relation.target_object_type}/${{instanceId}}/links/{relation.target_api_name}`,\n'
            f"    {{ headers: {{ Authorization: `Bearer ${{token}}` }} }},\n"
            f"  );\n"
            f"  if (!_response.ok) {{\n"
            f'    throw new Error(`get_{rev} failed (${{_response.status}}): ${{await _response.text()}}`);\n'
            f"  }}\n"
            f"  return _response.json();\n"
            f"}}\n"
        )
    if relation.storage_kind == "foreign_key":
        link_name = f"link_{fwd}"
        unlink_name = f"unlink_{fwd}"
        if link_name not in emitted:
            emitted.add(link_name)
            blocks.append(
                f"/** Link write for `{relation.name}` (sets FK `{relation.source_property}`). */\n"
                f"export async function {link_name}(\n"
                f"  knowledgeUrl: string, token: string, instanceId: string, targetId: unknown\n"
                f"): Promise<Record<string, unknown>> {{\n"
                f"  const _response = await fetch(\n"
                f'    `${{knowledgeUrl}}/api/ontologies/main/objects/{relation.source_object_type}/${{instanceId}}/links/{relation.source_api_name}`,\n'
                f"    {{\n"
                f'      method: "PUT",\n'
                f"      headers: {{ \"Content-Type\": \"application/json\", Authorization: `Bearer ${{token}}` }},\n"
                f"      body: JSON.stringify({{ target_id: targetId }}),\n"
                f"    }},\n"
                f"  );\n"
                f"  if (!_response.ok) {{\n"
                f'    throw new Error(`{link_name} failed (${{_response.status}}): ${{await _response.text()}}`);\n'
                f"  }}\n"
                f"  return _response.json();\n"
                f"}}\n"
            )
        if unlink_name not in emitted:
            emitted.add(unlink_name)
            blocks.append(
                f"/** Unlink for `{relation.name}` (clears FK `{relation.source_property}`). */\n"
                f"export async function {unlink_name}(\n"
                f"  knowledgeUrl: string, token: string, instanceId: string\n"
                f"): Promise<Record<string, unknown>> {{\n"
                f"  const _response = await fetch(\n"
                f'    `${{knowledgeUrl}}/api/ontologies/main/objects/{relation.source_object_type}/${{instanceId}}/links/{relation.source_api_name}`,\n'
                f"    {{\n"
                f'      method: "DELETE",\n'
                f"      headers: {{ Authorization: `Bearer ${{token}}` }},\n"
                f"    }},\n"
                f"  );\n"
                f"  if (!_response.ok) {{\n"
                f'    throw new Error(`{unlink_name} failed (${{_response.status}}): ${{await _response.text()}}`);\n'
                f"  }}\n"
                f"  return _response.json();\n"
                f"}}\n"
            )
    return "\n".join(blocks)


def _ontology_interface_type_name(name: str, object_type_names: set[str]) -> str:
    safe = _safe_interface_name(name)
    if safe in object_type_names or safe in _RESERVED_TS_GLOBALS:
        return f"{safe}_Interface"
    return safe


def _emit_ontology_interface(
    iface: InterfaceTypeSchema,
    value_types: dict[str, ValueType],
    shared_property_types: dict[str, SharedPropertyType],
    object_type_names: set[str],
) -> str:
    """Typed shape + polymorphic list helper for an Ontology Interface."""
    type_name = _ontology_interface_type_name(iface.name, object_type_names)
    field_lines: list[str] = ["  _objectType?: string;"]
    for prop_name in iface.required_properties:
        prop = iface.property_types.get(prop_name)
        if prop is None:
            field_lines.append(f"  {prop_name}?: unknown;")
            continue
        field_lines.append(
            f"{_field_doc(prop, shared_property_types)}  {prop_name}?: {_ts_type_for(prop, value_types, shared_property_types)};"
        )
    body = "\n".join(field_lines)
    doc_bits = [_escape_jsdoc(iface.description)] if iface.description else []
    if iface.parent_interfaces:
        doc_bits.append(f"extends {', '.join(_escape_jsdoc(p) for p in iface.parent_interfaces)}")
    doc = f"/** {' — '.join(doc_bits)} */\n" if doc_bits else ""
    type_block = f"{doc}export interface {type_name} {{\n{body}\n}}\n"
    fn = _safe_fn_token(f"list_interface_{iface.name}")
    list_block = (
        f"/** Polymorphic instances of interface `{iface.name}`. */\n"
        f"export async function {fn}(\n"
        f"  knowledgeUrl: string, token: string\n"
        f"): Promise<{type_name}[]> {{\n"
        f"  const _response = await fetch(\n"
        f'    `${{knowledgeUrl}}/api/ontologies/main/interfaceTypes/{iface.name}/objects`,\n'
        f"    {{ headers: {{ Authorization: `Bearer ${{token}}` }} }},\n"
        f"  );\n"
        f"  if (!_response.ok) {{\n"
        f'    throw new Error(`{fn} failed (${{_response.status}}): ${{await _response.text()}}`);\n'
        f"  }}\n"
        f"  return _response.json();\n"
        f"}}\n"
    )
    return type_block + "\n" + list_block


def emit_typescript(schema: OntologySchema) -> str:
    header = (
        "/**\n"
        " * Generated by `holon codegen typescript` — do not hand-edit.\n"
        " *\n"
        " * Typed ObjectType interfaces, Ontology Interfaces, Action functions,\n"
        " * and RelationType link accessors, mirroring the live ontology at\n"
        " * generation time. Regenerate after any ontology change rather than\n"
        " * editing this file.\n"
        " */\n\n"
    )
    object_type_names = {_safe_interface_name(ot.name) for ot in schema.object_types}
    object_type_blocks = "\n\n".join(
        _emit_object_type(ot, schema.value_types, schema.shared_property_types) for ot in schema.object_types
    )
    interface_blocks = "\n".join(
        _emit_ontology_interface(
            iface, schema.value_types, schema.shared_property_types, object_type_names,
        )
        for iface in schema.interface_types
    )
    action_blocks = "\n\n".join(_emit_action_function(action) for action in schema.action_types)
    emitted_link_fns: set[str] = set()
    link_blocks = "\n".join(
        block
        for rel in schema.relation_types
        if (block := _emit_link_accessors(rel, emitted_link_fns))
    )
    parts = [header, object_type_blocks]
    if interface_blocks:
        parts.extend(["\n\n", interface_blocks])
    if action_blocks:
        parts.extend(["\n\n", action_blocks])
    if link_blocks:
        parts.extend(["\n\n", link_blocks])
    return "".join(parts) + "\n"
