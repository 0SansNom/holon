-- A materialised snapshot that drops an instance records that fact.
-- as-of reads after the drop answer "gone", not the last payload.
ALTER TABLE object_instance_history
    ADD COLUMN IF NOT EXISTS deleted BOOLEAN NOT NULL DEFAULT false;
