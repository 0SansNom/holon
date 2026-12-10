-- A principal belongs to an existing tenant, a project to an existing
-- workspace of its tenant. NOT VALID: enforced on every new write at once;
-- rows already stored are checked below only when none would fail, so a
-- database with older orphans still boots (and keeps them until cleaned).

SET LOCAL lock_timeout = '5s';

ALTER TABLE principal ADD CONSTRAINT principal_tenant_fk
    FOREIGN KEY (tenant_id) REFERENCES tenant (tenant_id) NOT VALID;
ALTER TABLE project ADD CONSTRAINT project_workspace_fk
    FOREIGN KEY (tenant_id, workspace_id) REFERENCES workspace (tenant_id, workspace_id) NOT VALID;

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
