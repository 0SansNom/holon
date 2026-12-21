-- The copy of workspace admins into tenant#admin runs once per tenant.
-- A later removal of those grants stays removed across restarts.

ALTER TABLE tenant ADD COLUMN admin_backfill_done boolean NOT NULL DEFAULT false;
