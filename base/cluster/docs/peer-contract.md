# Token-only peer trust and host authority

`base/cluster/authority/peer_contract/` defines the decisions and durable record formats for
runner-local authority. Peer trust is the shared cluster bearer token
(`peer.cluster_token_file`, the host file `cluster-token`): the peer listener
compares it in constant time and refuses every route except `/healthz` with
`401` when it is missing or wrong. There are no operator or node signatures, no
membership document or log, and no signed placement chain.

## The agent's host: `host_node`

A host routes and writes an agent by one registry field:
`host_agent_registry.host_node` in `state/host.db`. The agent is home on the
node it names. `base/cluster/authority/hosting.py` reads and fills the column,
and `hosted_authority` in `invocation/host_local.py` is the single place a
host combines it with the agent's local authority scope: `AuthorityState.writable`
holds when `host_node` names this node and the registry runs the agent as
`active`. The commit gate and the writer fence still guard each write.

A node asked to serve an agent it does not host refuses with `not_home` and the
`host_node` its registry names, when it names one: an Agent call or message
answers HTTP 421 with `{"code":"not_home","host_node":...}`, and the operator
relay answers a wrapped 404 with `"code":"not_home"`. The caller refreshes the
peer directory once and retries; a second refusal reaches the caller.

A host's routes are `{agent, host_node}` entries in `host_agent_registry`
(`kind='route'`). The host's own configured agents carry `host_node` equal to
this node. Entries and birth reservations carry no placement chain.

## Known hosts

Known hosts are `{node} ∪ peer.endpoints` from `host.json`, read once at boot.
A peer packet or operator request names its sender; the destination applies
plain input validation that the sender is another known cluster host. There is
no membership document, log, head, key roster, revocation list or clock-skew
check. `peer.node_key_file` and `peer.node_key_home` do not exist.

## Registry documents and Agent numbering

The registry documents in `host_registry_documents` are `agent_numbering` and
`legacy_aliases`, plus the internal `registry_import` digest of the last
imported `host.json`.

`agent_numbering` is the plain object `{source_sha256, frozen_maximum, slots}`:
it records the frozen alias source digest and maximum number and binds disjoint
slots from 0 through 15. An assigned node allocates
`frozen_maximum + 1 + slot + 16 * ordinal`. The legacy Agent number table is
plain host data: a plain list of `{alias, agent}` entries, unique in both
directions, whose greatest alias must fit within `frozen_maximum`.

`base/cluster/authority/peer_contract/trust.py` holds only `PeerContractError`,
`canonical_json`, `body_digest` and `AgentNumbering`. `agent_numbers.py`
persists the namespace digest and allocated numbers.

## Host authority and history evidence

Each local `agent.db` has a `host_authority` row `(singleton, cluster_id,
agent)` that binds the database to its cluster and agent scope. There is no
status transition or placement evidence table; the registry's `host_node` and
`status` are the active/hosting fact, combined by `hosted_authority`.

An imported Agent keeps its pinned migration receipt (`migration-receipt.json`,
`migration-references.json`) and pins byte-identical. The history reader
verifies the pinned file SHA-256, the receipt `agent_uuid`, the receipt `owner`
equal to this local node, and the committed scope. A blocked-history receipt
(`blocked-history-receipt.json`) carries the same scope fields without
`origin_sha256` and is pinned by `blocked_history_receipt_sha256`. Moving an
imported Agent to another host therefore requires reissuing its receipts for the
destination host, outside the repository.

## Deploy wire

The peer deploy wire is unsigned. `ReleaseAnnouncement` carries release id,
commit, bundle SHA-256/bytes, delta fields, base release id and `source_node`.
`DeployPrepareRequest` carries `{announcement, wait, force_rebuild}`.
`DeployActionRequest` carries target, action, release, bundle kind, timeouts
and force. The host checks that the action matches and the target is this host;
bundle SHA-256 and size are checked while streaming. There are no signatures,
domain literals, deploy `cluster`, controller list, nonce cache, issued/expiry
times or clock-skew checks.

See the [host registry](../../../services/agent_runner/agent_host/lifecycle/docs/host-registry.md)
for the current host databases and startup import.
