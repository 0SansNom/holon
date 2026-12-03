-- Cross-replica cache clock. Bumped in the same transaction as the
-- definition write, so another Knowledge pod drops its compiled
-- ontology on the next read instead of serving it until the TTL.
CREATE TABLE IF NOT EXISTS ontology_epoch (
    tenant_id TEXT PRIMARY KEY,
    epoch BIGINT NOT NULL DEFAULT 0
);

CREATE OR REPLACE FUNCTION holon_bump_ontology_epoch() RETURNS trigger
LANGUAGE plpgsql
AS $$
DECLARE
    tid TEXT;
BEGIN
    IF TG_TABLE_NAME = 'object_type_property' THEN
        tid := split_part(COALESCE(NEW.object_type_urn, OLD.object_type_urn), ':', 2);
    ELSE
        tid := COALESCE(NEW.tenant_id, OLD.tenant_id);
    END IF;
    IF tid IS NULL OR tid = '' THEN
        RETURN COALESCE(NEW, OLD);
    END IF;
    INSERT INTO ontology_epoch (tenant_id, epoch) VALUES (tid, 1)
    ON CONFLICT (tenant_id) DO UPDATE SET epoch = ontology_epoch.epoch + 1;
    RETURN COALESCE(NEW, OLD);
END;
$$;

DROP TRIGGER IF EXISTS holon_epoch_object_type ON object_type;
CREATE TRIGGER holon_epoch_object_type
    AFTER INSERT OR UPDATE OR DELETE ON object_type
    FOR EACH ROW EXECUTE FUNCTION holon_bump_ontology_epoch();

DROP TRIGGER IF EXISTS holon_epoch_relation_type ON relation_type;
CREATE TRIGGER holon_epoch_relation_type
    AFTER INSERT OR UPDATE OR DELETE ON relation_type
    FOR EACH ROW EXECUTE FUNCTION holon_bump_ontology_epoch();

DROP TRIGGER IF EXISTS holon_epoch_interface_type ON interface_type;
CREATE TRIGGER holon_epoch_interface_type
    AFTER INSERT OR UPDATE OR DELETE ON interface_type
    FOR EACH ROW EXECUTE FUNCTION holon_bump_ontology_epoch();

DROP TRIGGER IF EXISTS holon_epoch_action_type ON action_type;
CREATE TRIGGER holon_epoch_action_type
    AFTER INSERT OR UPDATE OR DELETE ON action_type
    FOR EACH ROW EXECUTE FUNCTION holon_bump_ontology_epoch();

DROP TRIGGER IF EXISTS holon_epoch_value_type ON value_type;
CREATE TRIGGER holon_epoch_value_type
    AFTER INSERT OR UPDATE OR DELETE ON value_type
    FOR EACH ROW EXECUTE FUNCTION holon_bump_ontology_epoch();

DROP TRIGGER IF EXISTS holon_epoch_shared_property_type ON shared_property_type;
CREATE TRIGGER holon_epoch_shared_property_type
    AFTER INSERT OR UPDATE OR DELETE ON shared_property_type
    FOR EACH ROW EXECUTE FUNCTION holon_bump_ontology_epoch();

DROP TRIGGER IF EXISTS holon_epoch_object_type_group ON object_type_group;
CREATE TRIGGER holon_epoch_object_type_group
    AFTER INSERT OR UPDATE OR DELETE ON object_type_group
    FOR EACH ROW EXECUTE FUNCTION holon_bump_ontology_epoch();

DROP TRIGGER IF EXISTS holon_epoch_object_set ON object_set;
CREATE TRIGGER holon_epoch_object_set
    AFTER INSERT OR UPDATE OR DELETE ON object_set
    FOR EACH ROW EXECUTE FUNCTION holon_bump_ontology_epoch();

DROP TRIGGER IF EXISTS holon_epoch_object_type_property ON object_type_property;
CREATE TRIGGER holon_epoch_object_type_property
    AFTER INSERT OR UPDATE OR DELETE ON object_type_property
    FOR EACH ROW EXECUTE FUNCTION holon_bump_ontology_epoch();
