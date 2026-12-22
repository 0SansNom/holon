-- A plain CREATE INDEX (the runner's transaction rules out CONCURRENTLY)
-- blocks writes to its table while it builds. lock_timeout bounds the wait
-- for the lock, statement_timeout the build. On a large lineage_edge or
-- dataset_version, create the index CONCURRENTLY by hand first: IF NOT
-- EXISTS then skips it.

SET LOCAL lock_timeout = '5s';
SET LOCAL statement_timeout = '120s';

-- The lineage graph loads the edges that end at the current versions.
CREATE INDEX IF NOT EXISTS lineage_edge_tenant_target_idx
    ON lineage_edge (tenant_id, target_urn);

-- Latest version of a dataset, and its newest versions for the lineage sidebar.
CREATE INDEX IF NOT EXISTS dataset_version_dataset_created_idx
    ON dataset_version (dataset_urn, created_at DESC);
