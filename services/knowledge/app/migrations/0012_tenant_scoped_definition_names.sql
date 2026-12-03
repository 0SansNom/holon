-- Ontology definitions are identified by (tenant, name): instance state
-- (object_instance, edits, tombstones, markings) is already keyed by the
-- ObjectType name per tenant, and every registry (interfaces, actions,
-- value types, groups) references ObjectTypes by bare name. The URN keeps
-- the workspace an ObjectType or RelationType was created in, but two
-- workspaces can no longer hold the same name.
CREATE UNIQUE INDEX IF NOT EXISTS object_type_tenant_name_key ON object_type (tenant_id, name);
CREATE UNIQUE INDEX IF NOT EXISTS relation_type_tenant_name_key ON relation_type (tenant_id, name);
