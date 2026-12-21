-- A plain CREATE INDEX (the runner's transaction rules out CONCURRENTLY)
-- blocks writes to event_outbox while it builds. On a large table, create
-- these indexes CONCURRENTLY by hand first: IF NOT EXISTS then skips them.

SET LOCAL lock_timeout = '5s';
SET LOCAL statement_timeout = '60s';

-- The outbox relay reads unpublished rows in id order.
CREATE INDEX IF NOT EXISTS event_outbox_unpublished_idx
    ON event_outbox (id) WHERE published_at IS NULL;

-- The relay purges published rows by age.
CREATE INDEX IF NOT EXISTS event_outbox_published_at_idx
    ON event_outbox (published_at) WHERE published_at IS NOT NULL;
