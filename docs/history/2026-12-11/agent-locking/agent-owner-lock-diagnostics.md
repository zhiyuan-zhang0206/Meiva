# Agent owner lock diagnostics

The December 11 lock watch captured a live agent-host transaction that still
held the owner row when sampled at a transaction age of 7.1 seconds. Its last
statement took the shared lock on the open harness epoch. Several runtime write
paths issue that statement. The pooled backend PID and parameterized SQL alone
did not identify the caller or the agent.

Use the transaction-local PostgreSQL application name for attribution. The
existing lock watch can read it from an observer connection even when the
service producing logs or traces is delayed. Keep the process and code version
prefix so operators can still identify the running service. The suffix contains
only the agent ID and a function name.

Admission already compares the sampled provider epoch and record binding with
the database under the runtime lock. Validate the local marker and provider
file snapshot before that lock. This keeps filesystem latency out of the
database critical section while retaining the placement and binding checks.

A follow-up audit found two other agent-host paths with local work under the
owner lock. Release can fence the sampled shell range while the scheduler
holds the agent drained. The fence is idempotent and cannot touch later shell
IDs. Release validates the snapshot before committing settlement.

External preparation samples the specific current state, attempt records and
historical state needed by the operation before opening the owner transaction.
This preserves transactional input confirmation and PostgreSQL precedence over
legacy journal records. Existing pre-expansion journal writes keep their
atomic-file and replay semantics.

Review reproduced two stale filesystem snapshots. A provider could truncate
its record after off-transaction verification, and two offline importers
could both see an absent local journal before either acquired the owner row.
The locked transaction now checks file metadata where it commits the
provider binding or consumes a local journal value. File contents and the
provider tail digest are still read outside the lock. A changed provider
record retries admission preflight, and a changed journal rejects the stale
operation. The writer census recognizes the original version prefix when an
owner-lock label is present, and the label uses only the remaining bytes.

The second review held a PostgreSQL lock on the audit table and truncated
the provider record while admission was waiting to insert its audit row.
A check at the end of the binding write was too early. Run the final stat
after the stream and audit writes, as the last action before commit. The
check remains best effort for a provider that writes independently of this
transaction. Compare device, inode, size and mtime. On macOS an xattr write
changes ctime even while the record contents and mtime stay the same.

## Isolate heartbeat liveness updates from busy agent owners

The December 11 lock watch observed heartbeat retaining agent owner locks as
it waited on another agent's row. Normal inbox and timeline transactions waited
behind that sweep even though they belonged to different agents. The sweep
now skips busy rows. Liveness is a periodically reconciled observation, so the
next pass can apply a skipped transition from the latest machine probe. A probe
that confirms an unchanged state only needs to update the machine observation.

An inbound claim handles PostgreSQL lock timeouts by retrying the rolled-back
transaction. The short, bounded backoff lets a transient owner conflict resolve
during the same turn and preserves existing fault handling for sustained
contention.
