-- A plain CREATE INDEX (the runner's transaction rules out CONCURRENTLY)
-- blocks writes to its table while it builds. lock_timeout bounds the wait
-- for the lock, statement_timeout the build. On a large event_outbox,
-- create the index CONCURRENTLY by hand first: IF NOT EXISTS then skips it.

SET LOCAL lock_timeout = '5s';
SET LOCAL statement_timeout = '60s';

-- The outbox relay reads unpublished rows in id order.
CREATE INDEX IF NOT EXISTS event_outbox_unpublished_idx
    ON event_outbox (id) WHERE published_at IS NULL;

-- Projects are looked up by name within a tenant.
CREATE INDEX IF NOT EXISTS project_tenant_name_idx ON project (tenant_id, name);
