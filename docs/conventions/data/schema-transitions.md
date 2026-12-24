# Schema transitions

Each SQLite database file has one schema owner: a
`SqliteSchema(version, ddl, migrations)` value holding that file's exact
`PRAGMA user_version`, its complete DDL script and the steps from earlier
shipped versions. `ddl` is the single source of truth for the file's tables and indexes;
feature modules contain queries, not DDL. The shared primitive lives in
`base/db/sqlite/schema.py`; owner values live one per file in
`meiva_meta_harness/storage/schemas/`, with shared fragments in `schemas/shared.py`. The SQLite schema lint checks
production Python for DDL outside that directory and version statements outside
the primitive.

`ensure_database(path, schema, ...)` is the only way a database file is
created. It creates the file and its WAL sidecars owner-only (`0600`) and, in
one transaction, either verifies the exact version or installs the DDL and sets
`PRAGMA user_version`. An existing file whose version differs from its owner's
version and has no declared path to it, including an old non-empty file at version 0, raises
`SchemaVersionError` without modifying the file. `SchemaVersionError` derives
from `BaseException`, so broad `except Exception` handlers around database
work cannot turn a mismatched schema into a degraded result.

Owner-bound `schema.read(path)`, `schema.write(path)`, and `schema.ensure(path)`
verify the exact version on every open. A missing file is an error until its
lifecycle owner calls `ensure`. The file exists before its schema is committed, at
version 0 and without tables. A reader that may meet a database while another process or
thread creates it, or after the creator was killed there, uses `read_if_installed`, which
gives `None` for a missing file and for this state and still refuses every other version.
`read` and `write` never install, upgrade or
repair the schema. `ensure` and `migrate_existing` run the owner's declared
steps and stamp the new version in one transaction. A starting Host migrates
`state/host.db` before its first read, and each existing `agent.db` when it
opens that Agent. An `agent.db` that has no path to this release, or whose step fails, leaves out
that Agent alone: it is not started, takes and sends no message, its file stays as it is, and
`/healthz` and the rollout say why. When this happens to every Agent that has a database, the update
that installed the release fails; the Host still serves. There are no compatibility readers or `IF NOT EXISTS` shims.

The host initializes `state/agents/<uuid>/agent.db` with `AGENT_DB` at agent activation. The
schema and version commit together. Provisioning treats an existing version-checked file as
initialized. An `agent.db` that a killed Host left without a committed schema holds nothing: the
next start deletes it with a warning and activation creates it again.

The host initializes `turn-activity.sqlite3` at activity startup and
`state/runtime-overrides.sqlite3` and `state/runtime-changes.sqlite3` when it constructs `RuntimeStore`. `state/shells.sqlite3` and the
store of user sends belong to side services: the Host serves while one cannot be opened, and tries
it again. The persistent browser
session store initializes its configured file (by default
`state/node-browser-sessions.sqlite3`).
The Meiva Harness process initializes `state/agents/<uuid>/meiva_harness.db` and
`model_calls.db` beside it before accepting its first command. The host verifies the schema version when
reading checkpoints, consumed inputs or model calls and opens the record read-only.

To add or change a table, edit that database file's owner `ddl` and increment
`version` in the same change. Once a version has shipped, do not re-edit its
DDL; correct forward by bumping `version`, changing the owner and adding a step
`(from, to, function)` to its `migrations`. Fresh files receive the current
version directly. A file with no path to the current version fails fast. A step
that finds data it cannot carry over raises, so nothing is stamped or dropped.

Test a version change by starting a real Host process on databases of the
previous version that hold data, and compare the migrated schema with a fresh
one.

Schedule downtime before releasing an incompatible schema change. Stop the
database owners and back up their database files and SQLite sidecars before
starting the new release. Keep the matching database and
code backups together. If the new release fails and must be rolled back, stop
the database owners and restore the pre-migration database copies before
starting the earlier release. See [disaster recovery](disaster-recovery.md).
