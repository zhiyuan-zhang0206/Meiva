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
