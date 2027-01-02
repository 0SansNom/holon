-- Tenant scoping for evaluation gold-set questions and runs.
ALTER TABLE gold_set_question
    ADD COLUMN IF NOT EXISTS tenant_id TEXT NOT NULL DEFAULT 'acme';

ALTER TABLE eval_run
    ADD COLUMN IF NOT EXISTS tenant_id TEXT NOT NULL DEFAULT 'acme';

CREATE INDEX IF NOT EXISTS gold_set_question_tenant_idx
    ON gold_set_question (tenant_id, id);

CREATE INDEX IF NOT EXISTS eval_run_tenant_idx
    ON eval_run (tenant_id, id DESC);
