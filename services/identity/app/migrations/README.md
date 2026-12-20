# Migrations

Applied once each, in filename order, by `holon_common.run_migrations`
(called from this service's `lifespan()`). Tracked in the
`schema_migrations` table — never edit a file after it has shipped;
write a new one instead, even to fix a mistake in an already-applied
migration.

Identity is **migrations-first**. `0000_baseline.sql` is the CREATE TABLE
baseline (idempotent `IF NOT EXISTS`). `0001`–`0002` are the historical
non-additive follow-ups. Schema lives only in these files — there is no
domain `ensure_schema()` / in-module `DDL` string. Additive changes go
in a new `NNNN_*.sql` file.

## Convention

- Filename: `NNNN_short_description.sql` — four-digit, zero-padded,
  sequential, lowercase, underscores. `0003_add_widget_kind_column.sql`.
  A name that doesn't match this pattern fails boot
  (`MigrationFilenameError`) and names the file. A typo in the number or
  an uppercase letter never ships quietly.
- One concern per file.
- Plain SQL, no explicit `BEGIN`/`COMMIT`/`ROLLBACK` — `run_migrations`
  already wraps the whole file in its own `conn.transaction()`. A
  `COMMIT` inside the file would close that transaction out from under
  asyncpg, which then errors trying to commit or roll back a transaction
  that's no longer open. If a change genuinely needs a savepoint, use
  `SAVEPOINT`/`RELEASE SAVEPOINT` inside the already-open transaction,
  never a nested `BEGIN`.
- Start a file that takes table locks (`ALTER TABLE`, `CREATE INDEX`)
  with `SET LOCAL lock_timeout = '5s';` and `SET LOCAL statement_timeout`.
  The first bounds the wait for a lock, not how long the lock is then
  held; the second bounds each statement (index build, validation scan),
  which blocks writes to its table until the file commits. `CREATE INDEX
  CONCURRENTLY` is not available: each file runs in a transaction. For a
  large table, build the index CONCURRENTLY by hand before deploying and
  write the migration with `IF NOT EXISTS`. Add a foreign key `NOT VALID`
  in one file and `VALIDATE CONSTRAINT` in a later one: validation then
  runs without the `ALTER TABLE` lock, and writes go on.
- Never edit or delete a merged migration file, even to fix a typo in a
  comment — the runner records a SHA-256 **checksum** and fails boot if
  an already-applied file’s contents change. Ship a follow-up migration
  instead.
