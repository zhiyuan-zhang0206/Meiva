# SQLite writer transaction boundary

Authority checks and store mutations must share the same write lock. A deferred
transaction could start by reading old custody and then need to upgrade to a
writer after a transfer has changed it. We acquire the write lock first so a
future inbox or schedule store reads custody under the lock it will use to commit.

The database owns the lock across connections. That makes it usable for both
the daemon and offline tooling without introducing another mutex with a
different lifetime. The connection is held for one transaction and closed if
the body or commit fails. The existing provider databases and legacy receipt
spool retain their own storage owners during the platform migration.
