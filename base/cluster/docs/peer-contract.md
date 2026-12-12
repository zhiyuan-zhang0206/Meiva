# Peer contract: signed placement and owner authority

`base/cluster/authority/peer_contract/` is the pure data and decision contract of the runner-local-authority
design (pull request #9684, `docs/future/runner-local-authority.md` on its branch). It holds no
database, network or key material. Callers pass verified keys in and persist what it returns.

## Three kinds of evidence, never interchangeable

| Evidence | Type | What it proves | What it does not prove |
| --- | --- | --- | --- |
| Transport sender | `AuthenticatedPeer` (`authenticate_peer`) | A request body for this audience node was signed by an enrolled, unrevoked node of this cluster | Any ownership of any agent |
| Signed placement chain | `VerifiedPlacement` (`verify_placement_chain`) | Every link verifies from a birth or operator-signed origin: cluster, agent, generation, previous digest, signer | That this machine activated it |
| Activated owner | `ActivatedAuthority` | This runner durably activated generation `g` with status `ACTIVE`, `FROZEN` or `RELINQUISHED` | Nothing beyond the local row |

`AuthenticatedPeer`, `VerifiedPlacement`, `ClusterTrust` and `AuthorizedOrigin` can only be minted by
their verifier. A request's `routed_generation`, a redirect hint or a directory entry is a claim: no
function here accepts one as authority. `activate_authority` and `observe_supersession` take a
`VerifiedPlacement` only.

## Trusted higher generation is not activation

`observe_supersession` turns a verified grant to another node into `RELINQUISHED` for the old owner.
`activate_authority` turns a verified grant to this node into `ACTIVE` once the target committed the
grant; it never unfreezes or reactivates. A bare higher generation in a request therefore has no path
to stop an owner: the writer rejects it or answers a re-route, and only a chain verified by
`verify_placement_chain` can change the row. Two verified chains that differ at one generation reconcile as
`CONFLICT`: `PlacementConflictError`, then `freeze_authority` and quarantine.

## Persistence

One `owner_authority` row per agent, in that agent's database, holds `ActivatedAuthority`; the verified
links sit beside it. The runtime shell reads the row, calls one pure transition and writes the new row
and links in a single agent-database transaction. The inbox writer reads the same row inside its write
transaction for generation and status. Principal authorization is a separate local admission fact and is
not derived from placement; this module only supplies `AuthorizedOrigin` (an agent sender that is the
verified owner node at its latest generation) as the signed part of that check.

## Not in this contract

Take-over ACK journal steps, the outbox, schedule occurrence admission, transfer drains and the
SQLite tables are runtime work in `ops/agent_transfer`. Agent identity validation (UUIDv7) belongs to
`base/agents/incarnation/identity.py`. Revocation applies to the head owner and to transport senders;
links already verified stay part of the chain.

## Vocabulary

Placement link kinds (`LinkKind`): `BIRTH` is the owning runner attesting a new agent (signer is the
owner, generation 0). `ORIGIN` is the operator signing an imported agent's first placement. `HANDOFF` is
the previous owner granting the next generation. `RECOVERY` is the operator signing a manual placement
after the last owner is fenced. Generation `g` is the link at index `g`; a chain must start with `BIRTH`
or `ORIGIN`.

`Reconciliation` compares two verified chains: `NEWER` extends the known chain, `STALE` is a prefix of
it, `SAME` is identical and `CONFLICT` differs at some generation. A conflict means two owner claims:
quarantine the agent everywhere it is observed (`PlacementConflictError`, then `freeze_authority`).

`AuthorityStatus`: `ACTIVE` is the only writable state. `FROZEN` is a source persisting its freeze before
draining, or a quarantine. `RELINQUISHED` is a source that saw a verified grant to another node; it
answers only a redirect.

`verify_membership` takes the signature verifier as an argument: the strict modules hold no crypto
dependency, and `ed25519.verify_ed25519` is the production verifier. A membership version below the one
held is refused so an old document cannot undo a revocation. `StaleOriginError` is an agent sender below
its latest verified generation; `UnprovenOriginError` is one claiming a generation no verified chain
reaches. `StaleRedirectError` is a redirect that does not reach strictly above the route it answers.
