-- Serialize concurrent turns on the same agent_session so budgets and
-- transcript order cannot be bypassed by parallel POST /turns calls.
SET LOCAL lock_timeout = '5s';
SET LOCAL statement_timeout = '30s';

ALTER TABLE agent_session
    ADD COLUMN IF NOT EXISTS turn_in_progress BOOLEAN NOT NULL DEFAULT FALSE,
    ADD COLUMN IF NOT EXISTS turn_started_at TIMESTAMPTZ;
