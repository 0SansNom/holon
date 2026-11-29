-- Integrity rules the application already applies, enforced by the database
-- too, so a direct SQL write cannot break them. Foreign keys are deferred to
-- commit: a restore or a delete touches several registries in one
-- transaction, in whatever order.

-- A draft must say which live version it was proposed against.
ALTER TABLE object_type_version DROP CONSTRAINT IF EXISTS object_type_version_draft_base;
ALTER TABLE object_type_version ADD CONSTRAINT object_type_version_draft_base
    CHECK (status <> 'draft' OR base_version IS NOT NULL) NOT VALID;

-- Names are the tenant-wide key and a URN segment.
ALTER TABLE object_type ADD CONSTRAINT object_type_name_format
    CHECK (name ~ '^[A-Za-z0-9][A-Za-z0-9_.-]{0,127}$');
ALTER TABLE relation_type ADD CONSTRAINT relation_type_name_format
    CHECK (name ~ '^[A-Za-z0-9][A-Za-z0-9_.-]{0,127}$');
ALTER TABLE interface_type ADD CONSTRAINT interface_type_name_format
    CHECK (name ~ '^[A-Za-z0-9][A-Za-z0-9_.-]{0,127}$');
ALTER TABLE action_type ADD CONSTRAINT action_type_name_format
    CHECK (name ~ '^[A-Za-z0-9][A-Za-z0-9_.-]{0,127}$');
ALTER TABLE value_type ADD CONSTRAINT value_type_name_format
    CHECK (name ~ '^[A-Za-z0-9][A-Za-z0-9_.-]{0,127}$');
ALTER TABLE shared_property_type ADD CONSTRAINT shared_property_type_name_format
    CHECK (api_name ~ '^[A-Za-z0-9][A-Za-z0-9_.-]{0,127}$');
ALTER TABLE object_type_group ADD CONSTRAINT object_type_group_name_format
    CHECK (name ~ '^[A-Za-z0-9][A-Za-z0-9_.-]{0,127}$');
ALTER TABLE object_set ADD CONSTRAINT object_set_name_format
    CHECK (name ~ '^[A-Za-z0-9][A-Za-z0-9_.-]{0,127}$');

-- Per-property statuses inside property_types use the same single axis.
ALTER TABLE object_type ADD CONSTRAINT object_type_property_lifecycle_check CHECK (
    NOT jsonb_path_exists(
        property_types,
        '$.*.lifecycle_status ? (@ != "experimental" && @ != "active" && @ != "deprecated")'
    )
);
ALTER TABLE object_type_version ADD CONSTRAINT object_type_version_property_lifecycle_check CHECK (
    NOT jsonb_path_exists(
        property_types,
        '$.*.lifecycle_status ? (@ != "experimental" && @ != "active" && @ != "deprecated")'
    )
);

-- A foreign key can only express "many rows point at one": many_to_one or
-- one_to_one. No exemption for older rows.
ALTER TABLE relation_type ADD CONSTRAINT relation_type_foreign_key_cardinality CHECK (
    storage_kind <> 'foreign_key' OR cardinality IN ('many_to_one', 'one_to_one')
);

-- References between definitions.
ALTER TABLE relation_type ADD CONSTRAINT relation_type_source_fk
    FOREIGN KEY (source_object_type_urn) REFERENCES object_type (urn) DEFERRABLE INITIALLY DEFERRED;
ALTER TABLE relation_type ADD CONSTRAINT relation_type_target_fk
    FOREIGN KEY (target_object_type_urn) REFERENCES object_type (urn) DEFERRABLE INITIALLY DEFERRED;
ALTER TABLE relation_type ADD CONSTRAINT relation_type_mid_fk
    FOREIGN KEY (mid_object_type_urn) REFERENCES object_type (urn) DEFERRABLE INITIALLY DEFERRED;
ALTER TABLE object_set ADD CONSTRAINT object_set_object_type_fk
    FOREIGN KEY (object_type_urn) REFERENCES object_type (urn) DEFERRABLE INITIALLY DEFERRED;
ALTER TABLE action_type ADD CONSTRAINT action_type_target_object_type_fk
    FOREIGN KEY (tenant_id, target_object_type) REFERENCES object_type (tenant_id, name)
    DEFERRABLE INITIALLY DEFERRED;
ALTER TABLE action_type ADD CONSTRAINT action_type_target_interface_fk
    FOREIGN KEY (tenant_id, target_interface) REFERENCES interface_type (tenant_id, name)
    DEFERRABLE INITIALLY DEFERRED;
ALTER TABLE instance_marking ADD CONSTRAINT instance_marking_object_type_fk
    FOREIGN KEY (object_type_urn) REFERENCES object_type (urn) DEFERRABLE INITIALLY DEFERRED;
ALTER TABLE relation_link ADD CONSTRAINT relation_link_relation_fk
    FOREIGN KEY (relation_urn) REFERENCES relation_type (urn) DEFERRABLE INITIALLY DEFERRED;
ALTER TABLE relation_link_overlay ADD CONSTRAINT relation_link_overlay_relation_fk
    FOREIGN KEY (relation_urn) REFERENCES relation_type (urn) DEFERRABLE INITIALLY DEFERRED;
