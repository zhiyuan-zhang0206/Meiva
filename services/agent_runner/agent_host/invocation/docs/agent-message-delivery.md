# Host-local Agent messages

An authenticated local caller provides its Agent UUIDv7, the target Agent UUIDv7,
and an operation key allocated before the first send. The daemon calls
`AgentMessageDelivery.enqueue` for that source. It commits a row in the source
Agent's `agent.db` while the source has active local authority. The operation
key is scoped to the source's outbox. Reuse with the same target, kind, content
and payload returns the existing entry and any committed receipt. Reuse with
different data raises a conflict. A queued result means sender custody, and a
receipt means host acceptance. The sender needs no live connection or known
target placement to queue.

The node has an outbox of its own, in `host.db` (`NODE_OUTBOX`). A node schedule
(a message schedule or a schedule script's `send_message`) queues there through
`AgentMessageDelivery.enqueue_from_node`, keyed by the schedule slot, and it
delivers exactly like an Agent's outbox to a local or a remote target. Its
messages carry `machine-schedule:<node>`. `meiva schedules ls` and the
schedules page list what each outbox has not delivered yet, by target
(`AgentMessageDelivery.pending`): the node outbox as an issue of the machine
scope, and each local Agent's outbox (its schedules' messages and its own
sends) as an issue of that Agent's scope. A message that never arrives is
visible, not a silent stall.

Each outbox row records when the message entered the outbox (`enqueued_at`, set
by the first enqueue; a repeated enqueue of the same operation key keeps it) and
when the target's host acknowledged it (`delivered_at`, set in the transaction
that records the receipt and `inbox_id`), both by the sending host's SQLite
clock. The age of the oldest undelivered message is `now - enqueued_at` over
the rows whose `inbox_id` is NULL. An outbox created before the two columns
gains them in place; its older rows keep NULL there, meaning unknown.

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

A target no host reports may be an external agent (an external MCP identity in
`host.db`'s `external_agents`): the message goes to its `external_agent_inbox`
through the external MCP bridge (`ExternalInboxRoute`, bound once the bridge
exists), and the outbox row settles with that inbox id. The SDK sends to an
external agent's number through the bridge directly. A target that is neither is
dead-lettered once every peer answered the directory and none hosts it: the row
moves to `agent_message_dead_letter` with its reason, is never retried, and stays
listed as an issue until an operator deletes the row. While a peer does not
answer, the outbox keeps retrying, since that peer may host the target.

A peer request is an unsigned `AgentMessagePacket` naming the sending node, the
addressed node, the source Agent, the action and the body. The peer listener
requires the cluster token; `agent_message_peer_route` refuses with `403` a
packet whose sender is not another active member of the committed membership or
that is addressed to another node. The receiver accepts the message only for an
Agent it hosts at the generation the sender routed to, under the
`agent:<source>` principal and its local admission. A node's own message uses
the action `inbox.accept-node`, names the target as the packet's Agent, and is
accepted as `machine-schedule:<sender>`: the receiver derives the principal from
the member that sent the packet. Its acknowledgement binds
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
The same route carries SDK Agent calls, cross-host spawn and node schedule
messages, with the same admission. A call or spawn by the node itself, for an
external MCP client rather than one of its Agents, uses `agent.sdk.call-node`
(the packet's Agent is the target) or `agent.sdk.spawn-node` (the packet's Agent
is the external spawner). The receiver serves it as `external:mcp`, the
principal the same call has when the target is local, and the caller keeps its
interruption intent in its own `host.db`. No Agent of the calling node is borrowed
as a source.

A missing host, an interrupted connection, a refusal, a malformed response, or a
frozen host leaves the entry pending, and the sender forgets the directory
entry for that target so the next dispatch looks it up again. Retrying the same
operation after a lost reply returns the stored inbox receipt, including after
the target moved to another node with its Agent database.

This transport assumes each node has the operator-pinned membership log and the
shared cluster token. Wire compatibility with the earlier signed packets is not
kept: all nodes change over together.
