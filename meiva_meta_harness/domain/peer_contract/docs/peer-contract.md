# Token-only peer trust and host authority

`meiva_meta_harness/domain/peer_contract/` defines the decisions and durable record formats for
runner-local authority. Peer trust is the unified Fleet bearer token
(`<host_home>/meiva.token`, the same token used for browser login and CLI): the
peer listener
compares it in constant time and refuses every route except `/healthz` with
`401` when it is missing or wrong. There are no user or node signatures, no
membership document or log, and no signed placement chain.

## Where an agent is

A host has an agent when its `host.db` has a `host_agent_registry` row for it. No
row means the agent is not on that host; no host records where another host's
agents are. `HostLocalWrites.require_active` is the one check a host applies
before it serves or writes an agent: the row exists and its entry is active. The
commit gate still serializes each write.

A caller finds another host's agent by asking every peer now
(`fleet/user/directory.py`) and sends to the one that answers that it has it. A
host answers from its registry, for every active row, also when it could not start
that agent; the request sent there is then refused with that reason.
When every peer answered and none has it, there is no such agent. When a peer did
not answer and no other has it, the request fails and names that host. A request
for an agent a host does not have is refused like any other request it cannot
serve: an agent call and an agent message answer HTTP 503 with the reason, and the
user relay answers a wrapped 404 (`UserReply`), or a wrapped 503 for an agent it has
and did not start. The caller does not retry.

The user relay does not ask first when a peer's latest roster answer lists the
agent: it sends the call there. A wrapped 404 marked `not_hosted` says that host did
nothing, and only then does the relay ask who has the agent and send the call there.
Any other answer, an unreachable host and a timeout end the call.

## Roster answers

A Host's roster answer (`user-peer-roster`) grows with what it shows, not with its registry.
It carries its rows, their workers, every nesting the user set, and the birth edges above the
Agents those mention, as far as this Host has them. A chain that leaves the Host is finished by
the reader: it asks every peer who created the missing Agents (`user-peer-births`), one Host
further each round, and remembers the answers, since a birth never changes. Nestings do change,
so they are only taken from the latest answers. An Agent that no Host knows, when every Host
answered, is remembered as having nothing above it. The roster and its births rounds share one
read deadline; a chain not finished by then, or through a silent Host's Agent that no earlier
read asked about, ends there.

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
quiesce). No sender header exists; the body names the sender where
the route needs one.

`UserRelay.routes()` owns the user relay route table (`serve_peer_worker`
registers it on the private peer listener), including the notification
snapshot route; the relay client sends through the shared peer envelope.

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

One peer route, `/host-local/fleet-aliases`, takes one of four requests, each naming its `sender`,
and always answers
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

No host polls another. A request from a host that had not answered tells the receiver that it is
back, and the receiver then reads its peers again and claims for its waiting Agents.

## Live snapshots

A Host reads its peers in parallel when a client requests cluster state. A single
4-second deadline covers peer requests and validation. The public snapshots
report unavailable peers in `unavailable_hosts` and include rows only from the
current read. A Host serves its own directory, roster, status, balances,
activity, notifications and schedules on the private listener.

`user-peer-roster-stream` is the held form of the roster: the reply stays open and carries the
serving Host's own part, whole first and then what changed, with a ping every 10 seconds. It
ends when either side closes it, or when nothing has arrived for 25 seconds (a peer that sleeps
closes nothing); the reader then drops what it had and dials again. See the
[Fleet Host](../../../fleet/README.md#the-held-agent-list).

See the [host registry](../../../agent_host/lifecycle/docs/host-registry.md)
for the current host databases and fresh-node seeding.
