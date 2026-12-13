# Owner-local agent host

The standalone owner-local host runs Claude Code and Codex from explicit node configuration. It
takes the same per-home `run/agent_host.lock` as the existing agent host. It
uses the node's signed membership log and each local Agent's SQLite authority.
It opens its own listeners without starting the legacy gateway, PostgreSQL,
or Redis. Use Python 3.12 with the [SQLite writer](../../../../../base/db/sqlite/write.py)'s
minimum linked SQLite version.

## Startup configuration

Create an explicit node home, separate workspace and provider configuration directories,
and a private local operator token file inside the home. Generate the token
from at least 32 random bytes. Restrict its mode to `0600`. Use a provider configuration
directory provisioned for this node and the intended workspace.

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

An Agent defaults to `harness: "claude_code"` and uses the node's `claude`
and `claude_config_dir` paths. Set `harness: "codex"` for an Agent that should
use the node's `codex` and `codex_home` paths. In a mixed node, configure both
executables. `agents[].provider_home` overrides the selected provider's
default directory. Existing Claude configuration may use
`agents[].claude_config_dir` for that override. Set `agents[].model` to
choose the model. Later turns resume from the most recent proved local result.
An activation request with a configured initial session stays outside the
active roster until the session is verified against the Agent's own binding.
`turn_timeout_s` defaults to 300 seconds and `poll_s` to one second. A terminal
interrupt stops new admission and lets current work settle. A forced stop may
leave a turn in reconciliation after restart.

Start from the selected checkout and pass the node home explicitly.

```bash
MEIVA_HOME="$NODE_HOME" uv run --frozen --no-sync python \
  -m services.agent_runner.agent_host.invocation.owner_runtime \
  --home "$NODE_HOME" --config "$NODE_HOME/node.json"
```

## Creating a new local Agent

A signed node configuration may begin with an empty `agents` list. Install
the current operator-signed membership and the enrolled node private key first.
While the owner process is stopped, allocate an Agent using an existing workspace
parent directory outside the node's authority and run directories.

```bash
MEIVA_HOME="$NODE_HOME" uv run --frozen --no-sync python \
  -m services.agent_runner.agent_host.invocation.owner_runtime.birth \
  --home "$NODE_HOME" --config "$NODE_HOME/node.json" \
  --node-key-file "$NODE_HOME/node-key" --workspace-root "$WORKSPACE_ROOT" \
  --operation-key first-new-agent
```

The command acquires the node's instance lock, verifies the private key against
the current signed local membership, allocates a UUIDv7 and creates a fresh child
workspace. It appends the signed generation-zero `BIRTH` to the existing
configuration. The next startup verifies the proof and activates the new Agent.
The node private key stays in its protected file. Its public key is already in
the operator-pinned roster.

Keep the same operation key and arguments if a creation is interrupted. The
durable reservation owns the allocated UUID and binds the fresh workspace to the
configuration update. An interruption during directory allocation can leave an
empty, unconfigured directory. The command prints the committed workspace and a
signed `route` object. An operator can add that object to the `routes` array
on another enrolled node and restart it to recognize the new Agent. Configure
the peer endpoint and the new owner's remote routes separately for bilateral
delivery.

## Local API

The authenticated routes are on `127.0.0.1`. Set
`Authorization: Bearer <owner-token>` on each POST, and send a JSON body.
The Node gateway uses this token on its internal requests.

| Route | Fields | Committed result |
| --- | --- | --- |
| `/owner-local/roster` | Empty object | Active Agent UUIDs, owning node and placement generation, plus any configured local archive UUIDs |
| `/owner-local/inbox` | `agent`, `operation_key`, `content` | Inbox ID, operation identity, digest and insertion flag |
| `/owner-local/turns` | `agent`, `inbox_id` | Claimed turn status and reply when verified |
| `/owner-local/timeline` | `agent`, optional `after_id` and `limit` | Received input, status and verified reply, with a next cursor |

For an offline import, place its reviewed reconciled receipt at
\`state/agents/<agent>/migration-receipt.json\` within the Node home. Use a private
regular file owned by the service account and pin its SHA-256 as
\`migration_receipt_sha256\` in the local Agent configuration. The history reader
checks the receipt against the Agent's committed import and signed placement.
Keep the receipt and pin with the Agent when provisioning the next owner.

The local \`/owner-local/history\` POST accepts \`agent\`, an optional decimal
string \`after_id\` and an optional integer \`limit\`. It returns the imported
publication IDs, timestamps, available inline text and seen flags, with
\`next_after_id\` when another page exists. It reads the reconciled publication
ledger and its import audit in a read-only snapshot. Publications whose provider
body is unavailable retain their IDs. Opening history leaves the seen cursor
and inbox untouched. A locally owned Agent configured with \`activate: false\`
can serve history with its receipt and cannot accept new operator messages.

### Verified imported provider replies

To allow reference-only replies for a reconciled local Agent, create a
private `migration-references.json` next to its migration receipt and pin the
file's SHA-256 as `migration_references_sha256` in the Agent configuration.
Create this sidecar from the same frozen cut by matching each publication to
its visible reply in the original active stream, its provider binding, and the
original file containing the sealed locator. Keep references whose binding
belongs to the frozen Agent's owner and placement revision.

The sidecar contains version `1`, the `agent_uuid`, the
`migration_receipt_sha256`, and the frozen Agent placement row's
`placement_fact_sha256`. Its `records` object maps approved binding UUIDs to the
absolute canonical paths of the service account's local provider records.
Each object in `entries` contains the original `publication_id`,
`event_seq`, `event_sha256`, and `binding_id`. Exact event digests and
coordinates match the imported evidence. The caller continues to supply only
the Agent identity and decimal publication cursor.

This optional resolver opens only the configured local records for the original
committed placement. It verifies the sealed span and matching reply, applies
the original publication's visibility mode, and bounds the bytes read by the
page. Missing, moved, invalid, or over-budget evidence leaves that reference's
body unavailable while preserving the publication ID, timestamp and seen flag.
The existing inline history remains readable. Provider file checks and
ownership do not require a provider login or a legacy gateway connection.

Re-submit the same operation key and content after a lost response to obtain
the original receipt. Reusing the key for different content returns HTTP 409.
`GET /healthz` reports the loaded image and listener identity.

The loopback owner inbox attributes its authenticated operator to the stable
`operator:{cluster}` principal. This preserves the inbox operation key and its
receipt when a retry reaches another node serving the same cluster operator.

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

## Schedules

Enable an Agent's runner with `agents[].enable_schedules: true`. In the same
entry, `schedule_script_digests` maps each approved local schedule ID (a decimal
string) to the lowercase SHA-256 of its reviewed script. This config admits
only the reviewed script bytes. Schedules use the interpreter that launched
the owner host and a node-local environment. They run independently of the
chat inbox and use the Agent's SQLite occurrence journal to settle once.

An imported Claude session starts from a provider binding selected in the
Agent's own SQLite database during offline conversion. The host verifies the
committed Agent placement and the selected record's sealed bytes at the
configured workspace and provider home before authorizing launch. A supplied
`initial_session_id` is a consistency check against that evidence. A
contradiction keeps the Agent outside the active roster. Once an owner has
completed a turn, its SQLite turn and sealed provider evidence take precedence
over the conversion binding. A fresh Agent without resume evidence starts a
fresh provider session and accepts no configured resume hint.
