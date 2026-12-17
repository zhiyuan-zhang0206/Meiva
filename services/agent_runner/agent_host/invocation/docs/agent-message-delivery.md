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
Each send finds the target's host first. A target with an active placement in
this node's Agent database is delivered in process. For any other target the
sender asks the peer directory (`AgentLocator`), which asks every peer which
Agents it hosts and remembers the answers. No node keeps a signed placement for
another node's Agent, and no request carries one.

A peer request is an unsigned `AgentMessagePacket` naming the sending node, the
addressed node, the source Agent, the action and the body. The peer listener
requires the cluster token; `agent_message_peer_route` refuses with `403` a
packet whose sender is not another active member of the committed membership or
that is addressed to another node. The receiver accepts the message only for an
Agent it hosts at the generation the sender routed to, under the
`agent:<source>` principal and its local admission. Its acknowledgement binds
the attempt digest and the persisted operation's digest, inbox ID and
acceptance generation; the sender settles only an acknowledgement from the node
it addressed, in a transaction that still holds the source's local authority. It
retains the operation key and receipt after settlement.

Same-node delivery calls the same receipt boundary in process. Exchanging
nodes mount `agent_message_peer_route(delivery)` on the private peer HTTP
listener at `AGENT_MESSAGE_PEER_PATH`, using
`MAX_AGENT_MESSAGE_PACKET_BYTES` as the transport's body limit. Use
`AgentMessagePeerExchange(client, endpoint_for, bearer_token=...)` for
configured peer endpoints and a bounded HTTP timeout. The deployment supplies
transport privacy through its private encrypted network (the Tailscale overlay).
The same route carries SDK Agent calls, cross-host spawn and machine schedule
wakes, with the same admission.

A missing host, an interrupted connection, a refusal, a malformed response, or a
frozen owner leaves the entry pending, and the sender forgets the directory
entry for that target so the next dispatch looks it up again. Retrying the same
operation after a lost reply returns the stored inbox receipt, including after
the target moved to another node with its Agent database.

This transport assumes each node has the operator-pinned membership log and the
shared cluster token. Wire compatibility with the earlier signed packets is not
kept: all nodes change over together.
