-- Validates 0006's foreign keys against stored rows, only when none would
-- fail, so a database with older orphans still boots (and keeps them until
-- cleaned). VALIDATE CONSTRAINT takes SHARE UPDATE EXCLUSIVE: writes go on
-- during the scan.

SET LOCAL lock_timeout = '5s';
SET LOCAL statement_timeout = '60s';

DO $$
BEGIN
    IF NOT EXISTS (
        SELECT 1 FROM principal p WHERE NOT EXISTS (SELECT 1 FROM tenant t WHERE t.tenant_id = p.tenant_id)
    ) THEN
        ALTER TABLE principal VALIDATE CONSTRAINT principal_tenant_fk;
    END IF;
    IF NOT EXISTS (
        SELECT 1 FROM project p WHERE NOT EXISTS (
            SELECT 1 FROM workspace w WHERE w.tenant_id = p.tenant_id AND w.workspace_id = p.workspace_id
        )
    ) THEN
        ALTER TABLE project VALIDATE CONSTRAINT project_workspace_fk;
    END IF;
END $$;
