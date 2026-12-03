-- The live version a draft was proposed against. Publishing refuses a
-- draft whose base is no longer live (it would silently discard
-- whatever was published in between); `rebase` re-applies the draft's
-- own changes onto the current live version. NULL = legacy draft.
ALTER TABLE object_type_version ADD COLUMN IF NOT EXISTS base_version INT;

-- Every ObjectType gets a history row for version 1, so v1 is diffable
-- and rebasable like any later version. Only possible while v1 is still
-- live; types already past v1 lost their v1 state before this existed.
INSERT INTO object_type_version (
    object_type_urn, tenant_id, version, property_mapping, description, implements,
    derived_properties, project_urn, markings, property_formats, conditional_formats,
    property_types, link_constraint_bindings, interface_property_bindings,
    primary_key, title_key, plural_display_name, lifecycle_status, visibility, icon,
    deprecation_reason, deprecation_deadline, replacement_urn, status, published_at
)
SELECT
    o.urn, o.tenant_id, 1, o.property_mapping, o.description, o.implements,
    o.derived_properties, o.project_urn, o.markings, o.property_formats, o.conditional_formats,
    o.property_types, o.link_constraint_bindings, o.interface_property_bindings,
    o.primary_key, o.title_key, o.plural_display_name, o.lifecycle_status, o.visibility, o.icon,
    o.deprecation_reason, o.deprecation_deadline, o.replacement_urn, 'published', o.created_at
FROM object_type o
WHERE o.version = 1
ON CONFLICT (object_type_urn, version) DO NOTHING;
