-- Tenant scoping for evaluation gold-set questions and runs.
-- NULL means shared starter/global questions visible to every tenant.

SET LOCAL lock_timeout = '5s';
SET LOCAL statement_timeout = '60s';

ALTER TABLE gold_set_question
    ADD COLUMN IF NOT EXISTS tenant_id TEXT;

ALTER TABLE eval_run
    ADD COLUMN IF NOT EXISTS tenant_id TEXT;

CREATE INDEX IF NOT EXISTS gold_set_question_tenant_idx
    ON gold_set_question (tenant_id, id);

CREATE INDEX IF NOT EXISTS eval_run_tenant_idx
    ON eval_run (tenant_id, id DESC);
