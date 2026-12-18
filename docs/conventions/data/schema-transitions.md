# Schema transitions

Meiva keeps the target SQLite schema in its fresh-database CREATE statements.
Runtime schema installers create tables and indexes for the current release.
Startup, health checks, and database opens do not upgrade an existing schema.

During rapid iteration, perform each schema transition as a one-off manual
migration outside the repository. Use the target release to create fresh
scratch databases and extract their schemas. Prepare a separate migration and
verify it on consistent copies of existing databases. Preserve the rows and
the constraints that the target still uses, and prove that an interruption
does not leave a partially changed database.

Schedule downtime before releasing an incompatible schema change. Stop the
database owners, back up their database files and SQLite sidecars, and complete
the migration before starting the new release. Keep the matching database and
code backups together. If the new release fails and must be rolled back, stop
the database owners and restore the pre-migration database copies before
starting the earlier release. See [disaster recovery](disaster-recovery.md).
