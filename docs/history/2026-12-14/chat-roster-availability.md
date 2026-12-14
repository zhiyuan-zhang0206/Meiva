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
