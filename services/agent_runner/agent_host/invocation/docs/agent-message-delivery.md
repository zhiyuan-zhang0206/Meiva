# Owner-local Agent messages

An authenticated local caller provides its Agent UUIDv7, the target Agent UUIDv7,
and an operation key allocated before the first send. The daemon calls
`AgentMessageDelivery.enqueue` for that source. It commits a row in the source
Agent's `agent.db` while the source has active local authority. The operation
key is scoped to the source's outbox. Reuse with the same target, kind, content
and payload returns the existing entry and any committed receipt. Reuse with
different data raises a conflict. A queued result means sender custody, and a
receipt means owner acceptance. The sender needs no live connection or known
target placement to queue.

The daemon wakes a source's outbox after it commits a pending delivery. A
dispatch takes a bounded batch from durable storage. Pending rows get an
initial dispatch on startup and retry at the configured interval when a
delivery is unsettled. A shared repair sweep visits up to 16 Agents per
second to catch work without a local wake signal.
Each send uses the latest committed target route and sender generation, and
carries the original signed sender placement chain. The receiver first
authenticates the request as a node, verifies the offered origin placement
against its own prefix, and persists any extension. The inbox writer checks the
current sender proof, local recipient authority, and principal admission. The
recipient signs its reply after the writer's SQLite transaction commits. The
sender accepts only a signed reply from the addressed node. An acknowledgement
binds the full signed attempt and the persisted operation's digest, inbox ID
and acceptance generation. The sender checks its current placements again in
the settlement transaction. It retains the operation key and receipt after
settlement.

Same-node delivery calls the same receipt boundary in process. Exchanging
nodes mount `agent_message_peer_route(delivery)` on the private peer HTTP
listener at `AGENT_MESSAGE_PEER_PATH`, using
`MAX_AGENT_MESSAGE_PACKET_BYTES` as the transport's body limit. Use
`AgentMessagePeerExchange(client, endpoint_for)` for configured peer
endpoints and a bounded HTTP timeout. The deployment supplies transport
privacy through its private encrypted network or HTTPS. The per-request
signature authenticates the sending node and application action, including in
an isolated loopback preview.

An addressed node with a newer target placement can return a signed redirect
that binds the failed attempt and the exact signed placement proofs. The
sender checks that the chain extends past that route and agrees with its latest
committed prefix. The next dispatch uses the newer placement. A missing route,
interrupted connection, malformed or untrusted response, or a frozen owner
leaves the entry pending. Retrying the same operation after a lost reply
returns the stored inbox receipt. A verified transfer copies that receipt and
the source's pending outbox with the Agent database. The new source owner
signs inherited requests at its own generation and preserves the original
Agent principal and operation key.

This transport assumes each node has the operator-pinned membership log and
an initial committed target route. Membership revisions and target
announcements when the old owner is offline are supplied by node
configuration or the membership and placement distribution path.
