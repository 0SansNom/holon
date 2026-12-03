-- A draft that renames properties records old -> new, so publishing can
-- carry the rename into everything that names the property: relation
-- keys, action edits, object set filters, instance edits and other
-- ObjectTypes' link aggregates.
ALTER TABLE object_type_version ADD COLUMN IF NOT EXISTS renamed_properties JSONB NOT NULL DEFAULT '{}';
