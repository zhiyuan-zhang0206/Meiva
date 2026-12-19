# Hosted checkpoint write integrity

`agent/runtime/native/sqlite_saver.py:SQLiteNativeSaver` owns the Native hosted
checkpoint persistence boundary. It commits against the agent's SQLite database
through `SQLiteCheckpointAccess`: every write borrows a write transaction, checks
the current host writer and original admission, and lets the host own
transaction boundaries. `agent/runtime/native/sqlite_checkpoint.py` owns the
codec, schema and row reads for the `native_checkpoints`,
`native_checkpoint_blobs` and `native_checkpoint_writes` tables.

The hosted graph carries the original `RuntimeIncarnation` in its checkpoint
configuration. `_check_scope` rejects a checkpoint for a different admitted
thread; `_check_writer` rejects a writer that differs from the original
admission; and the SQLite callback (`require_original_writer`) verifies that the
host still owns the turn before each durable mutation. A stale writer or
incarnation raises `StaleIncarnationError` before rows are written. Writes for
one thread are serialized by the saver's async write lock and by the host
transaction.

A checkpoint write stages its pending writes and settlement in the same SQLite
transaction. `HostNativeTurn` supplies the settlement callback: it records stop
evidence and, for the final checkpoint, commits the turn result and reply
reference in that transaction. A failed settlement rolls back all writes in the
transaction. A replay of an identical checkpoint reuses the completed
transaction; a conflicting checkpoint fails.

LangGraph can submit the root START pending writes before its asynchronous
input checkpoint writer reaches SQLite. The saver retains that early START
batch scoped to its exact thread, namespace and input checkpoint and writes it
in the transaction that creates the matching input checkpoint. Other writes
require a persisted checkpoint; a missing or conflicting checkpoint cannot
produce an orphan pending-write row.

`agent/tests/history/test_native_sqlite_saver.py` covers recovery, atomic
settlement rollback, rejected writers and early START writes.
