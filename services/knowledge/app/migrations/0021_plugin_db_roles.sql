-- Execution adapter plugins read materialized instances through a database
-- role of their own, one per tenant (created on first use by Knowledge).
-- Such a role holds only SELECT on `object_instance`, and row-level
-- security limits it to its tenant: the tenant comes from the role the
-- session logged in as, which plugin code cannot change.
CREATE TABLE IF NOT EXISTS plugin_db_role (
    role_name TEXT PRIMARY KEY,
    tenant_id TEXT NOT NULL UNIQUE
);

CREATE OR REPLACE FUNCTION plugin_role_tenant() RETURNS TEXT
LANGUAGE sql STABLE SECURITY DEFINER SET search_path = public AS $$
    SELECT tenant_id FROM plugin_db_role WHERE role_name = session_user
$$;

ALTER TABLE object_instance ENABLE ROW LEVEL SECURITY;
DROP POLICY IF EXISTS plugin_tenant_rows ON object_instance;
CREATE POLICY plugin_tenant_rows ON object_instance FOR SELECT
    USING (tenant_id = plugin_role_tenant());
