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
