# PgBouncer configuration activation

[Issue #9642](https://github.com/zhiyuan-zhang0206/Meiva/issues/9642)
found orphaned transactions retaining backend locks and xmin after a runner
stopped responding. The first proposed configuration change would have asked the
old pool to shut down before it applied the new idle-transaction timeout. The
isolated reproduction kept the old pool alive and refusing new connections after
the five-second wait, with the orphaned transaction still attached.

The release uses an acknowledged RELOAD for supported settings and retains a
fresh process for listener changes and credential revocation. Planned replacement
uses PgBouncer's reversible pause to prevent new backend assignments between the
idle check and shutdown. The old file stays in place until the old process exits.
The retained-root release path gets an explicit live activation because a healthy
ordinary restart can skip database preparation.

## Follow-up from native review

PgBouncer resumed on CancelRequest while psycopg kept waiting for the original
PAUSE response, retaining the convergence lock. The corrected wait closes the
dedicated query connection before it asks a second console session to resume.

A failed replacement can leave the endpoint unserved after the old process
exits. Convergence can relaunch the previous INI once after checking process
absence and old binds. Credential changes leave recovery under operator control
because restoring an old configuration could undo revocation.

## Bound unfinished PostgreSQL protocol exchanges

[Issue #9670](https://github.com/zhiyuan-zhang0206/Meiva/issues/9670) recorded
PgBouncer backends waiting in `active / ClientRead` while their linked
agent-host sockets remained established. The recurring usage recovery query
held an AccessShareLock on `runtime_source_facts`. Terminating its backend
released that lock and the worker reported a connection error. The same query
stalled again after the worker reconnected. This identified the affected
worker and left the original cause of the missing protocol progress open.

A wire regression forwards Execute and withholds Sync in an isolated
PgBouncer session. It waits until Postgres reports ClientRead before cancelling
the query. The old driver path waited past the cancellation guard. The new
path discards the socket before any rollback and the single-slot pool lends a
new connection. The client deadline also bounds an operation that never has
a caller timeout, as in the usage recovery worker. The 65-second client
limit gives the one-minute PostgreSQL statement timer five seconds to unwind.
Both sync and async no-caller-deadline probes confirmed the socket cut, backend
exit and a successful fresh borrow.

psycopg tries CancelRequest and then waits again for the same operation.
A backend reading the next protocol message can ignore that request. The
pooled wait instead unregisters its fd watchers and shuts down the socket
before libpq finishes it. Interrupted pipeline scopes also skip wire cleanup
when their queues are empty because the normal exit still sends Sync.
The deadline signal crosses the wait as a separate
exception because psycopg treats an `OSError` (including `TimeoutError`)
as a socket error. Pipeline exit also drains libpq's output before waiting
only for input because a final nonblocking flush can leave Sync buffered.
A second lab regression generates socket backpressure with a 4 MB Bind
parameter and a 4 KiB send buffer. The previous implementation reproduced
`active / ClientRead` for over two minutes until the isolated backend was
terminated. The same query completed with the output drain in place. Removing only
that drain made the regression time out at five seconds. The
production snapshots do not identify where the original exchange stopped.

Lab runs with PostgreSQL 17.11 and PgBouncer 1.25.2 each reclaimed the
backend with a two-second transaction limit while Sync was withheld. We
selected PgBouncer for the server-side limit because it owns the attached
client and backend pair and can apply the change by reload. Ten minutes
leaves room above the existing one-minute statement and five-minute idle
ceilings. Targeted production sampling observed a legitimate open transaction
at 123 seconds. The sampling covered visible in-flight transactions and
lockwatch captures, with no full distribution of completed transactions.

The supported measurement after rollout is the existing half-open backend
monitor plus the pooler's transaction-timeout disconnects. A client deadline
can end a wait for a commit acknowledgement after the server committed, so the
connection cannot determine whether the write took effect.
