# Host-local agent host

The standalone host-local host runs Claude Code, Codex and Antigravity from
explicit node configuration. It takes the same per-home `run/agent_host.lock`
as the existing agent host. It
uses the node's shared cluster bearer token and each local Agent's SQLite
authority. It opens its own listeners and needs no external database or cache
service.
State lives in SQLite WAL files. Use Python 3.12 with the [SQLite writer](../../../../../base/db/sqlite/write.py)'s
minimum linked SQLite version.

## Startup configuration

Create an explicit node home, separate workspace and provider configuration directories,
and a private local operator token file inside the home. Generate the token
from at least 32 random bytes. Restrict its mode to `0600`. Use a provider configuration
directory provisioned for this node and the intended workspace.

Configure the node in `<node-home>/host.json`. The following fields are the minimal
shape for a fresh single-node Agent. Replace every placeholder with paths for the
node being configured.

```json
{
  "node": "preview-a",
  "cluster": "preview-cluster",
  "agents": [
    {
      "agent": "<Agent UUIDv7>",
      "host_node": "preview-a",
      "workspace": "/absolute/node-home/workspace",
      "activate": true
    }
  ],
  "claude": "/absolute/path/to/claude",
  "port": 6101,
  "local_token_file": "/absolute/node-home/node-gateway.token"
}
```

A peer-enabled node also has `peer` with `port`, `cluster_token_file` and
`endpoints`; known hosts are `{node} ∪ peer.endpoints`. See the
[peer contract](../../../../../base/cluster/docs/peer-contract.md).

This full file is the initial input of the [host Agent registry](host-registry.md).
The first host start imports `agents`, `routes`, `agent_numbering` and
`legacy_aliases` into `state/host.db`, which is their source of truth from then on.
The registry document describes how the roster keys leave `host.json` and what
an older release put back by hand keeps.

`activate: true` explicitly makes a configured local Agent eligible to run. An
imported migration starts inactive until the operator has reconciled the cut and
fenced the legacy writer. Restarts reconcile previously running turns, and scan
durable inbox entries. A provider turn whose outcome remains unknown is held for
reconciliation. Newly accepted inbox items stay visible in the timeline.

The host reads no `.env`: node identity and bootstrap facts come from `host.json`,
launch values from unit flags and the launch environment, per-Agent settings from
the registry, and secrets from the single host credentials file named by
`host.json` `credentials_file` (a path relative to the host home). The file is
mode `0600`, owned by the host user, and holds `NAME=value` lines from the closed
allowlist in `base/host/credentials.py`; the host reads it once at boot and
refuses an unknown name, a missing named file, a symlink, or a wrong mode or
owner. Names and values are never logged. The host hands each child process only
the credential names it needs, in the child's launch spec: the harness CLI and
MH exec/SDK child environments get the web-search keys (`BRAVE_API_KEY`,
`JINA_API_KEY`, `DEEPSEEK_API_KEY`) from this file, and the external CLIs use
their own default login and config home,
Native `ProviderKeys` and semantic-memory locators are built from it, and the
`embeddinggemma` and `memory-indexer` sidecars read it themselves through
`--credentials-file` and `--require-api-key`; `host_deploy` renders both into
their unit specs from `host.json` `credentials_file`.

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
`poll_s` defaults to one second. An admitted Claude Code, Codex, Antigravity,
or Native turn has no host wall-clock deadline. host-local Native also leaves
turn-level no-progress cancellation disabled so a quiet model or tool step
can settle through its own protocol. Individual RPC, model, tool, interrupt,
and process-cleanup safeguards still apply.

Remove `turn_timeout_s` from any custom `host.json` before staging this
release. The strict configuration rejects the retired key. Regenerate the
managed configuration digest from the staged file when the deployment pins
it. A configuration that omitted the key requires no edit.

A lifecycle signal closes the incoming listeners and lets already claimed
turns settle. Work queued before shutdown waits for another host start. Use
Chat Stop while the host is serving to request cancellation of a specific
claim. See [turn recovery](#turn-recovery) for how an interrupted, crashed or
unverifiable turn settles.

The process ends with its serving. A signal exits 0 and a failure of any serving
task exits 1 for launchd to restart, right after the host's own cleanup and loop
drain: executor work still in flight is not awaited, so a process with its listeners
closed does not stay alive. At start the host raises its open-file soft limit from
launchd's 256 to `DAEMON_FD_LIMIT` (10240, or the hard limit when lower) and logs
the limit in force; the plist sets no resource limit.

### Logs and stdio

A serving host start does two things before anything else
([`lifecycle/stdio.py`](../stdio.py)):

1. **It rotates launchd's stderr file.** launchd appends to `logs/agent-host.err.log` and never
   rotates it. When fd 2 is a regular file over 10 MB, the host renames it to
   `agent-host.err.log.1` (replacing an older one), opens a fresh file at the original path and
   `dup2`s it onto fd 2, and onto fd 1 when fd 1 is the same file.
2. **It opens its log**, `<host home>/logs/host.jsonl`, a
   [flat JSON file](../../../../../base/log/docs/sinks.md#the-flat-json-file): 20 MB per file, ten
   rotated files, none older than fourteen days. Every line carries `boot_id`, `home` and
   `release`. The first line of a start is
   `Agent Host starting: boot <boot_id>, release <release>`.

From then on stdlib and loguru records go to `host.jsonl` only (httpx and httpcore at WARNING);
stderr receives only crash output, such as an uncaught traceback or faulthandler.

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
  A refusal before submit settles `failed / not_submitted`, with the refusal's
  message as the timeline entry's `failure_detail` (a Native agent whose model
  credential is missing names the variable there, for example
  `missing model credential OPENAI_API_KEY for <model>`). It is not retried;
  the next input runs as a new turn.
- **Unexpected end.** A provider crash, transport failure or unconfirmed stop
  during the turn, and a running turn found on daemon startup, settle from the
  provider record by operation id: `completed` with the backfilled reply when
  the record holds the terminal result (Claude Code, and Codex when resuming a
  known session), `failed / interrupted` otherwise. A Meiva Harness turn settles
  from a valid completed final checkpoint seal (a final interrupt/stall seal is
  interrupted), else `failed / interrupted`.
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
and unlock"), which also covers Native turns. Like
`/host-local/agents/runtime` (`meiva agents configure`), both are operator actions any
enrolled host accepts and serves where the Agent runs. Both name the turn by
Agent and inbox id only and act on the Agent's quarantined turn regardless of which
host wrote it, so a quarantined turn always has an exit (an Antigravity proof is the
one exception, its interruption ledger naming the current host; settle covers it). `cancel` also names the turn by Agent and inbox id only.

### Per-Agent runtime policy

The host.db registry entry (`AgentConfig`) is an Agent's only settings source:
its harness, model, reasoning effort, activation and managed tool profile. A
native Agent's execution child receives the SDK paths this node does not serve
(`sdk_disable` in its launch settings, computed from `enable_sdk`); the host
enforces the same restriction on the live process binding before identity,
message sending or managed birth can use the SDK socket. An SDK restriction
covers Meiva SDK capabilities. Native provider tools continue to use their
provider permissions.

Every Agent replies with explicit display markers (`MEIVA_DISPLAY_TO_USER` /
`MEIVA_HIDE_FROM_USER`). Replies that ask to be hidden, or lack a valid display
marker, remain in the provider record and have no public reply. This also
applies to Antigravity background replies. A committed display choice survives a
host restart, and a turn recorded before the markers keeps its original
projection.

`harness_skip_permissions` is an optional boolean on the host node config,
defaulting to `false`. Setting it activates the corresponding provider
permission profile for normal starts, resumes, and resident sessions of every
external Agent on the node. Established host SDK grants, registry host, and
publication rules still apply. Native execution keeps its own policy.

Per-Agent settings an older release stored (`sdk_disable`, `eval_isolation`,
`eval_network_allowlist`, `user_delivery_mode`, `harness_skip_permissions`), and
the retired schedule keys (`machine_schedules`, `enable_schedules`,
`schedule_script_digests`, `schedule_message_targets`), are not accepted: the
strict configuration rejects them at load, so remove them by hand from the Agent
registry rows and any full `host.json` before this release starts (`config.py`,
`host_json.py`).

Claude Code normally uses `bypassPermissions` for this profile. Claude's deny
and ask rules, tool sandbox, and platform safeguards still apply. Meiva MCP
approvals are limited to the Agent's enabled tools.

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

For a new Agent with an existing workspace, select `harness: "meiva"`, a registered
chat model in `model`, and this additional entry. An existing identity may start
with an empty live database under its local `host_node`. An original import
requires the configured legacy Agent alias to match `thread_id`. Keep frozen checkpoint and inbox archives outside the
runtime directory.

```json
"native": {
  "thread_id": 701,
  "delivery": "prefix",
  "label": "Local assistant"
}
```

Keep the positive thread ID unique on the node and stable across restarts. A
Meiva Harness Agent runs its loop in the `meiva_harness` child process driven by
`MeivaHarnessDriver`; the process owns
`state/agents/<uuid>/meiva_harness.db` and the host only reads that database.
The launch spec names the host credentials file from `host.json` (never a
copied secret or per-turn key file); the harness reads it to build
`ProviderKeys` for every catalog alias the graph uses, including provider extras
(`ANTHROPIC_WORKSPACE_ID`, `ANTHROPIC_CUSTOM_HEADERS`) and the keys skill
recall and decision models use (`GEMINI_API_KEY`, ...). Its launch environment
is the non-secret host allowlist plus launch facts; the exec/SDK child
environment adds `MEIVA_HOST_SDK_SOCKET` and only the web-search credentials
(`BRAVE_API_KEY`, `JINA_API_KEY`, `DEEPSEEK_API_KEY`) read from the host
credentials file. Model provider keys stay with the harness model client and
out of its execution environment; provider CLIs keep their own default login. A missing selected
credential fails the affected Agent's new turn before model submission with a
reason naming the missing variable; other configured Agents continue to work.
Per-agent credential files and the runner-launcher credential switch are
retired: `native.key_file` and `native.model_credentials_from_runner` are
refused.

This profile accepts text chat, runs `execute_code` in a local subprocess, and
commits prefix replies and cancellation evidence through SQLite. Node gateway
reads expose committed replies. Feature state, live SSE,
open questions, heartbeat, and central usage accounting
require separate host-local implementations. The profile disables SDK
modules that depend on cluster or legacy workspace authority.

An Agent with an existing identity keeps its `host_node` and stable numeric
`native.thread_id`. Cold startup verifies its committed Meiva Harness
checkpoint evidence before resuming; the final-seal validator rejects
interrupt/stall seals as completion proofs.

Start from the selected checkout and pass the node home explicitly.

Claude Code, Codex and Antigravity use the user's own default CLI login and
config home (`$HOME/.claude`, `$HOME/.codex`, `$HOME/.gemini`); Meiva supplies no
provider token, API key or config-dir override. The host LaunchAgent plist does
not carry the retired Claude subscription-token entry (`host preflight` strips
an installed copy). The SDK's version probe, other providers, and scheduled
processes inherit no model credential; the harness/SDK child allowlist carries
only the credential names they need.

An external Agent validates its executable, workspace and provider home at its
own startup. If validation fails, the host logs the Agent ID and the original
error. That Agent stays offline while the Host serves its other Agents.

```bash
MEIVA_HOME="$NODE_HOME" uv run --frozen --no-sync python \
  -m services.agent_runner.agent_host.invocation.host_runtime \
  --home "$NODE_HOME" --config "$NODE_HOME/host.json"
```

## Creating a new local Agent

A node configuration may begin with an empty `agents` list. While the host
process is stopped, allocate an Agent using an existing workspace parent
directory outside the node's authority and run directories.

```bash
MEIVA_HOME="$NODE_HOME" uv run --frozen --no-sync python \
  -m services.agent_runner.agent_host.invocation.host_runtime.birth \
  --home "$NODE_HOME" --config "$NODE_HOME/host.json" \
  --workspace-root "$WORKSPACE_ROOT" \
  --operation-key first-new-agent
```

The command acquires the node's instance lock, allocates a UUIDv7 and creates a
fresh child workspace. It records the new Agent as a row of the
[host Agent registry](host-registry.md) in `state/host.db` and leaves `host.json`
unchanged. The next startup activates the new Agent.

Keep the same operation key and arguments if a creation is interrupted. The
durable reservation in `state/host.db` owns the allocated UUID and binds the
fresh workspace to the registry row. An interruption during directory allocation can leave an
empty, unconfigured directory. The command prints the committed workspace and a
`route` object (`agent`, `host_node`). An operator can add that object to the
`routes` array on another node and restart it to list the new Agent in that
node's configured collaboration roster. Message delivery does not need the
route: peers find the Agent through the peer directory.

## Local API

The authenticated routes are on `127.0.0.1`. Set
`Authorization: Bearer <node-gateway.token contents>` on each POST, and send a JSON body.
The Node gateway uses this token on its internal requests.

| Route | Fields | Committed result |
| --- | --- | --- |
| `/host-local/roster` | Empty object | Every active Agent the host serves, whatever its harness and including hidden workers (`display_to_user` false), with its harness, owning node, number, visibility and label, plus any configured local archive UUIDs. Each row is a `RosterAgent` (`base/api_contracts/agent_roster.py`), the one row definition the peer route and `meiva agents ls` also read; an unset number or label is `null`. With peers, it adds each peer's own rows (`/host-local/operator-peer-agents`, bounded by the roster deadline) and lists peers that did not answer in `incomplete_nodes`. The host logs and skips malformed rows, keeping valid rows from a responding peer |
| `/host-local/inbox` | `agent`, `operation_key`, `content`, optional `delivery` (`steer` default or `queue`) | Inbox ID, operation identity, digest and insertion flag |
| `/host-local/turns` | `agent`, `inbox_id` | Claimed turn status and reply when verified |
| `/host-local/cancel` | `agent`, decimal string `inbox_id` | The target turn's status and durable `cancel_requested` flag |
| `/host-local/reconcile` | `agent`, numeric `inbox_id`, `session_id`, `provider_turn_id` for Codex, explicit `dry_run` boolean | Proven completion and reply visibility. Applying commits the outcome without rerunning the input. |
| `/host-local/settle` | `agent`, numeric `inbox_id`, explicit `dry_run` boolean | The turn settled `failed / interrupted`; queued input is released |
| `/host-local/timeline` | `agent`, optional `order`, `before` or `after` opaque cursor, and `limit` | Received input, its operator or other source class, delivery choice, status, verified reply and CLI turns as top-level keyed rows, with one `next_cursor` |
| `/host-local/label` | `agent`, `label` (`""` clears it) | The label the Agent now shows, stored by the host that runs it |

The roster is a best-effort discovery view. Agents without a readable local
host are omitted. A roster read keeps each Agent's row until that database or its WAL
changes on disk (`RosterCache` in `host_local.py`), so a host with thousands of finished workers answers `ls`
and the live roster from file stats rather than opening every database per request. The host
fills these caches in the background right after it starts. Each returned host reflects the committed state of
that Agent when read, and operator commands resolve current custody independently.
An Agent's number resolves on every operator route for the same set of Agents,
so a hidden Codex worker answers to its number as it does to its UUID.

The live Chat roster expands subagent activity with one known-host registry
snapshot per local batch. Each child contributes activity from its own committed
read snapshot only while its registry host is writable on that host. A missing or
unreadable child leaves the other rows available.

Hidden workers (`display_to_user` false) are not live roster rows of their own:
they appear only through their parent's worker observations, so a host with
thousands of finished workers reads activity only for its listed Agents and
answers within the roster deadline. `/host-local/operator-live-agents` takes
`{}` or `{"focus": "<alias|uuid>"}`; the focused Agent is listed even when it is
a hidden worker, and the focus travels to peers on the roster request.

The scoped live Chat timeline with `before_prior_id=latest` caps each page at
about 512 KiB of rendered live entries and reads inbox rows with top-level
CLI turns by one stored per-agent `agent_timeline_row.seq`. It returns one opaque
`next_cursor` (`seq1:<seq>` for managed rows, or
`attached:<binding>:<signature>:<upper>:<native>:<mmh_seq>` for an
attached home) when another row remains or the byte budget cut the page. A turn
larger than this target occupies its own page with its work items intact.
Earlier imported messages become available when the last live page is reached.

The local \`/host-local/history\` POST accepts \`agent\`, an optional decimal
string \`after_id\` and an optional integer \`limit\`. It returns publication
IDs, timestamps, inline text and seen flags, with \`next_after_id\` when another
page exists. It reads the Agent's committed publications in a read-only
snapshot. Publications without inline text retain their IDs and report
\`reply_unavailable\`. Opening history leaves the seen cursor and inbox
untouched. A locally owned Agent configured with \`activate: false\` can serve
history and cannot accept new operator messages.

The Node UI reads the claimed turn's `inbox_id_decimal` from the timeline. The default ascending view uses the opaque `after` cursor and
`next_cursor`. The original Chat opens the latest page using `order=desc`
and continues with the opaque `before` cursor and `next_cursor`. Each row
carries its own `timeline_key`: `inbox:<id>` for an inbox row and
`cli:<after_inbox_id>:<publication_id>` for a top-level CLI turn. Managed rows
also carry `timeline_seq` for ordering; a managed inbox row with a reply also
carries `publication_seq`, while a CLI turn carries only `timeline_seq`, used as
its publication sequence. The stored sequence also orders unread, the read bound
and the last message, while `publication_id` remains the publication identity. A CLI turn
sorts at its write-time sequence, after any row already written including a
pending inbox row; `after_inbox_id` remains its usage-attribution anchor.
An input carries the operator source class only when its saved principal matches
this cluster's operator authority. The operator can stop that one running turn. The host records the
request before signaling the live execution and checks the Agent scope and
inbox receipt. A request for a queued or unknown turn returns 404. A host whose
registry does not name this node as the Agent's active host refuses the request.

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
`GET /healthz` reports the loaded image and listener identity. The host uses
the configured private network for peer traffic. The network client manages
its own lifecycle.

The loopback host inbox attributes its authenticated operator to the stable
`operator:{cluster}` principal. This preserves the inbox operation key and its
receipt when a retry reaches another node serving the same cluster operator.

An attached Antigravity client inbox returns each row's `delivery` choice. The
host holds `queue` rows without a pull or `inbox_hint` while the bound Cascade
reports `running` or `unavailable`; when a `steer` row arrives it releases every
held row together with it, in arrival order, and it releases all held rows when
the Cascade reports `idle`. A record-free home has no attached run state: it
returns every row immediately with `delivery` and `inbox_message` events. When
the external client sees a `steer` row it processes all pending rows in arrival
order at its next tool boundary; `queue` rows wait for its turn's end.

The Node browser and CLI generate a key only for a distinct new message. The
browser keeps the operation key and a digest in the current tab while delivery
is unconfirmed. Re-enter the original text after reloading the tab. The CLI
prints the key for `--new-operation` before submitting. Retry with the same key
and content via `--client-message-id`.

New operator chats require `node-send-v2:<uuid4>`. A committed operation keeps
its original key and receipt across host changes. Peer Agent operations
keep their existing identities and authority checks.


## Host SDK

Set `enable_sdk` in Node configuration to grant tools launched by a Native,
Claude, Codex, or Antigravity provider process a local SDK attachment. For a
Meiva Harness Agent, the host registers the harness process at spawn and its
`execute_code` children authenticate by ancestry through the
`MEIVA_HOST_SDK_SOCKET` environment exposed to the harness context and exec
children. Its supported SDK includes verified identity and Agent message sending.
External harnesses receive a Unix socket address and the `MEIVA_PYTHON`
launcher. Use CodeAct from the harness's command tool:

```sh
"$MEIVA_PYTHON" -c 'import meiva; meiva.help()'
```

- `meiva.self.AGENT_UUID` reads the authenticated agent's UUID.
- `meiva.files.read("relative/path")` resolves relative to the registered
  agent workspace through the existing file SDK.
- `meiva.agents.send_message(target, content, operation_key=key)` accepts a UUID
  or a configured legacy Agent number. Peer delivery is required. The host
  resolves a number once and records the UUID in the Agent outbox. Reuse
  the same operation key and content to retry a send, including when switching
  from a number to its UUID. The optional `delivery` is `steer` (the default)
  to also ask a running turn to flush all pending messages together at its next
  tool-call boundary, or `queue` to only enqueue for the next steer or turn end.
- `meiva.self.AGENT_ID` gives the configured legacy number for an imported Agent.
  For Agents without an imported number, use `meiva.self.AGENT_UUID`.

Antigravity's ACP MCP scopes are reserved for explicitly configured pinned
workspace reads. The same Python SDK workflow serves Antigravity, Claude Code
and Codex. The turn prompt describes the enabled SDK capabilities.

The socket derives the peer PID from the kernel. A request must come from the
live provider process or one of its descendants and match the provider's
registered native process birth. The Agent must be writable on this host. The registration follows the
provider process, not a host turn: it opens with the process's first input and
closes when the host closes the process, and is discarded on host restart. A
Claude Code CLI the host keeps open for background work therefore keeps the SDK
for the turns it starts by itself, its background sub-agents and its background
shells. A transfer revokes authority for later requests;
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
and current registry host for each invocation.
See the [managed shell policy](../../../../../base/lm/harness/codex/docs/execution-policy.md#managed-profiles-and-explicit-full-access).

### Agent collaboration

A live, SDK-enabled Agent can call `meiva.agents.list_agents`,
`get_status`, `get_last_message`, and `interrupt` using existing numeric
Agent numbers. Each call uses the registered process and current claim.
Per-Agent `sdk_disable` applies to these methods. Isolated Native Agents
cannot read another Agent's output. External harnesses call their enabled operations through the Python SDK.

The SDK and authenticated MCP connector read the same collaboration directory.
The host combines its provider roster with the current cluster summaries.
Configured and managed rows take precedence over summaries, and the first
summary in database order wins among summaries for the same UUID. Each row
exposes `uuid`, `alias`, and `label`. This view uses the `agents.list_agents`
SDK grant and checks the registered process and current registry host both before
and after collection. Schedule processes are refused.
An attached Antigravity home publishes summary metadata only, with no status
in `local_agent_summary` or its `agent_summary` sync event.

Rows sort by descending alias (null sorts as zero), then descending UUID.
`before_alias` excludes rows with that alias or higher, as well as rows with a
null alias. An integer cursor therefore skips remaining rows tied at the page
boundary. A truncated page ending at a null alias has no continuation.
`total` in the wire reply counts rows after filtering and applying the cursor,
before applying the limit.

Point reads and interrupts use the peer listener, known hosts, numeric aliases
and the peer directory (see [peer requests between Nodes](#peer-requests-between-nodes)).
The destination applies its Agent admission scope. Missing or unavailable
hosts fail the call, except that a failed remote status read reports
`unavailable`. A reachable Agent with no running claim is idling, except that
an attached Antigravity home answers a status read with one bounded
`GetCascadeTrajectory` read and reports unavailable when it fails. A reachable
Agent with no verified reply returns `None`. The last-message read
uses sealed host turn output, or the most recent imported assistant message
if there has been no local reply. Provider drafts stay in the live Chat path.

An interrupt pins the target turn before sending. The target
commits the caller's reason and the stop request in one transaction. If the
selected turn has ended or the target was idling, only the reason is queued,
and the call returns false. Retrying the same operation key takes the original
outcome. The key is bound to the target and reason, and cannot stop a new
turn. A local Native execution supplies its existing replay key by default.
Use an explicit `operation_key` for retryable calls from external Python or MCP.
The reason is delivered as ordinary Agent chat. Background work retains its
existing independent lifecycle.

### Cluster directory

A schedule is not part of any cluster read: it belongs to one host or Agent and is listed through
that owner (`meiva schedules ls`; `meiva.schedules.list()` answers the calling Agent's own).

For Agent directory rows, configure the reviewed `directory_facts`. The current host reads
activity from the committed turn journal.

The registry `host_node` identifies the custodian. `meiva.agents.list_agents()` returns
peer UUIDs, aliases, and labels. Filter by visibility or search by label, UUID,
or alias. Pass `next_cursor` as `before_alias` for the next page.

### Live operator relay between host nodes

An operator on any enrolled Node can use the inbox, timeline and turn cancellation
paths of an Agent hosted on another Node. There is no per-Agent authorization: a peer
request is accepted when it carries the cluster token (`peer.cluster_token_file`, the
same random value on every Node, checked in constant time by the peer listener) and
names an ingress host that is another known host (`{node} ∪ peer.endpoints`). The peer
listener binds only the Tailscale (protected peer network) address.

The ingress finds the host of an Agent that is not local by asking every peer for the
Agents it hosts (`/host-local/operator-peer-directory`), remembers the answer, and
forwards the call to that Node. The destination answers only for an Agent its
registry names it the host of (`host_agent_registry.host_node`) and otherwise
refuses with a wrapped `404` carrying `"code": "not_home"` and the `host_node` it
knows, so a moved Agent is looked up again.

A caller that names only the Agent (the CLI, or `GET /api/agents/{uuid}/questions` and
`/steps`) leaves finding the Agent's host to the ingress
(`interactions/operator_routing/current_placement.py`): an External MCP Agent answers from the bridge,
an Agent another Node hosts is forwarded to the host the directory holds, and
a local Agent is served locally. When a peer refuses a call with `not_home`, nothing
was applied there, so the ingress refreshes the directory and asks once more instead of
returning a refusal the caller cannot resolve; Agent calls between hosts follow the same
rule on HTTP `421 not_home`. Each operator operation is a row of the host capability
table (`capabilities/operator/`): the row owns its strict request contract, wire action,
host-local route, placement rule and principal rule (`OperatorCaller` only; an agent,
schedule process or external MCP caller is refused). The Browser HTTP and CLI keep their
paths, wire shapes and output; `interactions/operator_contracts.py` moved to
`capabilities/operator/contracts.py`.

An operator label (`meiva agents label`, `POST /api/agents/{ref}/label`) follows the same
routing: the host that runs the Agent is the only writer and stores it in the Agent's
`agent.db` (`peer/agent_label.py`), where it overrides the birth label and moves with the
database. That host projects it into its `/host-local/roster` rows and the live rows peers read
through `/host-local/operator-peer-roster`, so no separate replication carries it. An External
MCP Agent's label stays in `external_agents`. After registration, `set_label(caller, label)`
updates that same field by agent UUID. A peer still on an older build rejects a roster reply whose
rows carry `label` and lists that host as incomplete until it is upgraded. Every other surface
that names a local Agent reads the same store through `ShownLabels` (`peer/agent_label.py`): the
Agent's own ID note (read at each native turn), the agent-facing `list_agents`, timeline sender
names and the Agent's cluster summary. After a write, the host republishes that summary, so
`list_agents` on other hosts shows the new label once they sync.

`GET /api/chat/live/agents` lists the local runnable Agents and, from each peer, the
rows that peer reports for its own Agents (`/host-local/operator-peer-roster`). The
host returns the rows within a 3.5-second budget and lists unreachable peers in the
optional `incomplete_nodes` field so Chat can keep their previously listed rows
during an outage. Roster reads use committed registry and authority snapshots, so
an active turn writer can keep writing while Chat refreshes.

The destination checks the ingress Node against the known hosts and the
current registry host in the host database transaction. A relayed send uses the same
`operator:<cluster>` principal and operation key as a local operator send. The
destination returns the exact receipt, bound to the specific attempt. A remote
failure returns an unconfirmed outcome. The ingress issues at most one attempt,
without writing locally. An operator can retry the same operation key and content
to retrieve an earlier committed receipt.

Cancellation remains tied to the exact destination turn. Timeline
reads come from the current execution host. A frozen Chat or directory identity
adds no operator relay or execution authority.

The gateway answers `404` for an Agent only when every peer answered the directory
lookup and none hosts it; when a peer did not answer it reports `503`, because the
Agent may live there. The destination refuses a request whose ingress is not another
known cluster host, or names the destination itself, with `403`.

Provisioning: every fleet host holds the same cluster token at its configured
`peer.cluster_token_file` (mode `0600`); nothing prints, logs or reports it, and the fleet
deploy never mints or rewrites it.

Staging compiles the release's bytecode (`uv sync --compile-bytecode` for the venv and a
niced `compileall` of the source tree) while the old release still serves, so the new host's
first start does not compile every module it imports. Before the restart the transient updater
quiesces the running host through `/host-local/quiesce` on its local port.

For a [manual schema change](../../../../../docs/conventions/data/schema-transitions.md),
the operator backs up the host and agent databases during downtime.

The host LaunchAgent's `ProgramArguments` are derived state, never carried from an older release.
The target release re-renders the installed host plist with its `render_host_plist` and its host
command line (`build_arg_parser` in `host_runtime/__main__.py`). It keeps the config path, the
environment and every per-host flag that command line accepts. It drops and reports the flags it no
longer knows (`host_plist.dropped_args`) and parses the result, parse only. A value the target
rejects, or an installed plist that is not the `node_entry.py --home --config` form, fails prepare
before anything changes. launchd runs a job with the arguments it loaded, not those in the plist
file, so a restart by signal keeps stale ones.

The peer fleet deploy (`python -m scripts.host_ops.host_deploy fleet`, see the
[runbook](../../../../../docs/conventions/runbook.md#updating-a-networked-cluster)) derives the host
plist inside prepare: the staged release checks that it can read the host bootstrap and
Agent registry, then its `host preflight` writes `state/deploy-runs/<release>.host.plist`
with the installed interpreter and `PATH` and validates the rendered host, web and installed
sidecar unit specs. Agent provider settings are validated by the runtime. The
updater renders and installs every unit spec through `ProcessSupervisor` and the release's
entrypoints after the flip and reloads each
installed release LaunchAgent through `bootout` and `bootstrap`. Before acknowledging a
healthy cutover, it verifies the Agent Host commit, checks sidecar startup and requires Web's
loopback `/login` to return 200 from the target release's Web process. A failed check leaves the pointers and unit files
as they are and reports the services restarted so far; nothing is restored.

## Imported legacy Agent numbers

The `legacy_aliases` registry document is a plain JSON list of `{alias, agent}`
entries, for example:

```json
[
  {"alias": 17, "agent": "<Agent UUIDv7>"}
]
```

It includes each legacy `agents` row, including hidden Agents, without their
private contents. Each alias and each Agent UUID appears at most once. When the
registry carries `agent_numbering`, the greatest alias must fit within its
`frozen_maximum`. A Node validates these facts before activating configured
Agents.

The table is ordinary unsigned data. No signature, operator key or committed
payload digest is involved. Provide the list as `legacy_aliases` in a full
`host.json` for the startup import, or edit the `legacy_aliases` row of
`host_registry_documents` in `state/host.db` while the host is stopped. Adding,
correcting or removing an entry and restarting applies the change, so the table
can be maintained by hand.

The operator CLI resolves numbers through the authenticated Node gateway. The
SDK uses the same table after authenticating the local tool process.

## Managed SDK births

A local active Agent (or any spawned child Agent) with an active tool claim
(unless `agents.spawn` is in `sdk_disable`) can call `meiva.agents.spawn` or
`spawn_agent`. The host derives local templates directly from configured node
executables (`claude`, `codex`, `antigravity`) and shared `workspace_root`. Every fresh SDK spawn
requires an explicit model. If the caller omits the harness, the host infers
it from known model families (`claude*`, `gpt-*` / `o1*` / `o3*` / `o4*`,
`gemini*`) or defaults to the parent's harness; a caller can select any
configured harness explicitly. No birth permit or `sdk_parents` list restricts
spawning across configured harnesses.
Birth uses the existing durable reservation. The new Agent uses its own workspace under `workspace_root` and a fresh
provider session under OS `$HOME`. The default visibility is private to the Agent directory,
with visibility in the live Chat roster controlled by `display_to_user`; the operator roster
(`/host-local/roster`, `meiva agents ls`) lists hidden workers too and reports the flag.

The registry's `agent_numbering` binds the acknowledged legacy high-water mark
and disjoint slots. A wholly new cluster declares the empty source's SHA-256
and maximum zero. A cluster carrying forward a frozen legacy maximum may use
it without attaching legacy history or alias data to the active host. When
present, the legacy Agent alias table's greatest number must fit within the
`agent_numbering` frozen maximum. The local node persists the number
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


## Peer API

Add `routes` with `agent` and `host_node` for each remote Agent the node needs
to route to. The optional `peer` section has a separate `port`,
`cluster_token_file` and `endpoints`. The cluster token file is required: it
holds the one random bearer token every Node of the cluster shares (32 to 256
URL-safe characters, mode `0600`, inside the node home). The peer listener
answers every peer route except `/healthz` with `401` unless the request carries
`Authorization: Bearer <token>`, and every outgoing peer call sends it together
with `X-Meiva-Peer-Host: <local node>`. A host with a `peer` section and no
`cluster_token_file`, or an unreadable token file, refuses to start (see
[Live operator relay between host nodes](#live-operator-relay-between-host-nodes)).
The peer listener binds `127.0.0.1` by default. Each `endpoints` key is a host
name, and its value is that host's peer listener base HTTP(S) URL; known hosts
are `{node} ∪ endpoints`.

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
operator grant. The body names the sending host, and the destination requires it
to be another known host (`{node} ∪ peer.endpoints`, `403` otherwise). The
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
child's UUID and number; the child's registry host stays on the Node that hosts it.

## Schedules

The host runs one schedule engine (`services/agent_runner/agent_host/invocation/host_schedules/`)
as a task of the host process. Its decision record is
[the host schedule engine](../../../../../docs/decisions/agents/scheduling/2026-12-18-host-schedule-engine.md).
There is nothing to enable or approve: no `host.json` key and no registry field configures a
schedule.

- **Where schedules live.** An Agent's schedule is a row in that Agent's `agent.db`; it only sends
  a message from the Agent and travels with it. A node schedule is a row in `state/host.db`; it
  sends a message to any Agent as `machine-schedule:<node>` or runs a Python script. The
  engine is the only writer. The CLI, the web Schedules view, `/mcp` and `meiva.schedules` all
  call it.
- **Firing.** A fire hands the message to its target, then advances the cursor. A catch-up after
  downtime fires one slot, not every missed one. A refused fire (a frozen or inactive target)
  becomes the schedule's `last_error`; the next slot fires as usual. A message goes through the
  owner's outbox (the node outbox in `host.db` for a node schedule or a script's send), which
  delivers it to the target's host, local or remote, once per slot.
- **Scripts.** A node script runs with the interpreter that started the host, in
  `state/node-schedules/<id>/`, with the host's allowlisted schedule environment and `TZ` set to
  the schedule's zone (`MEIVA_SCHEDULE_ID` names the schedule). A run never outlives the host: a
  host stop or start kills a still-running process group and records the run `interrupted`.
  A failed run's error, which is also the schedule's `last_error`, carries the last lines the
  script printed to `latest.log` (bounded), so a traceback names the cause.
  There is no re-adoption and no outcome file.
- **Built-ins.** At start, before the engine, the host reconciles the release's
  `schedules/manifest.json` into `host.db`: a missing built-in is created disabled in the host's
  system zone, an existing one gets the release's description, trigger and timeout and keeps its
  enabled state, and one the release dropped is deleted. A built-in's run reads its script from
  the release the host loaded (`script_ref` `builtin:<name>`). See
  [the schedules README](../../../../../schedules/README.md#how-built-ins-get-created).
- **The host SDK.** The host SDK Unix socket authenticates a script's process and its descendants
  only while the engine reports that run's slot as running. A script may message any Agent this
  host runs through `meiva.agents.send_message`; each call uses a key derived from the schedule,
  its slot and the call's ordinal, so a retry after a lost response reuses the committed receipt.
  An Agent number this host does not run is refused. A script does not read the cluster
  directory or the other schedules.
- **Time zone.** Every row stores an IANA zone. A schedule created without one takes the host's
  system zone; creation fails when the system zone has no IANA name.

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
exclusive host custody, verify the current registry host, a completed source
turn, and the absence of a retained provider writer or later inbox entries.
Keep a backup of the configuration and the Agent journal.

Configure the target `harness`, explicit `model`, and applicable
`reasoning_effort`. Set `external_handoff` on the same Agent entry with:

- `from_harness` and, for a custom source profile, its exact
  `from_provider_home`. Otherwise the host uses the existing Node default for
  the source harness.
- `inbox_id`, `session_id`, and `provider_turn_id` from the
  committed source turn and its receipt.
- `result_sha256`, the SHA-256 of that turn's `HostTurnResult.model_dump_json()`
  encoded as UTF-8.
- `alias`, when available, matched against the configured legacy Agent alias table.

Keep the existing Agent host_node, workspace, and common SDK authorization.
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
foreground receipt. Its proved background publications are agent publications,
so they count as unread like any reply.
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

The internal `interrupt_unknown_agy_turn` function requires the writable Agent,
the exact inbox operation and receipt, writer reservation, and previously
confirmed Antigravity session. Unconfirmed background work blocks this action.
The function records `failed / interrupted` and releases that writer in the
same transaction. The interruption describes the
host-side execution and preserves the provider record and original inbox
receipt. The next input uses the usual previous completed session and inbox
cursor. Reusing the original operation key still returns its original receipt.

### Files linked in a Chat reply

A Chat file request carries the original Markdown
link destination, and its source item ID. The operator relay requires workspace
file permission and permission to read the source. Sources include visible
assistant publications and the current workspace documents. The source must
contain the requested link. A nested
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
