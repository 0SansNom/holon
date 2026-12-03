-- lifecycle_status is a maturity axis only: experimental -> active -> deprecated.
-- `promoted` behaved exactly like `active`, `example` like `experimental`.
UPDATE object_type SET lifecycle_status = 'active' WHERE lifecycle_status = 'promoted';
UPDATE object_type_version SET lifecycle_status = 'active' WHERE lifecycle_status = 'promoted';

UPDATE object_type SET lifecycle_status = 'experimental' WHERE lifecycle_status = 'example';
UPDATE object_type_version SET lifecycle_status = 'experimental' WHERE lifecycle_status = 'example';
UPDATE relation_type SET lifecycle_status = 'experimental' WHERE lifecycle_status = 'example';
UPDATE interface_type SET lifecycle_status = 'experimental' WHERE lifecycle_status = 'example';
UPDATE action_type SET lifecycle_status = 'experimental' WHERE lifecycle_status = 'example';
UPDATE value_type SET lifecycle_status = 'experimental' WHERE lifecycle_status = 'example';
UPDATE value_type_revision SET lifecycle_status = 'experimental' WHERE lifecycle_status = 'example';
UPDATE object_set SET lifecycle_status = 'experimental' WHERE lifecycle_status = 'example';

-- Per-property statuses inside property_types.
UPDATE object_type o SET property_types = (
    SELECT jsonb_object_agg(
        k,
        CASE WHEN v->>'lifecycle_status' = 'example'
             THEN jsonb_set(v, '{lifecycle_status}', '"experimental"') ELSE v END
    )
    FROM jsonb_each(o.property_types) AS e(k, v)
)
WHERE EXISTS (
    SELECT 1 FROM jsonb_each(o.property_types) AS e(k, v) WHERE v->>'lifecycle_status' = 'example'
);
UPDATE object_type_version o SET property_types = (
    SELECT jsonb_object_agg(
        k,
        CASE WHEN v->>'lifecycle_status' = 'example'
             THEN jsonb_set(v, '{lifecycle_status}', '"experimental"') ELSE v END
    )
    FROM jsonb_each(o.property_types) AS e(k, v)
)
WHERE EXISTS (
    SELECT 1 FROM jsonb_each(o.property_types) AS e(k, v) WHERE v->>'lifecycle_status' = 'example'
);

ALTER TABLE object_type DROP CONSTRAINT IF EXISTS object_type_lifecycle_status_check;
ALTER TABLE object_type ADD CONSTRAINT object_type_lifecycle_status_check
    CHECK (lifecycle_status IN ('experimental', 'active', 'deprecated'));
ALTER TABLE relation_type DROP CONSTRAINT IF EXISTS relation_type_lifecycle_status_check;
ALTER TABLE relation_type ADD CONSTRAINT relation_type_lifecycle_status_check
    CHECK (lifecycle_status IN ('experimental', 'active', 'deprecated'));
ALTER TABLE interface_type DROP CONSTRAINT IF EXISTS interface_type_lifecycle_status_check;
ALTER TABLE interface_type ADD CONSTRAINT interface_type_lifecycle_status_check
    CHECK (lifecycle_status IN ('experimental', 'active', 'deprecated'));
ALTER TABLE action_type DROP CONSTRAINT IF EXISTS action_type_lifecycle_status_check;
ALTER TABLE action_type ADD CONSTRAINT action_type_lifecycle_status_check
    CHECK (lifecycle_status IN ('experimental', 'active', 'deprecated'));
ALTER TABLE value_type DROP CONSTRAINT IF EXISTS value_type_lifecycle_status_check;
ALTER TABLE value_type ADD CONSTRAINT value_type_lifecycle_status_check
    CHECK (lifecycle_status IN ('experimental', 'active', 'deprecated'));
ALTER TABLE object_set DROP CONSTRAINT IF EXISTS object_set_lifecycle_status_check;
ALTER TABLE object_set ADD CONSTRAINT object_set_lifecycle_status_check
    CHECK (lifecycle_status IN ('experimental', 'active', 'deprecated'));
