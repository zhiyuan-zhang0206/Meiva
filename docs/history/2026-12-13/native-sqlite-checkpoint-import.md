# Stage native checkpoints in the owner database

The first native SQLite slice consumes a complete frozen thread in the
migration caller's owner transaction. Preserve the three upstream row sets
and their source keys, JSON text, and bytes. Cold reads can therefore validate
the same values and replay the same ordered writes without converting a
checkpoint into an unrelated snapshot. Exact replay is safe and conflicting
material leaves the existing owner state untouched.

The adapter uses the pinned saver codecs, the upstream parent walk, and the
existing message reducer. It only takes an existing connection, so the
migration caller can roll back native and platform state together. Its private
tables supply a cold reader before the live checkpoint writer moves.

A compact marker alone cannot prove a truncated chain is independently
recoverable. The importer requires every non-null parent to be present in
the same thread and namespace, and every pending write to have its source
checkpoint. Frozen cuts with unproven truncation or decode dependencies are
rejected at their source keys and stay available for migration reconciliation.

Each imported ID must independently cold-read. A newer snapshot can hide a
broken ancestor when checking only the branch head. Import verifies the rows
parent-first and reuses the checked message prefix at forks. Pending writes
advance the prefix for children only, in the same replay order as cold reads.

A failed savepoint release is itself an import failure. If a rollback and
release cannot both be confirmed, closing the connection aborts the owner
transaction and prevents the caller from committing an uncertain import.
