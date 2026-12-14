# Keep Node roster discovery off the owner write path

The Node gateway requests the full local roster before the CLI filters its rows.
A large migration archive made the cost of revalidating membership and opening
write transactions for every candidate visible as owner write contention and
gateway timeouts. A missing archive database also turned the whole roster into
a 503.

Use committed read snapshots for discovery and check signed local membership
once per nonempty roster. Each candidate contributes a row only when its stored
placement names the local node. An unavailable candidate leaves other results
usable. Each agent database has its own snapshot, which is sufficient for
discovery. Commands that rely on custody still resolve authority through their
single-agent admission path.

# Chat roster availability

Roster polling contended with active turns by taking the owner commit gate and
opening SQLite write transactions to inspect routing evidence. A slow peer
could exhaust the shared query slots. Chat then treated the missing directory
as loss of the open conversation and interrupted the operator's work.

Use committed read snapshots and one membership verification for each ingress
roster. Isolate host concurrency and bound the collection window. Defer a
signed multi-agent peer protocol so existing peers can continue using their
per-Agent capabilities proofs during rollout. The collection window leaves
time for one local worker observation pass across the returned remote roots.

A server that can prove revocation or changed placement can remove an entry
immediately. An unreachable peer supplies no such evidence, so Chat keeps its
last verified rows until that peer can answer again. The roster continues to
serve as a directory while each conversation operation checks its own grant.
