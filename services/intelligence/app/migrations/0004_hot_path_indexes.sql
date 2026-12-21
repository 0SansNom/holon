-- A plain CREATE INDEX (the runner's transaction rules out CONCURRENTLY)
-- blocks writes to its table while it builds. lock_timeout bounds the wait
-- for the lock, statement_timeout the build. On a large table, create the
-- index CONCURRENTLY by hand first: IF NOT EXISTS then skips it.

SET LOCAL lock_timeout = '5s';
SET LOCAL statement_timeout = '120s';

-- Every turn reads its session transcript in id order.
CREATE INDEX IF NOT EXISTS agent_turn_session_idx ON agent_turn (session_urn, id);

-- The expiry sweep runs every few seconds in each pod.
CREATE INDEX IF NOT EXISTS agent_session_running_expiry_idx
    ON agent_session (expires_at) WHERE status = 'running';

-- The outbox relay reads unpublished rows in id order.
CREATE INDEX IF NOT EXISTS event_outbox_unpublished_idx
    ON event_outbox (id) WHERE published_at IS NULL;
