-- Tie a saga compensation to the invocation this approval applied,
-- and remember which edit row that invocation wrote so a later edit
-- of the same property is left alone.
ALTER TABLE action_invocation ADD COLUMN IF NOT EXISTS approval_id BIGINT;

CREATE INDEX IF NOT EXISTS action_invocation_approval_idx
    ON action_invocation (tenant_id, approval_id);

ALTER TABLE object_instance_edit ADD COLUMN IF NOT EXISTS invocation_id BIGINT;
