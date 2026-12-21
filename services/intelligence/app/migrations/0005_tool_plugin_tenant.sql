-- Tool plugins belong to the tenant that registered them. Rows from before
-- this file get tenant_id NULL; Intelligence assigns them to its process
-- tenant at boot (tool_plugin_registry.claim_legacy_tool_plugins), the
-- tenant their authorization was always seeded under.

SET LOCAL lock_timeout = '5s';
SET LOCAL statement_timeout = '60s';

ALTER TABLE plugin_registration ADD COLUMN IF NOT EXISTS tenant_id TEXT;
ALTER TABLE plugin_registration DROP CONSTRAINT IF EXISTS plugin_registration_pkey;

CREATE UNIQUE INDEX IF NOT EXISTS plugin_registration_tenant_name_uidx
    ON plugin_registration (tenant_id, name);
CREATE INDEX IF NOT EXISTS plugin_registration_tenant_active_idx
    ON plugin_registration (tenant_id, plugin_type) WHERE status = 'active';
