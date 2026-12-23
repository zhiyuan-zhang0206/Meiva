# Token-only peer trust and host authority

`meiva_meta_harness/domain/peer_contract/` defines the decisions and durable record formats for
runner-local authority. Peer trust is the unified Fleet bearer token
(`<host_home>/meiva.token`, the same token used for browser login and CLI): the
peer listener
compares it in constant time and refuses every route except `/healthz` with
`401` when it is missing or wrong. There are no user or node signatures, no
membership document or log, and no signed placement chain.

## The agent's host: `host_node`

A host routes and writes an agent by one registry field:
`host_agent_registry.host_node` in `state/host.db`. The agent is home on the
node it names. `meiva_meta_harness/agent_host/invocation/host_authority/hosting.py` reads and fills the column,
and `hosted_authority` in `invocation/host_local.py` is the single place a
host combines it with the agent's local authority scope: `AuthorityState.writable`
holds when `host_node` names this node and the registry runs the agent as
`active`. The commit gate and the writer fence still guard each write.

A node asked to serve an agent it does not host refuses with the one shared
`not_home` body `{"code":"not_home","host_node":...}`
(`meiva_meta_harness/host/net/peer_exchange.py`), with `host_node` naming the host when the
node knows it: an Agent call and an agent message answer HTTP
421; the user relay answers a wrapped 404 (`UserReply`) whose values carry the
same body. The caller refreshes the peer directory once and retries; a second refusal
reaches the caller.

## Peer HTTP wires

Every `/host-local` peer route takes its request and reply shapes
from one owner beside the route: schedules in
`host_schedules/contracts.py`, user, directory and roster in
`fleet/user/user_wire.py` (including notification snapshots), host-status in
`fleet/host_status.py`, activity in `fleet/activity.py`, agent message in
`agent_message_wire.py`, and quiesce (shared by the host and updater) in
`meiva_meta_harness/host/net/peer_exchange.py`. `meiva_meta_harness/host/net/peer_exchange.py` owns the
peer HTTP envelope: the cluster bearer header, the reply size limit, the HTTP
status error carrying its bounded body, and the shared wire models (error,
`not_home`, quiesce). No sender header exists; the body names the sender where
the route needs one.

`UserRelay.routes()` owns the user relay route table (`serve_peer_worker`
registers it on the private peer listener), including the notification
snapshot route; the relay client sends through the shared peer envelope.

A host's routes are `{agent, host_node}` entries in `host_agent_registry`
(`kind='route'`). The host's own configured agents carry `host_node` equal to
this node. Entries carry no placement chain.

## Known hosts

Known hosts are `{node} ∪ peer.endpoints` from `host.json`, read once at boot.
Agent messages, sync, schedules, status, balances and user
relays name their sending host in the request body. The destination checks that
it names another known host. There is
no membership document, log, head, key roster, revocation list or clock-skew
check. `peer.node_key_file` and `peer.node_key_home` do not exist.

## Fleet aliases

`meiva_meta_harness/domain/peer_contract/fleet_aliases.py` owns the wire models and the two rules
that decide a claim. Each host keeps its table in `host.db`
([host registry](../../../agent_host/lifecycle/docs/host-registry.md#fleet-aliases)).

One peer route, `/host-local/fleet-aliases`, takes one of four requests and always answers
`{node, settled, reserved, accepted}`:

| `kind` | The receiving host |
|---|---|
| `read` | only answers |
| `reserve` (`agent`, `alias`, `claim`) | holds the alias for the Agent under the claim token, or answers `accepted: false` when it holds the alias for another Agent or another alias for the Agent |
| `release` (`claim`) | drops what it still only reserves under the token |
| `record` (`aliases`) | keeps entries that are settled |

A claim asks every peer within the 4-second deadline, reserves on its own host and then on every
peer, and settles on its own host only while its reservation is still there. A reservation older
than 60 s on the holding host's clock may be overwritten. A claim for an Agent that already has an
alias returns that alias.

## Live snapshots

A Host reads its peers in parallel when a client requests cluster state. A single
4-second deadline covers peer requests and validation. The public snapshots
report unavailable peers in `unavailable_hosts` and include rows only from the
current read. A Host serves its own directory, roster, status, balances,
activity, notifications and schedules on the private listener.

## Host authority

Each local `agent.db` has a `host_authority` row `(singleton, cluster_id,
agent)` that binds the database to its cluster and agent scope. There is no
status transition or placement evidence table; the registry's `host_node` and
`status` are the active/hosting fact, combined by `hosted_authority`.

See the [host registry](../../../agent_host/lifecycle/docs/host-registry.md)
for the current host databases and fresh-node seeding.
