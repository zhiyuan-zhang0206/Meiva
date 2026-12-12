# Signed placement and owner authority

`base/cluster/authority/peer_contract/` defines the data and pure decisions for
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

A public key binds one canonical node. Duplicate keys in a signed membership
document fail verification, including when a duplicate belongs to a revoked
node. Revocation, removal and key rotation retire the old binding. Later
documents can enroll a fresh key and must preserve the retirement of the old
key under every node name. An offline runner verifies each missing signed
revision in order before installing the latest roster for authorization. A
joining runner starts from version 1 or a trusted durable checkpoint with the
current roster and all retired bindings, then verifies the remaining history.

For each agent, persist the cluster and agent UUID, the head owner, and the
ordered SHA-256 digests of accepted links in a `PlacementPrefix`. The empty
prefix is scoped to the cluster and agent when the database has no placement
yet. A link binds the cluster, agent, generation, previous digest, signer and
new owner. `BIRTH` is a runner attesting its own generation zero. `ORIGIN`
is the operator signing the first placement. `HANDOFF` is the previous
owner granting the next generation. `RECOVERY` is the operator granting a new
placement after the previous owner is fenced.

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
status to `relinquished`, including when the latest owner is this node. The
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
`active`, `frozen` and `relinquished`. The database consumer parses the status
with `AuthorityStatus(raw_status)`, which rejects unknown values. `active`
permits writes, `frozen` pauses them, and `relinquished` requires a fresh
activation or routing to the current owner.

## Signed transport and origin admission

`authenticate_peer` verifies the raw body and the signed cluster, sender,
audience node, agent UUID, origin generation, action and body digest. The
receiver supplies its local audience and the action assigned to the route.
`AuthenticatedPeer` retains those facts and the membership revision used to
verify them. `authorize_agent_origin` consumes the authenticated fact and
the sender agent's latest durable placement, scoped to the same cluster. It
requires the exact signed agent and generation, the local audience, the current
membership revision, and the current owner as sender. The inbox also checks
local principal admission policy.

The trust boundary is the runtime path from parsing untrusted input through
verification to the guarded local transaction. It carries the verified action
and body into that same operation and supplies current persisted state. Python
data types help trusted code keep these roles distinct. At this stage the
module defines the pure interface. The database and transport wiring belong to
the runner transfer and inbox implementation. UUIDv7 validation belongs to
the agent identity boundary in `base/agents/incarnation/identity.py`.
