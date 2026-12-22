-- The `sort_key` column of 0019 used lpad(instance_id, 20, '0'), which
-- truncates a numeric id longer than 20 digits: keyset paging then skipped
-- every id sharing those 20 digits past a page boundary. Reads now order on
-- instance_sort_key(instance_id), which pads without truncating.
--
-- No table rewrite: an expression index, not a new stored column. The
-- index build blocks writes to object_instance while it runs; on a large
-- table, build it CONCURRENTLY by hand first (IF NOT EXISTS then skips it).
-- The old column and its index stay until no running replica reads them.

SET LOCAL lock_timeout = '5s';
SET LOCAL statement_timeout = '15min';

CREATE OR REPLACE FUNCTION instance_sort_key(instance_id TEXT) RETURNS TEXT
    LANGUAGE sql IMMUTABLE PARALLEL SAFE
    AS $$
        SELECT CASE WHEN instance_id ~ '^[0-9]+$'
                    THEN repeat('0', greatest(0, 40 - length(instance_id))) || instance_id
                    ELSE instance_id END
    $$;

CREATE INDEX IF NOT EXISTS object_instance_sort_untruncated
    ON object_instance (tenant_id, object_type, instance_sort_key(instance_id), instance_id);
