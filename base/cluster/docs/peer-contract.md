# Signed placement and host authority

`base/cluster/authority/peer_contract/` defines the decisions and durable record formats for
runner-local authority (pull request #9684). The runtime supplies parsed input,
the pinned operator key, and the latest committed membership and agent state.
`ed25519.verify_ed25519` is the production signature verifier.

## The agent's host: `host_node`

A host routes and writes an agent by one registry field:
`host_agent_registry.host_node` in `state/host.db`. The agent is home on the
node it names. `base/cluster/authority/hosting.py` reads and fills the column,
and `hosted_authority` in `invocation/host_local.py` is the single place a
host combines it with the agent's local authority row:
`AuthorityState.writable` holds when `host_node` names this node and the row is
`active`. The commit gate and the writer fence still guard each write. An agent
whose database has no `placement_link` rows is hosted, routed and written by
its registry row alone.

A node asked to serve an agent it does not host refuses with `not_home` and the
`host_node` its registry names, when it names one: an Agent call or message
answers HTTP 421 with `{"code":"not_home","host_node":...}`, and the operator
relay answers a wrapped 404 with `"code":"not_home"`. The caller refreshes the
peer directory once and retries; a second refusal reaches the caller.

The column is nullable: it was added by the expand release of
[the target process topology](../../../docs/decisions/runtime/2026-12-18-target-process-topology.md)
(section 8), and a host that rolls back inserts rows without it. Every boot
fills the rows that lack it: a configured or managed agent gets this node, a
route row gets the host of its route database's head link. Before that, the
boot refuses to start when any agent database records a placement generation
other than 0, or a route database has no placement link; the error names the
agent and the file.

The placement chain described below is legacy evidence. It is still written,
at generation 0, and no routing or write decision reads its generation. Peer
wire fields that carried a generation (`routed_generation`,
`receipt_generation`, an Agent call's `generation` and its selection's
`generation`) are optional on receipt: a receiver accepts them absent or 0 and
refuses any other value with `unsupported_generation` (HTTP 422). Senders still
send 0 so a peer of the previous release accepts the request. Later releases
stop writing and then drop the chain.

## Membership and placement

Persist the membership revision with the cluster, version, SHA-256 digest of
the canonical signed document, the current key roster and retired key bindings.
Membership begins at version 1. Each later document signs the previous
document's digest. `verify_membership` accepts the same canonical document
again or the next version linked to the committed digest. It rejects gaps,
forks and rollback. Reordering members leaves the digest unchanged.

Membership can sign an `agent_numbering` allocation for births. It binds the
full frozen alias source digest and maximum number to disjoint slots from
0 through 15. An assigned node allocates `frozen_maximum + 1 + slot + 16 * ordinal`.
Later membership may add unused slots, and must preserve the initial cut,
maximum, and all assigned slots, including those of retired members.

A public key binds one canonical node. Duplicate keys in a signed membership
document fail verification, including when a duplicate belongs to a revoked
node. Revocation, removal and key rotation retire the old binding. Later
documents can enroll a fresh key and must preserve the retirement of the old
key under every node name. An offline runner verifies each missing signed
revision in order before installing the latest roster for authorization. A
joining runner starts from version 1 or a trusted durable checkpoint with the
current roster and all retired bindings, then verifies the remaining history.

For each agent, persist the cluster and agent UUID, the head host, and the
ordered SHA-256 digests of accepted links in a `PlacementPrefix`. The empty
prefix is scoped to the cluster and agent when the database has no placement
yet. A link binds the cluster, agent, generation, previous digest, signer and
new host (encoded under the `"owner"` wire key in `meiva.placement.v1` for
backward compatibility with existing signed records). `BIRTH` is a runner
attesting its own generation zero. `ORIGIN` is the operator signing the first
placement. `HANDOFF` is the previous host granting the next generation.
`RECOVERY` is the operator granting a new placement after the previous host is
fenced.

`verify_placement_chain` checks the offered chain against the latest durable
prefix. A matching digest attests to a statement the database already accepted.
Each newly offered link requires a signature valid under current membership.
In particular, a revoked runner's signature can occur in accepted history. A
new grant signed by that runner fails even if the caller claims it was signed
before revocation. An operator can recover a chain whose durable head has since
been revoked. Keep the original accepted signed links when retaining links for
forwarding. Offered bytes for an already accepted digest do not replace them.

`activate_authority` and `observe_supersession` both run this check. A signed
fork raises `PlacementConflictError` at any height. The runtime freezes and
quarantines the agent on conflict. Placement chains are local evidence: no peer
request carries one, and no node verifies another node's chain to route a call.

## Local activation and writes

`AuthorityState` describes the persisted local row and its accepted placement.
Observing a valid extension advances the accepted prefix and sets the local
status to `relinquished`, including when the latest host is this node. The
destination can propose `active` for a valid current grant to itself.
Reactivating an already active generation is idempotent. A frozen generation
requires a newer valid grant to activate again.

Activation, supersession and freezing return an `AuthorityUpdate` for the
transaction to write. The candidate carries no write authority. The runtime
loads the latest state, checks the chain, and writes the new row and accepted
links in one agent-database transaction. The committed row is the authority,
including after a lost reply. Commit failure leaves the previous row and
prefix in force.

The inbox writer reads the committed status, and the registry's host, inside
its write transaction. The shared vocabulary is `AuthorityStatus`, with storage values
`active`, `frozen`, and `relinquished`. The database consumer parses the status
with `AuthorityStatus(raw_status)`, which rejects unknown values. `active`
permits writes, `frozen` pauses them, and `relinquished` requires a fresh
activation or routing to the current host.

## Peer transport and admission

Peer requests between nodes are not signed. The peer listener binds the private
peer network (the Tailscale overlay) and requires the cluster token as a bearer
credential on every request. The token authenticates a cluster host; it does not
say which host. Each request body names its sending node, and the receiving
route requires that node to be another active member of the committed signed
membership (`ClusterTrust.require_active`). The receiving node then checks
that its registry names it the addressed Agent's host (`host_node`), and
applies its local principal admission. The membership log stays
signed by the operator because it is the cluster's identity bootstrap: it names
the member hosts and their enrolled keys, which a shared token cannot express.

The trust boundary is the runtime path from parsing untrusted input through
these checks to the guarded local transaction. UUIDv7 validation belongs to
the agent identity boundary in `base/agents/incarnation/identity.py`.

## Complete cluster metadata reads

The host peer listener serves `POST /host-local/cluster-read` on the
configured private peer network. Requests sign the cluster, exact membership
version and digest, sender and recipient nodes, query, and a fresh nonce. Each
reply signs the complete page and binds the original request digest. The
recipient authenticates a permitted, active member before reading its local
projection. Send this traffic only over the private peer transport. The
packet signature authenticates its sender and contents.

A page has one explicit machine scope and the represented Agent scopes. Each
Agent scope carries its placement chain and generation. Verify the chain
against the committed prefix, when present, and reject earlier generations.
Rows must match an advertised scope and public identifier. Public projections
use an allowlist of fields. Schedule program text and environment bindings
remain in the host database. A paused machine can present its persisted
read-only scope through its enrolled peer. Requests are bounded at 16 KiB and
a whole signed host response is bounded at 16 MiB. An oversized response
makes the full query unavailable.

The requesting host gathers every active signed node twice under a single
membership revision. Both observations must have matching scopes, rows,
placement chains and source revisions. Before publication an authoritative
coverage check verifies the result against the full signed Agent roster and
known placements. A duplicate identity, unavailable peer, missing scope, or
changed observation makes the full query unavailable.

The requesting node records accepted membership, Agent placement heads, and
per-scope revision floors in its node database. A later proof must extend the
accepted placement across all query kinds. Revisions cannot decrease within one placement
generation, and equal revisions require identical projection content. A
verified newer generation can carry a new host's revision history.
Publication waits for the floor transaction to commit. Keep the node
database through process restarts to retain the accepted floors.

## SQLite store interfaces

The node database's `MembershipLog` pins the operator key and the canonical
digest of version 1. It appends the exact signed payload and signature under
the cluster and version and advances a separate committed head in the same
transaction. `read` replays the signed history and checks the stored
metadata and head against it. A missing tail or a head mismatch blocks
publication. The startup fence handles a restored database with a
self-consistent older log and head. The daemon reads from a fresh transaction after
commit before publishing the revision. A missing version or invalid signature
blocks advancement.

The agent database's `AgentAuthorityStore` binds one local file to the cluster
and agent UUID at schema creation. It stores each accepted placement link's
signed payload and signature and keeps one authority row pointing at the
current generation. `read` returns the prefix and decodes the status with
`AuthorityStatus`. The store binds the trusted local node from daemon
configuration. An active row grants write authority only on the node named
by its placement head. Staged and copied databases retain readable facts. Activation, supersession and freeze run on the same
connection as the authority read. Ordinary transfer freeze requires an active
source. The previous host retains the relinquished state.
The handoff transaction commits accepted links and the authority row together.

The caller obtains both write connections through
`base.db.sqlite.write.write_transaction`. Store methods take the connection
and leave commit and rollback to that factory. Appending a revision or
changing placement uses a savepoint so a caller that catches a statement
error cannot commit half of either update. The target store reads authority
on the same connection as its receipt or occurrence query. The daemon's
commit gate serializes publication of node membership and the sender's accepted
placement with receiving operations that depend on those facts. The gate
covers the target commit. Network catch-up takes place outside the gate.

Runtime membership fetch, publication, and inbox/occurrence adapters compose
these interfaces at their entry points. The
[runner Agent message adapter](../../../services/agent_runner/agent_host/invocation/docs/agent-message-delivery.md)
describes how the sender transports persisted messages and confirms delivery.

## Reading evidence and decoding peer payloads

`wire.py` decodes existing canonical signing bytes and the separate Ed25519
signature into typed membership, placement and request records. It checks
field types, signed integer ranges, the message domain and exact canonical
bytes. The decoder accepts no trust root and grants no permission. Each
consumer still applies the membership, placement or request verifier at the
trusted boundary using its committed state.

`AgentAuthorityStore.read_placement_evidence(connection)` returns the
authority state and original signed placement chain through the same SQLite
transaction. It checks the chain's scope, generations, payload digests and
final host against the committed prefix. Each link also has a digest of its
canonical payload and original signature. The store commits this digest when
accepting the link in the same transaction as the authority update and checks
it when reading the evidence. This preserves the accepted historical proof
after signer revocation. The daemon reads membership and this evidence under
its shared node gate when building a route snapshot. Routing uses the
verified placement head and current active membership.

See the [host-local handoff procedure](../../../services/agent_runner/agent_host/lifecycle/docs/host-local-handoff.md)
for the operator phases that freeze, transfer, and activate a complete agent database.
