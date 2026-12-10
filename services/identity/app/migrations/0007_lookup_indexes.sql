-- Small tables: a plain CREATE INDEX (the runner's transaction rules out
-- CONCURRENTLY), bounded by lock_timeout so a busy table fails the boot
-- fast instead of queueing every write behind it.

SET LOCAL lock_timeout = '5s';

-- The outbox relay reads unpublished rows in id order.
CREATE INDEX IF NOT EXISTS event_outbox_unpublished_idx
    ON event_outbox (id) WHERE published_at IS NULL;

-- Projects are looked up by name within a tenant.
CREATE INDEX IF NOT EXISTS project_tenant_name_idx ON project (tenant_id, name);
