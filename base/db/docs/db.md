# Database access

`base/db/sqlite/` owns SQLite access.

## SQLite schemas

`base/db/sqlite/schema.py` owns the per-file SQLite schema primitive.
`SqliteSchema(version, ddl)` pairs a file's exact `PRAGMA user_version` with its complete DDL
script. `ensure_database(path, schema, ...)` creates the database and WAL sidecars owner-only
(`0600`) and installs the script with the version stamp in one transaction; the schema's
`read`, `write`, and `ensure` helpers verify the exact version on every open. `read_if_installed`
gives `None` until the installing transaction has committed. `SchemaVersionError`
derives from `BaseException` so broad `except Exception` handlers cannot swallow a schema
mismatch. Production transactions go through the schema owner's `read` and `write`
helpers. The [SQLite schema lint](../../../scripts/content_lint/docs/content_lint.md)
keeps DDL and version access at their respective owners. See
[schema transitions](../../../docs/conventions/data/schema-transitions.md).

The owner values live in `meiva_meta_harness/storage/schemas/`, one module per database file
(`host.py` owns `state/host.db` and `agent.py` owns `state/agents/<uuid>/agent.db`).
`HostLocalWrites.activate` creates the agent file and binds its authority in the same transaction.
The client tables are created for every agent. Binding and record-free singleton rows select the
client mode. DDL common to both files lives in `schemas/shared.py`. The
`turn_activity.py` owner holds local user-send evidence for attention snapshots.
A target release can create scratch files from these modules for offline migration.
