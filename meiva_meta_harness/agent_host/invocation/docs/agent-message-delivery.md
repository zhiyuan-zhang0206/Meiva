# Host-local Agent messages

A send is one direct call. Every Agent with an identity sends this way, whether it calls
through the SDK or through MCP as a claimed or Cloud Personal Agent, and so does a node
schedule. The answer is `delivered`: the message is in the target's inbox. Otherwise the call
raises and says why. Nothing is queued on the sending side and nothing is sent later. See
[what "delivered" means](../../../domain/inbox/README.md#what-delivered-means).

`AgentMessageDelivery.send` takes the source and target UUIDs, an operation key allocated
before the first attempt, the content, the
[kind](../../../domain/inbox/README.md#message-kind) (`peer` for an Agent's message,
`schedule` for a schedule's), an optional payload and an optional `delivery` choice (`steer`
or `queue`). The source needs active local authority. An omitted choice defaults to `steer`
in the target's `InboundRequest`, the single place that applies the default.

`AgentMessageDelivery.send_from_node` sends a node's own message: a message schedule or a
schedule script's `send_message`, keyed by the schedule slot and carrying
`machine-schedule:<node>`. A message schedule that fails records the error in its `last_error`.
A recurring one sends as usual at its next trigger and does not send the failed message again. A
one-shot is sent again under the same operation key until it is delivered, refused or given up
([decision](../../../../docs/decisions/agents/scheduling/2026-12-24-one-shot-fires-until-delivered.md)).
The script of an Agent's own schedule sends as that Agent, through `send` with kind `schedule`.

A target this node hosts and runs as active is written in process. For any other target the
sender asks the peer directory (`AgentLocator`), which asks every peer whether it has the Agent,
then sends one peer request and waits for its receipt within the
peer exchange's time limit. The send itself retries nothing.

A failed send raises `MessageNotDeliveredError`:

- no machine hosts the target (every peer answered and none has it);
- the sender cannot tell which machine hosts it, because a peer did not answer;
- the target's machine cannot be reached, which the error names;
- the target's machine refused the message, with the reason it gave: for example, it has the
  target and has not started it;
- the request left and no receipt came back. The message may have been delivered. Sending it
  again with the same operation key is safe, because the receiver deduplicates by sending
  principal and operation key and returns the stored receipt.

A refusal of the message itself (any refusing status but `503`) raises the subclass
`MessageRefusedError`: sending it again fails the same way.

The same key with different content, payload or effective delivery raises
`OperationKeyConflictError`.

No node keeps a signed record for another node's Agent, and no request carries one.

A peer request is an unsigned `AgentMessagePacket` naming the sending node, the
addressed node, the source Agent, the action and the body. Its wire models
live in `agent_message_wire.py`; errors use the shared `PeerErrorReply`. The peer listener
requires the cluster token; `agent_message_peer_route` refuses with `403` a
packet whose sender is not another known cluster host (`{node} ∪
peer.endpoints` from `host.json`) or that is addressed to another node. The receiver accepts the message only for an
Agent it hosts, under the
`agent:<source>` principal and its local admission. A node's own message uses
the action `inbox.accept-node`, names the target as the packet's Agent, and is
taken as `machine-schedule:<sender>`: the receiver derives the principal from
the member that sent the packet. Its acknowledgement binds
the attempt digest and the persisted operation's digest and inbox ID; the sender takes only an
acknowledgement from the node it addressed that matches both.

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
is the external spawner). The receiver serves a call as `external:mcp`, the
principal the same call has when the target is local, and the caller keeps its
interruption intent in its own `host.db`. No Agent of the calling node is borrowed
as a source. The message that an Agent is spawned with comes from its spawner,
`agent:<spawner>`, on every path. `host_admits` in `domain/inbox/host_write.py` is
the one rule for which principals a host takes input from.

This transport assumes each node has the shared cluster token and lists its
peers in `host.json` endpoints. Wire compatibility with earlier signed packets
is not kept: all nodes change over together.
