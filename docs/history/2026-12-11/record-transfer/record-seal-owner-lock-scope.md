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
