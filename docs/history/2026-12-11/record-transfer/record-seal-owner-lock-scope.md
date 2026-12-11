# Keep record projection and receipt preparation outside the owner lock

The December 11 lock watch identified active record seals as owners of agent
rows after their claimed-inbox query had returned. The sample showed a client
wait, so it could identify the critical section but could not attribute the
whole pause to one Python frame. Another sample caught a usage receipt staging
transaction blocking the heartbeat sweep.

In the record path, keep full inbox payloads and rendering out of the critical
section. Preserve matching semantics by checking the same bounded window's
membership and row versions after obtaining the owner lock. The existing
source-revision and watermark fences still determine whether a batch can
advance. If the record candidates or the inbox changed, the scanner can
resample instead of writing an outdated attribution. Batch source facts and
usage receipt inserts in PostgreSQL, avoiding both one round trip per row
and a dependence on client pipeline mode.

## Bound the inbox transfer before the lock

On company-mini the same 1,000-row inbox selection took 3.147 seconds with
message bodies and 0.097 seconds for IDs and row versions. The 2.5-second
live flush deadline also covers preparation, so moving the full result
outside the lock still permitted the live seal to time out. Keep the same
window and move only key metadata until matching identifies which bodies
to fetch. A read-only trial of the active source retrieved two bodies per
preparation and completed five trials in 0.481–2.083 seconds.
