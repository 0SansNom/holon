-- A principal belongs to an existing tenant, a project to an existing
-- workspace of its tenant. NOT VALID: enforced on every new write at once,
-- without scanning stored rows. 0008 validates them in its own transaction,
-- so these tables are locked only for the catalog change.

SET LOCAL lock_timeout = '5s';
SET LOCAL statement_timeout = '60s';

ALTER TABLE principal ADD CONSTRAINT principal_tenant_fk
    FOREIGN KEY (tenant_id) REFERENCES tenant (tenant_id) NOT VALID;
ALTER TABLE project ADD CONSTRAINT project_workspace_fk
    FOREIGN KEY (tenant_id, workspace_id) REFERENCES workspace (tenant_id, workspace_id) NOT VALID;
