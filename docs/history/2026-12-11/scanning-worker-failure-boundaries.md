# Keep independently retryable records from stopping a scan

An unreadable checkpoint made the usage worker exit. It shared the agent host's
task group, so the host exited with it. Each replacement answered a health probe
and reset its restart count before scanning back into the same checkpoint.

Two changes break that cycle. The supervisor keeps the restart count until the
replacement has run long enough to demonstrate recovery. Durable scans log an
item failure and leave its completion state available for retry. An agent's
publication queue keeps its ordering, so an unsettled effect defers the rest of
that agent's queue while other agents can progress.

We considered persisting each scan cursor. Once an item can fail without taking
the process down, the existing cursor can advance and wrap back for a retry.
Persisting the cursor would add a recovery state without addressing the bad
item. Where the operation already has a durable lease or receipt, the scan
continues to rely on it for retry and deduplication. The shared item guard lives
below daemon orchestration so the gateway and resident services can use the
same boundary.

## Bounded queues after review

Review found that per-item isolation alone still let a full page of permanent
failures starve the rest of an unordered queue. Notification delivery, record
refresh, shell retention, and upload staging now advance an in-memory keyset
cursor to a fixed high-water mark and then wrap. The queue's existing durable
pending state still controls retries. Record refresh intents record their
enqueue timestamp so operators can distinguish a temporary retry from work
that has accumulated behind a persistent fault.

Review also found that fan-out can wrap infrastructure failures in exception
groups. The scan boundary inspects the group and hands it intact to the round
owner when any child is an infrastructure error. Foreground record recovery
retains best-effort behavior around the turn, while background recovery can
defer the scan on the same connection failure.
