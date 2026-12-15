# Signed placement and owner authority

`base/cluster/authority/peer_contract/` defines the decisions and durable record formats for
runner-local authority (pull request #9684). The runtime supplies parsed input,
the pinned operator key, and the latest committed membership and agent state.
`ed25519.verify_ed25519` is the production signature verifier.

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

`activate_authority`, `observe_supersession` and `accept_redirect` all run
this check. A signed fork raises `PlacementConflictError` at any height.
The runtime freezes and quarantines the agent on conflict. A redirect must lead
strictly beyond the failed route and at least as far as the durable prefix.
If it extends the prefix, commit that extension and revoke any older local
write authority before routing from it.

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

The inbox writer reads the committed generation and status inside its write
transaction. The shared vocabulary is `AuthorityStatus`, with storage values
`active`, `frozen`, `relinquished`, and `directory_only`. The database consumer parses the status
with `AuthorityStatus(raw_status)`, which rejects unknown values. `active`
permits writes, `frozen` pauses them, and `relinquished` requires a fresh
activation or routing to the current host.

`directory_only` is the persisted state of a staged, inactive legacy Agent
with verified local custody and reviewed directory data. The shared authority
refuses activation, changes of placement, and ordinary handoff for that state.
Its signed origin still identifies its custodian. The placement wire has no
directory-only origin, so a missing origin remains an admission failure.

## Signed transport and origin admission

`authenticate_peer` verifies the raw body and the signed cluster, sender,
audience node, agent UUID, origin generation, action and body digest. The
receiver supplies its local audience and the action assigned to the route.
`AuthenticatedPeer` retains those facts and the membership revision used to
verify them. `authorize_agent_origin` consumes the authenticated fact and
the sender agent's latest durable placement, scoped to the same cluster. It
requires the exact signed agent and generation, the local audience, the current
membership revision, and the current host as sender. The inbox also checks
local principal admission policy.

The trust boundary is the runtime path from parsing untrusted input through
verification to the guarded local transaction. It carries the verified action
and body into that same operation and supplies current persisted state. Python
data types help trusted code keep these roles distinct. UUIDv7 validation belongs to
the agent identity boundary in `base/agents/incarnation/identity.py`.

## Complete cluster metadata reads

The owner peer listener serves `POST /owner-local/cluster-read` on the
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
remain in the owner database. A paused machine can present its persisted
read-only scope through its enrolled peer. Requests are bounded at 16 KiB and
a whole signed owner response is bounded at 16 MiB. An oversized response
makes the full query unavailable.

The requesting owner gathers every active signed node twice under a single
membership revision. Both observations must have matching scopes, rows,
placement chains and source revisions. Before publication an authoritative
coverage check verifies the result against the full signed Agent roster and
known placements. A duplicate identity, unavailable peer, missing scope, or
changed observation makes the full query unavailable.

The requesting node records accepted membership, Agent placement heads, and
per-scope revision floors in its node database. A later proof must extend the
accepted placement across all query kinds. Revisions cannot decrease within one placement
generation, and equal revisions require identical projection content. A
verified newer generation can carry a new owner's revision history.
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
source. The previous host retains the relinquished state for redirects.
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

The receiving route calls `authorize_agent_request` with its locally assigned
action and the raw request body. It decodes `proof.peer.body`, the same
immutable bytes that were verified, and uses the returned principal for local
admission. Runtime membership fetch, publication, and inbox/occurrence adapters
compose these interfaces at their entry points. The
[runner Agent message adapter](../../../services/agent_runner/agent_host/invocation/docs/agent-message-delivery.md)
describes how the sender transports persisted messages and verifies delivery.

## User-message read-state origin

G obtains the verified principal from the keyed HTTP request and requires a
human credential before signing for either local or remote delivery. Cookies
and bearer tokens stay at the HTTP boundary. G resolves the target alias to
its UUIDv7 before signing.

`UserOriginRequest` is dedicated to the three `ReadStateAction` values
`advance_seen`, `mark` and `clear`. Only active nodes named in the operator
signed membership field `user_read_state_ingress` may attest this operation.
The request binds the ingress and receiving nodes, cluster, credential
principal kind and subject, target agent UUID and route generation, action,
operation key, canonical body digest, and membership version and digest.
The principal is the existing `cluster:administrator` identity obtained
from G's human credential check. Transport membership by itself confers no
user read-state grant.

G uses `canonical_read_state_body` to generate the signed bytes. The body
contains the action and, for `advance_seen`, a strict integer `up_to_id`,
or for `clear`, a `ConfirmedSeq` decimal string `observed_revision`. Both
values range from 1 to 2^63−1. A zero cursor can describe empty local state.
`mark` carries only the action. The receiver supplies its local identity,
target UUID and the action in the bound handler. `verify_user_origin` returns
`AuthorizedUserOrigin` with `request`, `principal` and the exact verified
`body`. B decodes that body and checks the committed local active owner and
exact routed generation inside its write transaction. It also checks the
principal's local admission before reading a receipt or applying the change.

A redirect keeps the signed principal, action, operation key and body.
The ingress re-signs for the new recipient, generation and current membership
revision. The verification uses the receiving node's committed membership
under the node commit gate. A different revision requires the ingress to
sign again. HTTP and B schedule/install entry points compose this contract
with the existing write factory.

## Publication read-state effect acknowledgement

The owner signs a `PublicationReadAck` after its read-state transaction commits,
using the result bytes from that operation's durable receipt. This response
binds the cluster, the owner and ingress nodes, target UUID and accepted
generation, the dispatch attempt digest and the result digest. The attempt
digest covers the canonical `UserOriginRequest` payload followed by its
64-byte signature. It binds the exact signed request, including the
principal, operation key, action, and body digest. A redirect creates a
different attempt digest for the same business command.

The ingress uses `decode_publication_read_ack` to read the signed envelope.
While holding the node gate, it verifies the original result bytes and the
owner's signature against currently committed membership and the pending
attempt in its node outbox. Only that attempt can settle the pending row in
the same transaction. The ingress keeps the enqueue deduplication record for
completed commands. A valid ACK attests the owner's committed result for that
attempt, including a no-op recorded by the owner. The writer owns the commit
and the receipt, and the verifier authenticates the attestation.

## Publication feed read authorization

`PublicationFeedGrant` lets the operator authorize an ingress node for the
single `publication.feed.read` action. The grant binds the cluster and the
version and digest of committed membership. The operator key from that trust
snapshot verifies the grant, and the current active member key verifies the
ingress request. Advancing membership invalidates previous grants. The
operator can issue grants for the new revision to the ingress nodes that
retain access. This preserves the pinned genesis and every original signed
membership document.

After checking the human credential and the target's feed access policy, the
ingress signs the target UUID, routed owner and generation, principal and
canonical query digest against the grant's scope. The query has four explicit
fields. `after_id` is a nonnegative signed int64 and `limit` is 1 through 200,
matching the existing feed. `pending` and `newest` are booleans. The verifier
returns the typed query that the owner uses for the snapshot read.

The verifier requires the ingress node identity from the independently
authenticated connection and checks it against the signed ingress. The
owner responds over that same authenticated channel. Transport without peer
identity can exercise this contract through trusted in-process calls or
isolated fixtures. The owner adapter verifies the proof under its node gate,
checks the owner and exact routed generation in the agent database, and
reads the page, its cursor and body references in one read-only snapshot.
Publication feed grants give only read access. Read-state write proofs are a
separate contract.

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

See the [owner-local handoff procedure](../../../services/agent_runner/agent_host/lifecycle/docs/owner-local-handoff.md)
for the operator phases that freeze, transfer, and activate a complete agent database.
