-- Each tenant keeps its own registration of a plugin: two tenants can use
-- the same name for different code, and a function, format or adapter name
-- one tenant claims stays free for the others.
ALTER TABLE plugin_tenant DROP CONSTRAINT IF EXISTS plugin_tenant_name_fkey;
ALTER TABLE plugin_tenant
    ADD COLUMN IF NOT EXISTS plugin_type TEXT,
    ADD COLUMN IF NOT EXISTS version TEXT,
    ADD COLUMN IF NOT EXISTS manifest JSONB,
    ADD COLUMN IF NOT EXISTS checksum TEXT,
    ADD COLUMN IF NOT EXISTS registered_at TIMESTAMPTZ NOT NULL DEFAULT now();

UPDATE plugin_tenant t
SET plugin_type = r.plugin_type, version = r.version, manifest = r.manifest,
    checksum = r.checksum, registered_at = r.registered_at
FROM plugin_registration r
WHERE r.name = t.name;

DELETE FROM plugin_tenant WHERE manifest IS NULL;

ALTER TABLE plugin_tenant
    ALTER COLUMN plugin_type SET NOT NULL,
    ALTER COLUMN version SET NOT NULL,
    ALTER COLUMN manifest SET NOT NULL,
    ALTER COLUMN checksum SET NOT NULL;

CREATE INDEX IF NOT EXISTS plugin_tenant_active
    ON plugin_tenant (tenant_id, plugin_type) WHERE status = 'active';

DROP TABLE IF EXISTS plugin_registration;
