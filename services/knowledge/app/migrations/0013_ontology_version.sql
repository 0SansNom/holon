-- Whole-ontology history: one row per change to a tenant's live
-- definitions (ObjectTypes, RelationTypes, interfaces, actions, value
-- types, shared properties, groups, object sets, markings). Recorded under
-- the ontology write lock, so versions are gap-free and ordered; a write
-- that leaves the definitions unchanged records nothing.
--
-- Definitions are stored once per distinct content (`ontology_definition`);
-- a version is a manifest {registry: {name: content_hash}}, so an unchanged
-- definition costs nothing in later versions.
CREATE TABLE IF NOT EXISTS ontology_definition (
    tenant_id TEXT NOT NULL,
    content_hash TEXT NOT NULL,
    body JSONB NOT NULL,
    PRIMARY KEY (tenant_id, content_hash)
);

CREATE TABLE IF NOT EXISTS ontology_version (
    tenant_id TEXT NOT NULL,
    version INT NOT NULL,
    content_hash TEXT NOT NULL,
    manifest JSONB NOT NULL,
    changes JSONB NOT NULL DEFAULT '{}',
    actor_urn TEXT NOT NULL,
    restored_from INT,
    created_at TIMESTAMPTZ NOT NULL DEFAULT now(),
    PRIMARY KEY (tenant_id, version)
);
