# Completing owner-guarded reservations in one database request

An office runner's reservation held the owner row while PostgreSQL waited
for the next command. The pool had zero waiting clients. The runner had
1,331 bytes unacknowledged and the gateway had 729 bytes on the same TCP
connection, with empty receive queues. A Tailscale ping timed out over its
active relay path. The later task dump caught the same reservation path
waiting on the claim-and-COMMIT request. The second client exchange could extend the database lock even for a
small request.

A simple-protocol query sends the lock, guarded reservation and commit
together. The lock and queue write remain separate PostgreSQL statements.
Under READ COMMITTED, the write uses a fresh snapshot after the owner row is
locked. This matters when a preceding owner transaction changes the active
epoch route or commits a control barrier. The server tests the same owner
identity, generation, write lease, activation version, machine, harness and
epoch/session route before claiming.

Completion stamps use the same request shape. The reply preview, fatal
marker reset and retryable-breaker reset share one UPDATE. During testing,
skipping a busy owner was sufficient to leave the previous fatal state after a
successful turn. The completion waits for its owner and route locks and applies
the state change in the same request. The transcript and inbox settlement
have their own writers.

The record seal, preparation store, publication reconciliation, input
acceptance and usage staging still span SQL exchanges under the owner lock.
Those paths use intermediate database results to decide what to mutate.
Moving their exchanges server-side needs their own mutation contracts or
snapshot validation, alongside their existing replay and recovery tests.
