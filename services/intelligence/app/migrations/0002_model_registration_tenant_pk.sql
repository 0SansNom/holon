-- Scope model_registration primary key by tenant_id so tenants cannot
-- collide, squat, overwrite, or probe each other's model names.
SET LOCAL lock_timeout = '5s';
SET LOCAL statement_timeout = '30s';

ALTER TABLE model_registration DROP CONSTRAINT IF EXISTS model_registration_pkey;
ALTER TABLE model_registration ADD PRIMARY KEY (tenant_id, name);
