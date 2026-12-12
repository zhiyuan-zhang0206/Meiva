# Owner-local agent host

The standalone Claude Code host starts from explicit node configuration and
takes the same per-home `run/agent_host.lock` as the existing agent host. It
uses the node's signed membership log and each local Agent's SQLite authority.
It opens its own listeners without starting the legacy gateway, PostgreSQL,
or Redis. Use Python 3.12 with the [SQLite writer](../../../../../base/db/sqlite/write.py)'s
minimum linked SQLite version.

## Startup configuration

Create an explicit node home, separate workspace and Claude config directories,
and a private local operator token file inside the home. Generate the token
from at least 32 random bytes. Restrict its mode to `0600`. Use a Claude config
directory provisioned for this node and the intended workspace. Fresh Agents
start new Claude sessions.

Configure the node in `<node-home>/node.json`. The following fields are the minimal
shape for a fresh single-node Agent. Replace every placeholder with evidence or
paths for the node being enrolled.

```json
{
  "node": "preview-a",
  "cluster": "preview-cluster",
  "operator_key": "<32-byte operator public key as lowercase hex>",
  "genesis_digest": "<SHA-256 of the signed genesis payload as lowercase hex>",
  "membership": [
    {"payload": "<canonical membership JSON as a string>", "signature": "<64-byte signature as lowercase hex>"}
  ],
  "agents": [
    {
      "agent": "<Agent UUIDv7>",
      "placement": [
        {"payload": "<canonical placement JSON as a string>", "signature": "<64-byte signature as lowercase hex>"}
      ],
      "workspace": "/absolute/node-home/workspace",
      "activate": true
    }
  ],
  "claude": "/absolute/path/to/claude",
  "claude_config_dir": "/absolute/node-home/claude",
  "port": 6101,
  "local_token_file": "/absolute/node-home/owner-token"
}
```

Use the [peer authority contract](../../../../../base/cluster/docs/peer-contract.md)
to produce `MembershipDocument.signing_bytes()` and
`PlacementLink.signing_bytes()`. Encode the exact bytes as UTF-8 strings in
`payload`. Supply membership revisions in order from genesis and each placement
chain from generation zero. Keep the operator private key outside the runner.

`activate: true` explicitly makes a signed generation-zero local Agent
eligible to run. An imported generation starts inactive until the operator has
reconciled the cut and fenced the legacy writer. A later generation must first
be activated by the transfer protocol. Restarts reuse the committed chain,
reject stale membership, reconcile previously running turns, and scan durable
inbox entries. A provider turn whose outcome remains unknown is held for
reconciliation. Newly accepted inbox items stay visible in the timeline.

Set `agents[].claude_config_dir` to override the node default and
`agents[].model` to pin the Claude model. Later turns resume from the most
recent proved local result. An Agent with a configured `initial_session_id`
stays inactive until its binding can be verified.
`turn_timeout_s` defaults to 300 seconds and `poll_s` to one second. A terminal
interrupt stops new admission and lets current work settle. A forced stop may
leave a turn in reconciliation after restart.

Start from the selected checkout and pass the node home explicitly.

```bash
MEIVA_HOME="$NODE_HOME" uv run --frozen --no-sync python \
  -m services.agent_runner.agent_host.invocation.owner_runtime \
  --home "$NODE_HOME" --config "$NODE_HOME/node.json"
```

## Local API

The authenticated routes are on `127.0.0.1`. Set
`Authorization: Bearer <owner-token>` on each POST, and send a JSON body.
The Node gateway uses this token on its internal requests.

| Route | Fields | Committed result |
| --- | --- | --- |
| `/owner-local/roster` | Empty object | Active Agent UUIDs, owning node and placement generation |
| `/owner-local/inbox` | `agent`, `operation_key`, `content` | Inbox ID, operation identity, digest and insertion flag |
| `/owner-local/turns` | `agent`, `inbox_id` | Claimed turn status and reply when verified |
| `/owner-local/timeline` | `agent`, optional `after_id` and `limit` | Received input, status and verified reply, with a next cursor |

Re-submit the same operation key and content after a lost response to obtain
the original receipt. Reusing the key for different content returns HTTP 409.
`GET /healthz` reports the loaded image and listener identity.

## Peer API

Add `routes` with `agent` and `placement` for each remote Agent the node needs
to route to or admit as an origin. The optional `peer` section has a separate
`port`, `node_key_file`, and `endpoints`. The peer listener binds
`127.0.0.1` by default. The Node private key file contains 32 bytes as lowercase
hex and is owner-only inside the node home. Its public key must match the signed
membership. Each `endpoints` key is a node ID, and its value is that node's
peer listener base HTTP(S) URL.

For direct peer HTTP, set `protected_peer_network` to the protected segment's
CIDR and set `host` to this node's specific address on that segment. DNS
endpoints resolve at send time. The sender connects to an approved address
inside the declared segment. A missing peer interface is retried in the
background while the local owner continues to serve its loopback API and
process inbox entries. When the single validated bind address is missing,
Python's asyncio may report the address failure as an unnumbered OSError
after dropping the unavailable socket.

Peer HTTP carries signed message content in plaintext. Use an encrypted
overlay for deployment or an isolated container network for Preview. The
operator supplies these protections when declaring the CIDR. On a network
requiring HTTPS, keep the peer listener on loopback and forward the peer
route through an HTTPS terminator on that node. Configure the terminator's
HTTPS origin for the other nodes.

The loopback operator route `/owner-local/send` accepts a local Agent UUID
under `source`, with target `agent`, `operation_key`, and `content`. A
pending response means the sender's outbox committed. Re-submit the same
request to read its settled receipt after the target commits and signs the
acknowledgement. The original peer request and the acknowledgement are verified
against committed membership and placement.

The loopback owner inbox attributes its authenticated operator to the stable
`operator:{cluster}` principal. This preserves the inbox operation key and its
receipt when a retry reaches another node serving the same cluster operator.

An initial provider session in configuration cannot authorize resume. An
activation request with an unverified initial session stays outside the active
roster. Restarts consume completed sessions from the owner turn journal.
