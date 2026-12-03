-- Instances whose search document is stale because of a change that is not
-- a sync: Action edits, deletions, instance markings, Action-created rows.
-- Filled by triggers, so every writer is covered; drained by Knowledge.
CREATE TABLE IF NOT EXISTS search_reindex_queue (
    tenant_id TEXT NOT NULL,
    object_type TEXT NOT NULL,
    instance_id TEXT NOT NULL,
    queued_at TIMESTAMPTZ NOT NULL DEFAULT clock_timestamp(),
    PRIMARY KEY (tenant_id, object_type, instance_id)
);

CREATE OR REPLACE FUNCTION queue_instance_reindex() RETURNS trigger AS $$
DECLARE
    r RECORD;
    object_type_name TEXT;
BEGIN
    IF TG_OP = 'DELETE' THEN
        r := OLD;
    ELSE
        r := NEW;
    END IF;
    IF TG_TABLE_NAME = 'instance_marking' THEN
        object_type_name := split_part(r.object_type_urn, ':', 5);
    ELSE
        object_type_name := r.object_type;
    END IF;
    INSERT INTO search_reindex_queue (tenant_id, object_type, instance_id)
    VALUES (r.tenant_id, object_type_name, r.instance_id)
    ON CONFLICT (tenant_id, object_type, instance_id) DO UPDATE SET queued_at = clock_timestamp();
    RETURN NULL;
END
$$ LANGUAGE plpgsql;

DROP TRIGGER IF EXISTS object_instance_edit_reindex ON object_instance_edit;
CREATE TRIGGER object_instance_edit_reindex
    AFTER INSERT OR UPDATE OR DELETE ON object_instance_edit
    FOR EACH ROW EXECUTE FUNCTION queue_instance_reindex();

DROP TRIGGER IF EXISTS object_instance_tombstone_reindex ON object_instance_tombstone;
CREATE TRIGGER object_instance_tombstone_reindex
    AFTER INSERT OR UPDATE OR DELETE ON object_instance_tombstone
    FOR EACH ROW EXECUTE FUNCTION queue_instance_reindex();

DROP TRIGGER IF EXISTS instance_marking_reindex ON instance_marking;
CREATE TRIGGER instance_marking_reindex
    AFTER INSERT OR UPDATE OR DELETE ON instance_marking
    FOR EACH ROW EXECUTE FUNCTION queue_instance_reindex();

-- Sync writes reindex the whole type themselves; only rows an Action
-- created (snapshot -1) need the queue.
DROP TRIGGER IF EXISTS object_instance_created_reindex ON object_instance;
CREATE TRIGGER object_instance_created_reindex
    AFTER INSERT OR UPDATE ON object_instance
    FOR EACH ROW WHEN (NEW.source_snapshot_id = -1)
    EXECUTE FUNCTION queue_instance_reindex();

DROP TRIGGER IF EXISTS object_instance_created_delete_reindex ON object_instance;
CREATE TRIGGER object_instance_created_delete_reindex
    AFTER DELETE ON object_instance
    FOR EACH ROW WHEN (OLD.source_snapshot_id = -1)
    EXECUTE FUNCTION queue_instance_reindex();
