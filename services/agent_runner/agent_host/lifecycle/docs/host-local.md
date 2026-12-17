# Host-local agent host

The standalone host-local host runs Claude Code, Codex and Antigravity from
explicit node configuration. It takes the same per-home `run/agent_host.lock`
as the existing agent host. It
uses the node's signed membership log and each local Agent's SQLite authority.
It opens its own listeners and needs no external database or cache service.
State lives in SQLite WAL files. Use Python 3.12 with the [SQLite writer](../../../../../base/db/sqlite/write.py)'s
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
  "port": 6101,
  "local_token_file": "/absolute/node-home/node-gateway.token"
}
```

Use the [peer authority contract](../../../../../base/cluster/docs/peer-contract.md)
to produce `MembershipDocument.signing_bytes()` and
`PlacementLink.signing_bytes()`. Encode the exact bytes as UTF-8 strings in
`payload`. Supply membership revisions in order from genesis and each placement
chain from generation zero. Keep the operator private key outside the runner.

This full file is the initial input of the [host Agent registry](host-registry.md).
The first host start imports `agents`, `routes`, `membership`, `legacy_aliases` and
the peer grants into `state/host.db`, which is their source of truth from then on.
The registry document describes how `host.json` is later shrunk to its node
bootstrap, and how to export the full file again.

`activate: true` explicitly makes a signed generation-zero local Agent
eligible to run. An imported generation starts inactive until the operator has
reconciled the cut and fenced the legacy writer. A later generation must first
be activated by the transfer protocol. Restarts reuse the committed chain,
reject stale membership, reconcile previously running turns, and scan durable
inbox entries. A provider turn whose outcome remains unknown is held for
reconciliation. Newly accepted inbox items stay visible in the timeline.

An Agent defaults to `harness: "claude_code"` and uses the node's `claude`
executable with OS `$HOME/.claude`. Set `harness: "codex"` for an Agent that
uses the node's `codex` executable with OS `$HOME/.codex`. Set
`harness: "antigravity"` to select `antigravity` with OS `$HOME` (`.gemini/`
and OS home tools). In a mixed node, configure the executables it uses.
Set `agents[].model` to choose the model and `agents[].reasoning_effort` to
send an explicit effort to the provider. Later turns resume from the most recent
proved local result.
An activation request with a configured initial session stays outside the
active roster until the session is verified against the Agent's own binding.
Claude and Codex legacy record checks use the claimed input keys preserved in
the frozen migration archive. The host verifies the original fact digests and
uses the same provider wire IDs as the legacy transcript reader. These archived
facts supply historical attribution and do not enter the live inbox.
`poll_s` defaults to one second. An admitted Claude Code, Codex, Antigravity,
or Native turn has no host wall-clock deadline. host-local Native also leaves
turn-level no-progress cancellation disabled so a quiet model or tool step
can settle through its own protocol. Individual RPC, model, tool, interrupt,
and process-cleanup safeguards still apply.

Remove `turn_timeout_s` from any custom `node.json` before staging this
release. The strict configuration rejects the retired key. Regenerate the
managed configuration digest from the staged file when the deployment pins
it. A configuration that omitted the key requires no edit.

A lifecycle signal closes the incoming listeners and lets already claimed
turns settle. Work queued before shutdown waits for another host start. Use
Chat Stop while the host is serving to request cancellation of a specific
claim. See [turn recovery](#turn-recovery) for how an interrupted, crashed or
unverifiable turn settles.

### Turn recovery

A turn that does not complete normally settles by its cause. Every path first
isolates the writer: the host retires the Agent's resident providers and reaps
every provider CLI it recorded for that Agent (in `host_provider_processes`,
written before the input is submitted), descendants included. The per-turn SDK
registration ends with the turn. The input is never replayed automatically.

- **Planned stop.** An operator stop, quiesce or SIGTERM settles the turn
  `failed / interrupted` once the writer is isolated, and the next queued input
  runs. A shutdown interruption also queues one `system` chat note telling the
  Agent the turn was interrupted, so its next turn can decide how to continue.
  A refusal before submit settles `failed / not_submitted`.
- **Unexpected end.** A provider crash, transport failure or unconfirmed stop
  during the turn, and a running turn found on daemon startup, settle from the
  provider record by operation id: `completed` with the backfilled reply when
  the record holds the terminal result (Claude Code, and Codex when resuming a
  known session), `failed / interrupted` otherwise. A Native admission settles
  from a final checkpoint seal, else `failed / interrupted`.
- **Contract error.** When our own parser or contract rejects a provider
  outcome (a completed turn whose record cannot be verified), the turn settles
  `failed / interrupted` with an `ALERT` error log (`turn_unreadable`) and the
  next queued input runs: our failure never blocks the Agent, and the provider
  record keeps what happened. Any other unexpected host error first isolates the
  writer and then settles the same way.
- **Surviving writer.** A writer that survives the reap quarantines the turn as
  `reconciliation_required / execution_uncertain` with an `ALERT`
  (`turn_quarantined`). Only that Agent's new turns wait: two writers on one
  session is the one state an operator resolves by hand.

Resolve a quarantined turn with `/host-local/reconcile` ("retry parse and adopt
the reply") or `/host-local/settle` (`meiva agents settle`, "confirm interrupted
and unlock"), which also covers Native and generation-0 turns.

### Per-Agent runtime policy

An Agent can set `sdk_disable` to a list of SDK paths. A namespace restriction
also covers its descendants. The host enforces the restriction on the live
process binding before identity, message sending, managed birth, or a configured
workspace read can make use of the SDK socket. Other Agents retain their own
policy. An SDK restriction covers Meiva SDK capabilities. Native provider
tools continue to use their provider permissions.

Native evaluation isolation follows `eval_isolation` and the optional
`eval_network_allowlist` for the `web` and `understand` SDK namespaces. The
execution child applies the same evaluation rules as the ordinary child
runtime. A network allowlist does not provide an unconfigured service.

Set `user_delivery_mode` to `prefix` for explicit display markers or `naive`
for ordinary final replies. Existing profiles retain their established behavior
when the field is absent. Prefix replies that ask to be hidden, or lack a valid
display marker, remain in the provider record and have no public reply. This
also applies to Antigravity background replies. A committed display choice
survives a host restart.

`harness_skip_permissions` is an optional boolean on the host node config
and on each Agent entry, defaulting to `false`. Setting it at either level
activates the corresponding provider permission profile for normal starts,
resumes, and resident sessions. Managed births inherit the Node setting.
Established host SDK grants, placement, and publication rules still apply.
Native execution keeps its own policy.

Claude Code normally uses `bypassPermissions` for this profile. With
[offline managed provider credentials](#offline-managed-provider-credentials),
Claude's credential isolation forces `default` mode. The host then uses
Claude's explicit tool approvals for Bash, Edit, Glob, Grep, NotebookEdit,
Read, WebFetch, WebSearch, and Write. Claude's deny and ask rules, tool
sandbox, and platform safeguards still apply. Meiva MCP approvals are limited
to the Agent's enabled tools.

Antigravity uses its `--dangerously-skip-permissions` option. ACP requests
that the provider delegates to the host still require a current ACP session,
an active process and turn, and an exact configured tool and option.

Codex uses `danger-full-access`, `never` for approval, and live web search
when full permissions are selected. Ordinary Codex Agents keep their existing
thread and import paths. The managed workspace tools profile retains its
scoped Meiva MCP server and verifies its full permissions profile at startup.

A profile requesting external evaluation isolation stays inactive while other
profiles continue to start.

### Native prefix profile

For a new Agent with a signed local `BIRTH` and an existing workspace, select
`harness: "meiva"`, a registered chat model in `model`, and this additional entry.
An existing identity may start with an empty live database under its verified
local placement. An original placement requires the operator-signed legacy alias
to match `thread_id`. Keep frozen checkpoint and inbox archives outside the
runtime directory.

```json
"native": {
  "thread_id": 701,
  "key_file": "/absolute/node-home/model-key",
  "delivery": "prefix",
  "label": "Local assistant"
}
```

Keep the positive thread ID unique on the node and stable across restarts. Give
the model credential file mode `0600`. Agents with the same model and credential
file share a client. An unavailable client fails the affected Agent's new turn
before model submission. The ordinary CodeAct exec child runs in the Agent
workspace under the Node account.

An approved runner launcher can supply the existing catalog model credentials
in its managed launch environment. Set `native.model_credentials_from_runner`
on the intended Agents and omit `native.key_file`. The host requires the
runner launcher profile and uses only the selected catalog model's credential.
This option consumes the launcher's delivery and does not perform configuration
bootstrap or read another home. Credential values stay with the Native model
client and out of the execution subprocess environment.
If the approved runner delivery or selected credential is absent, the
affected Agent reports a turn as not submitted. Other configured Agents
continue to work.

This profile accepts text chat, runs `execute_code` in a local subprocess, and
commits prefix replies and cancellation evidence through SQLite. Node gateway
reads expose committed replies. Feature state, live SSE,
open questions, Agent schedules, heartbeat, and central usage accounting
require separate host-local implementations. The profile disables SDK
modules that depend on cluster or legacy workspace authority.

For an imported Agent, configure its signed local `ORIGIN`, the original
numeric thread, and `migration_receipt_sha256`. The pinned migration receipt
must include `native_resume.checkpoint_id`, `native_resume.head_sha256`,
`native_resume.source_inventory_sha256`, and
`native_resume.absence_keys_sha256`. Prepare these from the frozen import
and its reviewed [checkpoint evidence](../../../../docs/agent_runner_side/checkpoint-writes.md).
The Node checks the receipt against its committed placement, scope and
original alias. The first turn requires the exact latest strict checkpoint,
an idle graph with no pending writes, and an empty executable frontier.
After the first local turn, cold startup also checks its committed Native
checkpoint evidence.

Start from the selected checkout and pass the node home explicitly.

Claude Code uses the login in its configured provider home, or the Claude
subscription token supplied to the host process by its service launcher as
`CLAUDE_CODE_OAUTH_TOKEN`. The host captures the launch environment and keeps
the token in memory for the Claude session launcher. The SDK's version probe,
other providers, and scheduled processes inherit a credential-free environment.
Supply the subscription token through the service's credential delivery.

```bash
MEIVA_HOME="$NODE_HOME" uv run --frozen --no-sync python \
  -m services.agent_runner.agent_host.invocation.host_runtime \
  --home "$NODE_HOME" --config "$NODE_HOME/node.json"
```

### Offline managed provider credentials

Use the same local service account and the existing installed Meiva
configuration home. Keep the new host home separate. Installed gateways read
their normal local configuration. Pure runners read the installed home's `.env`
and their locally installed unit capability. The existing node name and runner
role must match the new host profile. This choice never contacts the old
gateway or starts old services.

Before starting the selected candidate, check the configured credentials:

```bash
MEIVA_HOME="$HOME/.meiva" "$REPO/.venv/bin/python" \
  -m services.agent_runner.agent_host.invocation.host_runtime \
  --home "$NODE_HOME" --config "$NODE_HOME/node.json" \
  --check-managed-provider-credentials
```

This prints the authority source and credential availability by model, then
exits. It makes no provider request. Run the same command with
`--managed-provider-credentials` to use that authority at normal host startup.
Native entries opting in set `native.model_credentials_from_runner: true`.
Active managed Claude entries require the installed subscription setting.
Claude uses the provider's child-process isolation and requires the provider's
platform isolation support. The ordinary host launch is unchanged.

A pure runner needs its installed home's `.env` to name this node and authorize
an agent runner. An unreadable configuration, a node-name mismatch, or a missing
runner authorization blocks the managed startup.

## Creating a new local Agent

A signed node configuration may begin with an empty `agents` list. Install
the current operator-signed membership and the enrolled node private key first.
While the host process is stopped, allocate an Agent using an existing workspace
parent directory outside the node's authority and run directories.

```bash
MEIVA_HOME="$NODE_HOME" uv run --frozen --no-sync python \
  -m services.agent_runner.agent_host.invocation.host_runtime.birth \
  --home "$NODE_HOME" --config "$NODE_HOME/node.json" \
  --node-key-file "$NODE_HOME/node-key" --workspace-root "$WORKSPACE_ROOT" \
  --operation-key first-new-agent
```

The command acquires the node's instance lock, verifies the private key against
the current signed local membership, allocates a UUIDv7 and creates a fresh child
workspace. It records the signed generation-zero `BIRTH` as a row of the
[host Agent registry](host-registry.md) in `state/host.db` and leaves `host.json`
unchanged. The next startup verifies the proof and activates the new Agent.
The node private key stays in its protected file. Its public key is already in
the operator-pinned roster.

Keep the same operation key and arguments if a creation is interrupted. The
durable reservation in `state/host.db` owns the allocated UUID and binds the
fresh workspace to the registry row. An interruption during directory allocation can leave an
empty, unconfigured directory. The command prints the committed workspace and a
signed `route` object. An operator can add that object to the `routes` array
on another enrolled node and restart it to list the new Agent in that node's
configured collaboration roster. Message delivery does not need the route:
peers find the Agent through the peer directory.

## Local API

The authenticated routes are on `127.0.0.1`. Set
`Authorization: Bearer <node-gateway.token contents>` on each POST, and send a JSON body.
The Node gateway uses this token on its internal requests.

| Route | Fields | Committed result |
| --- | --- | --- |
| `/host-local/roster` | Empty object | Active Agent UUIDs, owning node and placement generation, plus any configured local archive UUIDs |
| `/host-local/inbox` | `agent`, `operation_key`, `content` | Inbox ID, operation identity, digest and insertion flag |
| `/host-local/turns` | `agent`, `inbox_id` | Claimed turn status and reply when verified |
| `/host-local/cancel` | `agent`, decimal string `inbox_id`, claim `generation` | The target turn's status and durable `cancel_requested` flag |
| `/host-local/reconcile` | `agent`, numeric `inbox_id`, claim `generation`, `session_id`, `provider_turn_id` for Codex, explicit `dry_run` boolean | Proven completion and reply visibility. Applying commits the outcome without rerunning the input. |
| `/host-local/timeline` | `agent`, optional `order`, `after_id` or `before_id`, and `limit` | Received input, its operator or other source class, status and verified reply, with a next cursor |

The roster is a best-effort discovery view. Agents without a readable local
placement are omitted. Each returned placement reflects the committed state of
that Agent when read, and operator commands resolve current custody independently.

The live Chat roster expands subagent activity with one signed membership
snapshot per local batch. Each child contributes activity from its own committed
read snapshot only while its placement is writable on that host. A missing or
unreadable child leaves the other rows available.

Hidden workers (`display_to_user` false) are not live roster rows of their own:
they appear only through their parent's worker observations, so a host with
thousands of finished workers reads activity only for its listed Agents and
answers within the roster deadline. `/host-local/operator-live-agents` takes
`{}` or `{"focus": "<alias|uuid>"}`; the focused Agent is listed even when it is
a hidden worker, and the focus travels to peers on the roster request.

The scoped live Chat timeline with `before_prior_id=latest` caps each page at
about 512 KiB of rendered live entries and returns the usual `next_before_id`
cursor when more live entries remain. A turn larger than this target occupies
its own page with its work items intact. Earlier imported messages become
available when the last live page is reached.

For an offline import, place its reviewed reconciled receipt at
\`state/agents/<agent>/migration-receipt.json\` within the Node home. Use a private
regular file owned by the service account and pin its SHA-256 as
\`migration_receipt_sha256\` in the local Agent configuration. The history reader
checks the receipt against the Agent's committed import and signed placement.
Keep the receipt and pin with the Agent when provisioning the next host.

The local \`/host-local/history\` POST accepts \`agent\`, an optional decimal
string \`after_id\` and an optional integer \`limit\`. It returns the imported
publication IDs, timestamps, available inline text and seen flags, with
\`next_after_id\` when another page exists. It reads the reconciled publication
ledger and its import audit in a read-only snapshot. Publications whose provider
body is unavailable retain their IDs. Opening history leaves the seen cursor
and inbox untouched. A locally owned Agent configured with \`activate: false\`
can serve history with its receipt and cannot accept new operator messages.

The Node UI reads the claimed turn's `inbox_id_decimal` and `generation` from
the timeline. The default ascending view uses `after_id` and
`next_after_id`. The original Chat opens the latest page using `order=desc`
and continues with the exclusive `before_id` and `next_before_id` cursors.
An input carries the operator source class only when its saved principal matches
this cluster's operator authority. The operator can stop that one running turn. The host records the
request before signaling the live execution and checks the current placement
generation, Agent scope, and inbox receipt. A request for a queued or unknown
turn returns 404. A mismatched generation returns 409. A transferred or frozen
host refuses the request.

A repeated stop request reports the same durable flag and the current status.
A verified completed result wins a race with the stop. Otherwise the turn
settles `failed / interrupted` once its writer is isolated, and the next input
runs; see [turn recovery](#turn-recovery). A daemon restart preserves the stop
request and applies startup recovery.

The loopback host API lets an operator check a fenced Codex or Claude turn
against the native record retained on that host. Preview with `dry_run: true`
and check the session, turn, and reply visibility before applying. Applying
with `dry_run: false` seals the same proof and releases the inbox fence. The
inbox worker can then claim queued input immediately. Antigravity completion
depends on the live ACP stop and planner projection, which a fenced row does
not retain.

Re-submit the same operation key and content after a lost response to obtain
the original receipt. Reusing the key for different content returns HTTP 409.
`GET /healthz` reports the loaded image and listener identity.

The loopback host inbox attributes its authenticated operator to the stable
`operator:{cluster}` principal. This preserves the inbox operation key and its
receipt when a retry reaches another node serving the same cluster operator.

The Node browser and CLI generate a key only for a distinct new message. The
browser keeps the operation key and a digest in the current tab while delivery
is unconfirmed. Re-enter the original text after reloading the tab. The CLI
prints the key for `--new-operation` before submitting. Retry with the same key
and content via `--client-message-id`.

New operator chats require `node-send-v2:<uuid4>`. A committed operation keeps
its original key and receipt across placement changes. Peer Agent operations
keep their existing identities and authority checks.


### Verified imported provider replies

To allow reference-only replies for a reconciled local Agent, create a
private `migration-references.json` next to its migration receipt and pin the
file's SHA-256 as `migration_references_sha256` in the Agent configuration.
Create this sidecar from the same frozen cut by matching each publication to
its visible reply in the original active stream, its provider binding, and the
original file containing the sealed locator. Keep references whose binding
belongs to the frozen Agent's host and placement revision.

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
placement do not require a provider login or a legacy gateway connection.

For an execution-blocked import, keep the original migration receipt and its
`inactive_blocked` status. Configure `activate: false`, the existing migration
receipt digest, the signed legacy alias, and a separate
`blocked_history_receipt_sha256` for the private `blocked-history-receipt.json`
in that Agent's staged directory. The node serves this profile only from an
inactive, local generation-zero `ORIGIN`. This follows the same authenticated
Node history API. The archive appears outside the execution roster.

The separate version-1 receipt contains `agent_uuid`, `alias`, `owner`,
`scope_sha256`, `origin_sha256`, `migration_receipt_sha256`, and
`publication_facts`. The latter maps canonical decimal publication IDs to
the frozen source-row SHA-256. Review the complete map against the frozen
source, including an explicitly proven empty map. A protected provider
reference still needs the ordinary pinned `migration-references.json` and
its original sealed file proof. Missing or changed body evidence preserves
the publication marker with unavailable content. The blocked migration
receipt continues to govern execution, retries, schedules and Native resume.

## Host SDK

Set `enable_sdk` in Node configuration to grant tools launched by a Native,
Claude, Codex, or Antigravity provider process a local SDK attachment. For Native,
the host directly registers each `execute_code` process while it runs. Its supported SDK includes verified identity and Agent message sending.
External harnesses receive a Unix socket address and the `MEIVA_PYTHON`
launcher. Use CodeAct from the harness's command tool:

```sh
"$MEIVA_PYTHON" -c 'import meiva; meiva.help()'
```

- `meiva.self.AGENT_UUID` reads the authenticated agent's UUID.
- `meiva.files.read("relative/path")` resolves relative to the registered
  agent workspace through the existing file SDK.
- `meiva.agents.send_message(target, content, operation_key=key)` accepts a UUID
  or a verified legacy Agent number. Peer delivery is required. The host
  resolves a number once and records the UUID in the Agent outbox. Reuse
  the same operation key and content to retry a send, including when switching
  from a number to its UUID.
- `meiva.self.AGENT_ID` gives the verified legacy number for an imported Agent.
  For Agents without an imported number, use `meiva.self.AGENT_UUID`.

Antigravity's ACP MCP scopes are reserved for explicitly configured pinned
workspace reads. The same Python SDK workflow serves Antigravity, Claude Code
and Codex. The turn prompt describes the enabled SDK capabilities.

The socket derives the peer PID from the kernel. A request must come from the
live provider process or one of its descendants and match the provider's
registered native process birth. The Agent must be writable on this host at
the generation the process was registered for. The registration follows the
provider process, not a host turn: it opens with the process's first input and
closes when the host closes the process, and is discarded on host restart. A
Claude Code CLI the host keeps open for background work therefore keeps the SDK
for the turns it starts by itself, its background sub-agents and its background
shells. A transfer or a new generation revokes authority for later requests;
stopping an Agent interrupts or closes its process instead of refusing its
calls. A background shell that completes outside the provider's process tree
reports through its per-shell completion token. A failed Node call reports the refusal without falling
back to the legacy gateway. SDK functions that require a legacy runtime context
are outside this interface.

The socket is private local IPC under the service account. Use OS account
isolation when that account's workspace processes must be prevented from
accessing files independently of the SDK.

Set `codex_workspace_tools: true` in an approved active local Codex Agent entry
and enable `enable_sdk` on the Node to use the managed workspace profile. This
opt-in applies to the Agent's normal starts and cold resumes. Explicit session
imports and forward-resume entries cannot select it. With full permissions
off, the official command tools can modify one admitted workspace and the
profile denies command networking and extra write roots.
The host checks the app-server's effective configuration and chosen thread
before submitting input. It keeps the existing Codex configuration and login
storage. Existing launch paths continue to use their established settings.

The managed Codex profile explicitly delivers the SDK launcher, interpreter and
socket path to command tools. A restricted profile grants the required Python
runtime reads and the socket directory. Its limited network proxy allows the
specific SDK socket. The host checks the kernel caller, its registered process
and placement for each invocation.
See the [managed shell policy](../../../../../base/lm/harness/codex/docs/execution-policy.md#managed-profiles-and-explicit-full-access).

### Agent collaboration

A live, SDK-enabled Agent can call `meiva.agents.list_agents`,
`get_status`, `get_last_message`, and `interrupt` using existing numeric
Agent numbers. Each call uses the registered process and current claim.
Per-Agent `sdk_disable` applies to these methods. Isolated Native Agents
cannot read another Agent's output. External harnesses call their enabled operations through the Python SDK.

`list_agents` uses the numbered collaboration roster configured on the existing
signed peers. The host uses the configured routes and active profiles to bind
the roster, and verifies every enrolled node and the placement of each returned
row. `scope="configured"` identifies this view and `uncovered_legacy_count`
counts legacy aliases outside it. Each peer filters its in-memory metadata
first and reads SQLite only for the requested page and one lookahead row.
Different roster digests, unavailable peers, and stale placements fail closed.
This view does not require `cluster_read` or a machine schedule scope. A full
legacy directory for approved schedule readers remains separately configured.

Point reads and interrupts use the peer listener, membership, numeric aliases
and the peer directory (see [peer requests between Nodes](#peer-requests-between-nodes)).
The destination applies its Agent admission scope. Missing or unavailable
hosts fail the call. A reachable Agent with no running claim is idling. A
reachable Agent with no verified reply returns `None`. The last-message read
uses sealed host turn output, or the most recent imported assistant message
if there has been no local reply. Provider drafts stay in the live Chat path.

An interrupt pins the target turn and generation before sending. The target
commits the caller's reason and the stop request in one transaction. If the
selected turn has ended or the target was idling, only the reason is queued,
and the call returns false. Retrying the same operation key takes the original
outcome. The key is bound to the target and reason, and cannot stop a new
turn. A local Native execution supplies its existing replay key by default.
Use an explicit `operation_key` for retryable calls from external Python or MCP.
The reason is delivered as ordinary Agent chat. Background work retains its
existing independent lifecycle.

### Cluster directory and schedule reads

Set `cluster_read` on all participating Nodes. Configure `expected_nodes` with
the complete set of active signed members and use the enrolled peer listener
and endpoint for each member. Each Node reports its machine schedule scope and
its current Agent scopes. `machine_paused` must match the persisted machine
schedule scope. A paused Node can answer reads with its original definitions
and cursor while its schedule runner is disabled.

Authorize each schedule SDK reader by approved schedule ID in `machine_readers`, or by
Agent UUID and approved schedule ID in `agent_readers`. Each grant lists
`agents`, `schedules`, or both. The private socket requires the original
schedule process or its live descendant and the current occurrence claim. The
host rechecks the claim before returning a cluster read. Read grants confer
no operator credentials and do not confer permission to send messages.

Seed the schedule read projection in each machine and each numbered Agent
database from the reviewed offline cut. An empty scope needs its own seed to
prove complete coverage. For Agent directory rows, install reviewed
`directory_facts` or pin the reviewed `agents` and `agents_meta` row digests
with `directory_source_sha256` and the migration receipt. The source pin is
the SHA-256 of the canonical JSON object with `agents` and `agents_meta` keys
and their respective row digests as values. The current host reads activity
from the committed turn journal.

Use `directory_only: true` for an approved, already staged legacy directory
identity. It requires the pinned migration receipt, both frozen directory
rows, and an already committed, operator-signed local origin in the derived
Agent database. Provisioning requires the inactive state and rejects live or
unresolved work. It seals the existing authority as directory-only in the
same transaction. Later starts can reopen the same evidence for reads.
Ordinary activation, messages, schedules, history bodies, and handoff are
unavailable for that authority. Removing the flag from the configuration
does not restore execution authority.

Peer signatures identify the custodian. The SDK retains the original machine
name in the existing `AgentRow` for directory-only identities. The current
placement signature formats have no dedicated read-only origin. A missing
signed origin remains a coverage failure. Issuing a regular executable
origin for a previously unassigned archived identity is outside this path.

`meiva.agents.list_agents()` retains the legacy filters and numeric cursor.
`meiva.schedules.list()` includes paused, completed, cancelled, and disabled
rows. `meiva.schedules.get(id)` resolves the ID from the same complete view.
Schedule reads carry public metadata and sanitized error categories. Script
bodies, the secret environment, and provider credentials stay in host custody.
An unavailable, stale, or conflicting source causes the whole SDK read to
report cluster unavailability.

### Live operator relay between host nodes

An operator on any enrolled Node can use the inbox, timeline and turn cancellation
paths of an Agent hosted on another Node. There is no per-Agent authorization: a peer
request is accepted when it carries the cluster token (`peer.cluster_token_file`, the
same random value on every Node, checked in constant time by the peer listener) and
names an ingress Node that the signed membership lists as active. The peer listener
binds only the Tailscale (protected peer network) address.

The ingress finds the host of an Agent that is not local by asking every peer for the
Agents it hosts (`/host-local/operator-peer-directory`), remembers the answer, and
forwards the call to that Node with the placement generation the frontend saw. The
destination answers only for an Agent it currently hosts at that generation and
reports `404` or `409` otherwise, so a moved Agent is looked up again.

`GET /api/chat/live/agents` lists the local runnable Agents and, from each peer, the
rows that peer reports for its own Agents (`/host-local/operator-peer-roster`). The
host returns the rows within a 3.5-second budget and lists unreachable peers in the
optional `incomplete_nodes` field so Chat can keep their previously listed rows
during an outage. Roster reads use committed membership and placement snapshots, so
an active turn writer can keep writing while Chat refreshes.

The destination checks the ingress Node against the committed membership and the
current placement in the host database transaction. A relayed send uses the same
`operator:<cluster>` principal and operation key as a local operator send. The
destination returns the exact receipt, bound to the specific attempt. A remote
failure returns an unconfirmed outcome. The ingress issues at most one attempt,
without writing locally. An operator can retry the same operation key and content
to retrieve an earlier committed receipt.

Cancellation remains tied to the exact destination turn and generation. Timeline
reads come from the current execution host. A frozen Chat or directory identity
adds no operator relay or execution authority.

The gateway answers `404` for an Agent only when every peer answered the directory
lookup and none hosts it; when a peer did not answer it reports `503`, because the
Agent may live there. The destination refuses a request whose ingress is not an
active member, or names the destination itself, with `403`.

Provisioning: `cutover_bootstrap --apply` reuses the cluster token that any fleet
host already holds at its configured `peer.cluster_token_file` (refusing when two
hosts hold different ones), and mints one with `secrets.token_urlsafe(32)` when none
does. It writes the token to `<host_home>/cluster-peer.token` (or the configured
path) through the shell's stdin with mode `0600`, and never prints, logs or reports
it. The same cutover removes the retired `operator_peer_grants` and
`machine_schedule_peer_grants` keys from `host.json` and sets `peer.cluster_token_file`, after checking that the file is
unchanged since the plan and backing it up to
`state/backups/cutover-<release>/config/`. It installs the new `host.json` and runs
the staged release's `host registry import` before it activates the release; a failed
import, or a failed health check afterwards, restores that backup together with the
previous release. Hosts before and after this change
cannot relay to each other, so every host is cut over in the same run.

Staging compiles the release's bytecode (`uv sync --compile-bytecode` for the venv and a
niced two-worker `compileall` of the source tree) while the old release still serves, so the
new host's first start does not compile every module it imports. Before activation the cutover
quiesces the running host through `/host-local/quiesce` on its local port, with its host-local
token. `running_host_local_endpoint` (`host_deploy/node_deploy.py`) reads both from either
`host.json` shape: a full file names `port` and `local_token_file`, a shrunk bootstrap leaves
them to their `base.host.host_bootstrap` conventions. The drain fails closed: it proceeds only
when the host drained (exit 0), will settle its remaining turns on SIGTERM (3), or has no
listener on its local port (4). Any other exit refuses the cutover with nothing activated.

## Imported legacy Agent numbers

Run the [offline authority conversion](../../../../../docs/future/runner-local-authority.md)
preflight with `--legacy-alias-cluster` for the target cluster. A validated cut
produces the unsigned `legacy-agent-aliases.json` alongside the source manifest.
It includes each legacy `agents` row, including hidden Agents, without their
private contents. Compare the entries with the independently reviewed source
manifest and sign the exact payload bytes offline with the enrolled cluster
operator's Ed25519 key.

Install the same signed payload on each Node. In `legacy_aliases`, set
`source_sha256` to the independently approved source cut digest and set
`document` to the usual signed document envelope with the verbatim JSON text
in `payload` and the hexadecimal Ed25519 signature in `signature`. A Node
verifies the operator signature, cluster, source cut and uniqueness in both
directions before activating configured Agents. The initial payload digest is
committed in the Node database. Later boots require that exact payload, so
transfer and cold restarts preserve the mapping.

The operator CLI resolves numbers through the authenticated Node gateway. The
SDK uses the same frozen mapping after authenticating the local tool process.

## Managed SDK births

A local active Agent (or any spawned child Agent) with an active tool claim
(unless `agents.spawn` is in `sdk_disable`) can call `meiva.agents.spawn` or
`spawn_agent`. The host derives local templates directly from configured node
executables (`claude`, `codex`, `antigravity`), shared `workspace_root`, and
`node_key_file` (falling back to `peer.node_key_file`). Every fresh SDK spawn
requires an explicit model. If the caller omits the harness, the host infers
it from known model families (`claude*`, `gpt-*` / `o1*` / `o3*` / `o4*`,
`gemini*`) or defaults to the parent's harness; a caller can select any
configured harness explicitly. No birth permit or `sdk_parents` list restricts
spawning across configured harnesses.
Birth uses the existing durable reservation and runner-signed BIRTH placement. The new Agent uses its own workspace under `workspace_root` and a fresh
provider session under OS `$HOME`. The default visibility is private to the Agent directory,
with operator roster visibility controlled by `display_to_user`.

Membership's `agent_numbering` binds the acknowledged legacy high-water mark
and disjoint slots. A wholly new cluster declares the empty source's SHA-256
and maximum zero. A cluster carrying forward a signed legacy maximum may use
it without attaching legacy history or alias data to the active host. When
present, the full alias map's source must match membership and its greatest
number must fit within the signed maximum. The local node persists the number
and UUID before creating the workspace. Retrying the same parent and operation
key returns the same number and delivers the initial prompt once. A different
request using the same key is rejected. An SDK call without a key starts a
fresh operation. A provider tool must supply its key before submitting a birth.

Managed Codex and Antigravity expose `spawn_agent` through the ordinary host
MCP server whenever child spawning is configured and not disabled. The tool
requires the operation key and model. The prompt, label, visibility, harness
and effort are optional. The host derives the parent identity from the tool
claim and creates the child under OS `$HOME`. The MCP tool returns the local
numeric Agent alias.

The local SDK resolves the new number to its UUID before using the ordinary
inbox and outbox. An operator may resolve it through the local gateway when the
Agent is visible. Peer discovery of newly allocated numbers and old provider
session restoration are outside this local birth flow.

Each birth profile uses a canonical private provider directory and separately
owned workspace root. A profile cannot make another managed profile's provider
directory accessible through a workspace root. Existing child reservations
retain the digest of their selected provider profile through restart. The
operator can add another approved profile without changing prior reservations.
A managed birth profile can use the existing external peer key by specifying
the exact same `node_key_file` as the peer configuration. Both readers enforce
the configured custody directory and the current enrolled public key.

## Peer API

Add `routes` with `agent` and `placement` for each remote Agent the node needs
to route to or admit as an origin. The optional `peer` section has a separate
`port`, `node_key_file`, `cluster_token_file` and `endpoints`. The cluster token
file is required: it holds the one random bearer token every Node of the cluster
shares (32 to 256 URL-safe characters, mode `0600`, inside the node home). The
peer listener answers every peer route except `/healthz` with `401` unless the
request carries `Authorization: Bearer <token>`, and every outgoing peer call
sends it together with `X-Meiva-Peer-Host: <local node>`. A host with a `peer`
section and no `cluster_token_file`, or an unreadable token file, refuses to
start. The `scripts.host_ops.host_deploy.cutover_bootstrap` cutover provisions the
token (see [Live operator relay between host nodes](#live-operator-relay-between-host-nodes)).
The peer listener binds
`127.0.0.1` by default. The Node private key file contains 32 bytes as lowercase
hex and is private to the service account inside the node home. Its public key must match the signed
membership. Each `endpoints` key is a node ID, and its value is that node's
peer listener base HTTP(S) URL.

To reuse an existing enrollment after moving the node state, set
`peer.node_key_home` to its existing absolute, canonical custody directory.
The custody directory is separate from the node home, belongs to the daemon
user, and has mode `0700`. Set `peer.node_key_file` to that directory's
`node-key.hex` regular, nonsymlinked file with mode `0600`. The daemon checks
the file's account and validates its public key against the current enrolled node
before starting its peer listener.

For direct peer HTTP, set `protected_peer_network` to the protected segment's
CIDR and set `host` to this node's specific address on that segment. DNS
endpoints resolve at send time. The sender connects to an approved address
inside the declared segment. A missing peer interface is retried in the
background while the local host continues to serve its loopback API and
process inbox entries. When the single validated bind address is missing,
Python's asyncio may report the address failure as an unnumbered OSError
after dropping the unavailable socket.

Peer HTTP carries message content in plaintext. Use an encrypted
overlay for deployment or an isolated container network for Preview. The
operator supplies these protections when declaring the CIDR. On a network
requiring HTTPS, keep the peer listener on loopback and forward the peer
route through an HTTPS terminator on that node. Configure the terminator's
HTTPS origin for the other nodes.

The loopback operator route `/host-local/send` accepts a local Agent UUID
under `source`, with target `agent`, `operation_key`, and `content`. A
pending response means the sender's outbox committed. Re-submit the same
request to read its settled receipt after the target commits and acknowledges
it.

### Peer requests between Nodes

Every request on the peer listener carries the cluster token
(`peer.cluster_token_file`) as `Authorization: Bearer`; a missing or wrong token
gets `401`. No peer request is signed and none carries a placement chain or an
operator grant. The body names the sending Node, and the destination requires it
to be another active member of the signed membership (`403` otherwise). The
destination then checks in its own Agent database that it hosts the addressed
Agent, and applies its local admission: any Agent, external identity or
machine schedule principal of a member may reach an active Agent hosted here.

This covers Agent messages (`/host-local/agent-message`), SDK point reads,
interrupts and cross-host spawn (the same route), machine schedule wakes,
external MCP deliveries (`/host-local/host-deliver`) and the operator relay. A
sender finds the Node hosting an Agent it does not host by asking every peer at
`/host-local/operator-peer-directory`, which each peer answers from its own Agent
databases. The answer is cached and dropped when that host refuses or cannot be
reached, so a moved Agent is looked up again. A cross-host spawn returns the
child's UUID and number; the child's placement stays on the Node that hosts it.

## Schedules

Enable an Agent's runner with `agents[].enable_schedules: true`. In the same
entry, `schedule_script_digests` maps each approved local schedule ID (a decimal
string) to the lowercase SHA-256 of its reviewed script. This config admits
only the reviewed script bytes. Schedules use the interpreter that launched
the host host and a node-local environment. They run independently of the
chat inbox and use the Agent's SQLite occurrence journal to settle once.

Machine-owned schedules use the named node's `state/host.db` (migrated automatically on boot from legacy `state/node.db` when present). During offline
staging, bind the database to its signed cluster and original node with
`MachineScheduleScope` and import definitions, exact cursors and occurrence
keys in one transaction. A machine schedule profile can reuse the enrolled
peer key outside the node home when it names the exact same `node_key_file`.
The configured custody directory, file account and mode, and enrolled public key
are checked before the runner starts. An `at` definition keeps its configured `run_at` even
if a legacy manual launch changed the next cursor. The cursor is the occurrence
identity. Keep unknown claims in the journal and leave the legacy runner
fenced before enabling the converted schedule. Stage already paused machines with
`MachineScheduleScope(..., paused=True)`. Their stored scope refuses execution
even if a launch profile was supplied.
Agent and machine profiles admit only exact ID and approval-digest matches
before checking or reconciling occurrences. Other definitions and their read
status remain as staged, including past cursors and old completed claims.

Seed each Agent or machine schedule read scope in its host staging transaction
with `seed_host_schedule_reads` and the verified legacy metadata. The seed
covers every definition and can attest an empty scope. Keep the verified
numeric aliases and frozen cursor. Import an existing error as the fixed
`ScheduleError.IMPORTED` category when source diagnostics were withheld. An
old running status needs reconciled custody before it can enter the seed.

Read through the verified local placement or machine scope in one SQLite read
transaction. The projection returns SDK fields and the monotonic revision for
that scope. A paused scope keeps its stored enabled values and cursors. Each
admission records the legacy running status with its occurrence, and a settled
occurrence advances the cursor with the available result. An incomplete scope,
an unverified run, or a completed occurrence awaiting cursor advancement makes
the projection unavailable. The read row carries bounded diagnostic messages.
Scripts, environment names and values, and subprocess output stay outside it.

Set `machine_schedules` to an object with the original `workspace` schedules
directory, the enrolled `node_key_file` inside the node home, and
`script_digests` containing the approved decimal schedule IDs and SHA-256
digests. The host process checks the committed membership, matching node key
and database scope before starting the machine scheduler. A machine schedule
runs in its original `<workspace>/<schedule-id>` directory without Agent
identity variables. Its process claim and outcome live under
`state/schedule-runs`. Cold restart uses the same outcome and native process
custody checks as Agent schedules. Missing or uncertain proof holds the
occurrence, and a completed occurrence advances its own cursor. For a live
round, a matching outcome and supervised exit also settle a known failure
and advance recurrence. A failed result alone cannot settle after a crash.

A migrated generated wake may carry a typed `wake` with a UUIDv7 target and
the reviewed message text. The stored script remains its source evidence.
Approve that definition's `approval_digest`, which binds both the evidence
and the delivered target and text. The runner records the occurrence and
wake intent in one transaction, then sends using its stable nominal-slot key.
A committed target inbox receipt allows settlement. Restart can resume this
idempotent send when the recorded intent still matches. An imported legacy
claim with no wake intent stays held. A machine wake requires a local target
and uses the node's machine-schedule principal. An Agent wake uses its
Agent message outbox and can wait for a remote committed receipt.

`machine_schedules.secret_env_files` maps an approved machine schedule ID to a
private JSON file inside the explicit node home. Each file must be a regular
file owned by the node process user with no group or other permissions. Its
string keys must exactly match the names requested by the stored definition.
The node injects the values only into that schedule's subprocess. Reserved
`MEIVA_*` and interpreter environment variables are refused.

Approved Python schedules that call `meiva.agents.send_message` may retain
their original Python control flow. `schedule_message_targets` maps an approved
schedule ID to exact `alias` and `agent` pairs. Add it under the local Agent
profile or `machine_schedules`. The node verifies these pairs against the
operator-signed legacy alias document and requires the target on this node.

The same host SDK Unix socket authenticates the runner's registered native
process and its descendants. The child receives the socket address. Its live
schedule claim, current source authority, and matching target are checked
before the inbox commit. Each call uses a key derived from the occurrence
and the caller's native birth and ordinal, so retrying a call after a lost
response reuses the committed inbox receipt. Machine rounds use the original
node's schedule principal. Other host SDK operations use their own caller
authorization.

A machine schedule can send to an Agent another Node hosts. No operator grant
is configured: the peer listener requires the cluster token, the destination
requires the sending Node to be another active member of the signed membership,
and it accepts the wake only for an Agent it hosts at the generation the request
names. It records the sending Node's `machine-schedule:<node>` principal. The
source finds the destination through the peer directory that Agent messages use
(see [peer requests between Nodes](#peer-requests-between-nodes)). It reserves
the call in its machine SQLite database before the first submission. The SDK
returns success only after the destination's receipt for that exact attempt.

When the first submission has an uncertain result, subsequent attempts and
host restart use the receipt lookup action. An absent receipt keeps the effect
unresolved and holds the occurrence. The lookup never inserts an inbox message
or reruns the Python script.

An external Agent's first turn opens a new provider session. On restart or
handoff, the host verifies the most recent completed turn and its provider
record before resuming its session. A conflicting harness, missing evidence,
or a different provider record prevents activation. Imported external
provider bindings and legacy forward-resume proofs remain in the archive for
read-only history. An Agent database with only those legacy markers remains
inactive and requires a fresh Agent birth for execution.

Before resuming a completed Codex turn, the host checks that the app-server
opens the verified rollout. The rollout must be in the configured sessions
directory and its host receipt must match the recorded reply.


An operator can change the external harness of one active Agent through its
managed Agent configuration. Pause admissions for that Agent, drain its queue,
and stop its host and provider before installing the configuration. Under
exclusive host custody, verify the current signed placement, a completed source
turn, and the absence of a retained provider writer or later inbox entries.
Keep a backup of the configuration and the Agent journal.

Configure the target `harness`, explicit `model`, and applicable
`reasoning_effort`. Set `external_handoff` on the same Agent entry with:

- `from_harness` and, for a custom source profile, its exact
  `from_provider_home`. Otherwise the host uses the existing Node default for
  the source harness.
- `generation`, `inbox_id`, `session_id`, and `provider_turn_id` from the
  committed source turn and its receipt.
- `result_sha256`, the SHA-256 of that turn's `HostTurnResult.model_dump_json()`
  encoded as UTF-8.
- `alias`, when available, matched against the verified legacy alias document.

Keep the existing Agent placement, workspace, and common SDK authorization.
Use the target provider profile and remove source-only options such as
`codex_workspace_tools` when leaving Codex. The host verifies the old turn
and its native record before the first target invocation. The next new chat
accepted under existing delivery rules opens a fresh target session and gives
the Agent a short instruction to continue in its existing workspace. This
creates no inbox entry. Later turns reuse the target session established by
its first completed turn. Published replies and verified Work Blocks from the
configured source remain readable through their original provider evidence.

If the target has not accepted an input, a quiescent operator can restore the
previous configuration. Once there is a committed target turn, a return switch
requires a new handoff pinned to that turn and opens a fresh session in the
returning provider.

An Antigravity foreground operation can include multiple native planner and tool
steps when the ACP adapter attributes a unique completed span. A proved
provider refusal, permission denial or limit settles the input and exposes
its `provider_status` while preserving the resume identity. An unproved
result stays pending reconciliation. Detached background work is outside the
foreground receipt. Read proved background publications through
`POST /host-local/background` with the Agent ID and a publication cursor.
The local host keeps one persistent provider writer reservation while the
ACP session is open. Frozen Agents drain that producer before the handoff
can be exported. The source export checks the reservation in Agent SQLite
even when its caller supplies a drain confirmation. Graceful shutdown
records unresolved background work without replaying it. If foreground
delivery may have started without a proved terminal provider outcome, the
host keeps the writer reservation across shutdown and restart. This also
covers a provider that exits before its descendants can be observed, even
when no foreground turn is running. The resident does not open another
provider transport after that loss of custody. Source handoff remains
fenced until isolation is independently established.

Offline maintenance can close the latest unresolved Antigravity turn when the
operator accepts that the provider outcome and its effects may remain unknown.
Keep the previous host and provider stopped under exclusive local custody.
Retain a verified backup of the Agent database and pin the operator decision
and isolation evidence in the maintenance audit. Have the isolation verifier
recheck the old process and writer scope while exclusive custody is held.

The internal `interrupt_unknown_agy_turn` function requires the exact current
Agent generation, inbox operation and receipt, writer reservation, and previously
confirmed Antigravity session. Unconfirmed background work blocks this action.
The function upgrades a legacy turn journal in the selected Agent database as
needed, verifies SQLite integrity, and records `failed / interrupted` while
releasing that writer in the same transaction. The interruption describes the
host-side execution and preserves the provider record and original inbox
receipt. The next input uses the usual previous completed session and inbox
cursor. Reusing the original operation key still returns its original receipt.

### Files linked in a Chat reply

A Chat file request carries the current Agent generation, the original Markdown
link destination, and its source item ID. The operator relay requires workspace
file permission and permission to read the source. Sources include visible
imported assistant replies, committed live publications, and the current
workspace documents. The source must contain the requested link. A nested
Markdown file resolves its own relative links, and each download window
rechecks the full chain.

The current host resolves a reply's relative names against its configured
Agent working directory and a leading tilde against its service account
home. A line fragment changes the frontend selection only. Published links
can name ordinary local files in other workspaces, hidden directories and
system directories. For a symbolic link the host checks the published path
and the resolved target before opening the canonical regular single-link file
with the service account's permissions. Credential stores, private provider
state, host configuration and runtime secrets, and special files remain
outside the read scope. The workspace tree stays inside the configured
workspace. A file opened without a source may follow a link within that
workspace. The same host handles every read, including requests that enter
through a different cluster Gateway.
