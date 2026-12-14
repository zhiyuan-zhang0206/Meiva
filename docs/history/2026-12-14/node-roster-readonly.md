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
