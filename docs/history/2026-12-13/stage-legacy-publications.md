# Stage publication history and read state together

The offline publication stage uses the runtime's writer factory, publication
ledger and read-state store. Exact legacy publication IDs keep a saved seen
cursor meaningful across an import. An omitted seen row starts at zero. A
publication ID that has exhausted the allocation range is a valid historical
fact and blocks a writable migration.

An agent database is the atomic boundary. A stale seen cursor or a failed
publication insert must unwind the same writer-factory transaction, including
all earlier rows. A run can finish one agent and stop before finishing the
next. The staging scope pins the source and target node before the first
database is opened. A rerun can verify previously committed agents again and
finish the remaining ones. A receipt is published only after reopening and
reconciling every ledger and cursor.

The stage creates inactive authorities. Its receipt proves that the
publication and read-state slice was copied and reconciled. Full cutover
still depends on provider records, native state, placement and other state
owned by their respective migration paths.
