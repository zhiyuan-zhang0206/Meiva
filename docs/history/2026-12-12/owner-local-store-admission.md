# Owner-local store admission

A copied database can still describe an active owner. The writer compares the
committed placement head with the daemon's configured node before reading a
receipt or occurrence. A relinquished source retains its route response.
A lost reply is recovered by retrying the same signed operation and receiving
its committed receipt.

The node membership log and agent database commit separately. One daemon
serializes membership changes, accepted placement changes and the writes that
depend on them. Reading the committed membership log under that gate also
recovers the effective membership after a restart. The gate is held through
the target commit. The SQLite transaction acquires the per-file write lock
before reading the committed owner row. Wake runs after the inbox commit.

Review found that a second writer handle could commit a revocation under a
different lock while a target transaction still used the old membership.
Writer handles now share the node dependencies and explicit gate. The daemon
installation owns one such context under its existing per-home instance lock.
Each node database and agent state directory belong to that lock's home. Other
processes submit mutations through the daemon.
