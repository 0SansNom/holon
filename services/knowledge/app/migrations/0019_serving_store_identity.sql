-- Instance identity, read paths, Action effects, per-tenant plugins.

-- Every serving-store row carries its instance id (the ObjectType's
-- primary-key value) under `__primaryKey`, whatever the source column is.
UPDATE object_instance oi
SET data = oi.data || jsonb_build_object('__primaryKey', oi.data -> (ot.property_mapping ->> COALESCE(ot.primary_key, 'id')))
FROM object_type ot
WHERE ot.tenant_id = oi.tenant_id AND ot.name = oi.object_type
  AND NOT (oi.data ? '__primaryKey')
  AND oi.data ? (ot.property_mapping ->> COALESCE(ot.primary_key, 'id'));

UPDATE object_instance_history h
SET data = h.data || jsonb_build_object('__primaryKey', h.data -> (ot.property_mapping ->> COALESCE(ot.primary_key, 'id')))
FROM object_type ot
WHERE ot.tenant_id = h.tenant_id AND ot.name = h.object_type
  AND NOT h.deleted
  AND NOT (h.data ? '__primaryKey')
  AND h.data ? (ot.property_mapping ->> COALESCE(ot.primary_key, 'id'));

-- Keyset paging order, indexed (numeric ids zero-padded so they sort numerically).
ALTER TABLE object_instance ADD COLUMN IF NOT EXISTS sort_key TEXT
    GENERATED ALWAYS AS (CASE WHEN instance_id ~ '^[0-9]+$' THEN lpad(instance_id, 20, '0') ELSE instance_id END) STORED;
CREATE INDEX IF NOT EXISTS object_instance_sort
    ON object_instance (tenant_id, object_type, sort_key);

-- Column filters (`data @> {column: value}`), e.g. reverse foreign keys.
CREATE INDEX IF NOT EXISTS object_instance_data
    ON object_instance USING gin (data jsonb_path_ops);


-- Side effects of applied Actions, enqueued with the Action and run with retries.
CREATE TABLE IF NOT EXISTS action_effect (
    id BIGSERIAL PRIMARY KEY,
    tenant_id TEXT NOT NULL,
    invocation_id BIGINT,
    kind TEXT NOT NULL CHECK (kind IN ('function', 'webhook')),
    payload JSONB NOT NULL,
    attempts INT NOT NULL DEFAULT 0,
    next_attempt_at TIMESTAMPTZ NOT NULL DEFAULT now(),
    last_error TEXT,
    done_at TIMESTAMPTZ,
    created_at TIMESTAMPTZ NOT NULL DEFAULT now()
);
CREATE INDEX IF NOT EXISTS action_effect_due
    ON action_effect (next_attempt_at) WHERE done_at IS NULL;

-- A plugin runs for a tenant only once that tenant enables it.
CREATE TABLE IF NOT EXISTS plugin_tenant (
    tenant_id TEXT NOT NULL,
    name TEXT NOT NULL REFERENCES plugin_registration(name) ON DELETE CASCADE,
    status TEXT NOT NULL CHECK (status IN ('active', 'disabled')),
    updated_at TIMESTAMPTZ NOT NULL DEFAULT now(),
    PRIMARY KEY (tenant_id, name)
);

INSERT INTO plugin_tenant (tenant_id, name, status)
SELECT DISTINCT ot.tenant_id, r.name, 'active'
FROM plugin_registration r CROSS JOIN object_type ot
WHERE r.status = 'active'
ON CONFLICT DO NOTHING;

-- Classifications are written with the definition now, not by ingest.
INSERT INTO object_type_property (object_type_urn, property_name, classification)
SELECT ot.urn, m.value, COALESCE(ot.column_classification ->> m.value, 'internal')
FROM object_type ot, jsonb_each_text(ot.property_mapping) m
ON CONFLICT DO NOTHING;
