# Database migrations

Meiva state is SQLite: `~/.meiva/host/state/host.db` per host and
`~/.meiva/host/state/agents/<uuid>/agent.db` per agent. There is no migration
runner, no SQL migration directory, and no schema baseline file. Schema changes
live in code next to the store that owns the tables, and are applied in place
when the store opens its database.

## Mechanism

- `host.db`: `ensure_host_schema`
  (`services/agent_runner/agent_host/invocation/host_runtime/host_db/schema.py`)
  runs every `CREATE ... IF NOT EXISTS` statement, then the in-code upgrade steps
  (table rebuilds, `ADD COLUMN` guarded by a `pragma_table_info` check, renames), then
  records `HOST_SCHEMA_VERSION` in the `schema_migrations` table with
  `INSERT OR IGNORE`.
- `agent.db`: stores call `migrate_agent_db` (`base/db/sqlite/agent_migration.py`) when
  they open a connection. A read-only probe detects stale schema objects; the migration
  then runs under `BEGIN IMMEDIATE` (or a savepoint inside an open transaction) with
  `PRAGMA foreign_keys = OFF`, verifies `foreign_key_check` and `integrity_check`, and
  stamps `AGENT_HOST_SCHEMA_VERSION` in `agent_schema_migrations`. A stamped database
  returns immediately.
- Write connections come from `base/db/sqlite/write.py` (`write_transaction`): WAL,
  `synchronous=FULL`, a minimum linked SQLite version, and `BEGIN IMMEDIATE`.

## Writing a schema change in code

1. Make each step idempotent: inspect `sqlite_schema` / `pragma_table_info` first and do
   nothing when the target shape already exists. A step must be safe on a fresh database,
   a current one, and a partially upgraded one.
2. Prefer additive changes (new table, nullable or defaulted column, new index). Lossy
   changes go expand-contract: ship the code that stops using the object first, drop it in
   a later release.
3. Do the whole change in one transaction so a failure leaves the database untouched.
4. Bump the version constant only when you add a step that must be recorded.
5. Cover it in the neighbouring tests (`base/db/sqlite/tests/test_agent_migration.py`,
   `host_db/tests/test_migration.py`): build the old shape, run the step twice, assert the
   new shape.
6. Code that reads the new shape must not run against an unmigrated database. Open paths
   migrate before first use; do not add a second reader that skips the migration call.
7. Delete a step once no database in the cluster can still be in the old shape. Do not
   keep compatibility shims in the repo for a state that has already been repaired.

## One-off migrations during a maintenance window

When the user authorizes a maintenance or migration window, a one-off SQLite migration
run directly against the live databases is allowed. It needs no PR and no CI roundtrip
unless the user asks for permanent repo code. Rules for the window:

1. Stop or quiesce the writer first: the agent, or the host process when `host.db` is
   touched (`services.agent_runner.agent_host`).
2. Back up first. Use `sqlite3 <db> ".backup <dest>"` (or `VACUUM INTO`), not a file copy
   of a live WAL database. Keep the backup until the result is verified.
3. Apply everything in a single transaction (`BEGIN IMMEDIATE` ... `COMMIT`). Set
   `PRAGMA foreign_keys = OFF` before the transaction when you rebuild tables, then run
   `PRAGMA foreign_key_check` and `PRAGMA integrity_check` before committing.
4. Restart the process and confirm health (`:18281` healthz, `logs/agent-host.err.log`).
5. Roll back by restoring the backup if verification fails.

If the change must also hold for fresh databases or other hosts, add the idempotent
in-code step described above in a normal PR.
