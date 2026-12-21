-- The scheduler looks up the last run of every scheduled source and pipeline
-- each minute. A plain CREATE INDEX (the runner's transaction rules out
-- CONCURRENTLY) blocks writes to its table while it builds: lock_timeout bounds
-- the wait for the lock, statement_timeout the build. On a large sync_run,
-- create these indexes CONCURRENTLY by hand first: IF NOT EXISTS then skips them.

SET LOCAL lock_timeout = '5s';
SET LOCAL statement_timeout = '300s';

CREATE INDEX IF NOT EXISTS sync_run_tenant_dataset_finished_idx
    ON sync_run (tenant_id, dataset_urn, finished_at DESC);

CREATE INDEX IF NOT EXISTS sync_failure_tenant_dataset_finished_idx
    ON sync_failure (tenant_id, dataset_urn, finished_at DESC);

CREATE INDEX IF NOT EXISTS pipeline_run_tenant_pipeline_idx
    ON pipeline_run (tenant_id, pipeline_name, id DESC);
