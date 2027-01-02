-- Chained sessions are started by Automation from the session_completed
-- event, which must carry the countries ABAC checks (caller and mandant).
-- Adding nullable columns only touches the catalog.

SET LOCAL lock_timeout = '5s';
SET LOCAL statement_timeout = '60s';

ALTER TABLE agent_session ADD COLUMN IF NOT EXISTS country TEXT;
ALTER TABLE agent_session ADD COLUMN IF NOT EXISTS on_behalf_of_country TEXT;
