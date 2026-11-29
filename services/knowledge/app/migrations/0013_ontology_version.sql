-- Whole-ontology history: one row per change to a tenant's live
-- definitions (ObjectTypes, RelationTypes, interfaces, actions, value
-- types, shared properties, groups, object sets). Recorded under the
-- ontology write lock, so versions are gap-free and ordered; a write
-- that leaves the definitions unchanged records nothing.
CREATE TABLE IF NOT EXISTS ontology_version (
    tenant_id TEXT NOT NULL,
    version INT NOT NULL,
    content_hash TEXT NOT NULL,
    snapshot JSONB NOT NULL,
    changes JSONB NOT NULL DEFAULT '{}',
    created_at TIMESTAMPTZ NOT NULL DEFAULT now(),
    PRIMARY KEY (tenant_id, version)
);
