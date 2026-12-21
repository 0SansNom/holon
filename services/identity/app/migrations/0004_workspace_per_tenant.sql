-- A workspace id is unique inside its tenant. Two filiales may both use "main".

ALTER TABLE workspace DROP CONSTRAINT workspace_pkey;
ALTER TABLE workspace ADD PRIMARY KEY (tenant_id, workspace_id);
