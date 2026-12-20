-- SCIM clients look users up by the userName they sent (usually an e-mail),
-- which the URN local name cannot hold as-is. Kept verbatim, unique per
-- tenant without regard to case, as IdPs compare it.

SET LOCAL lock_timeout = '5s';
SET LOCAL statement_timeout = '60s';

ALTER TABLE principal ADD COLUMN IF NOT EXISTS scim_user_name TEXT;

CREATE UNIQUE INDEX IF NOT EXISTS principal_tenant_scim_user_name_uidx
    ON principal (tenant_id, lower(scim_user_name)) WHERE scim_user_name IS NOT NULL;
