# Runtime model

## Hosts, services, prod, and dev clone paths

Current topology and authority have component authorities:

| Topic | Authority |
|---|---|
| Host state: `state/host.db` and one `state/agents/<uuid>/agent.db` per agent (SQLite, WAL) | [Peer-owned runners and per-agent storage](../future/runner-local-authority.md) |
| Peer reachability and credentials across the four-Mac tailnet | [Reachability and credentials](data/reachability-and-credentials.md) |
| Backup and recovery of the SQLite databases | [Disaster recovery](data/disaster-recovery.md) |
| What belongs in `host.json` and what in SQLite | [Where Agent Host data lives](data/host-state-placement.md) |
| Agent checkpoint persistence and crash replay | [Agent Runtime](../../agent/docs/agent-runtime/agent-runtime.md) |

The legacy cluster lifecycle CLI that initialized and started homes was retired.
Hosts are deployed by the agent-host deployer
(`python -m scripts.host_ops.host_deploy --help`; see
[Updating a networked cluster](#updating-a-networked-cluster)). Use the
[deployment capability](../../.agents/skills/meiva-guide/deploy/SKILL.md) for the
installation sequence.

Checkpoint schema admission belongs to [agent infrastructure](../../agent/docs/infra.md).
For an upstream checkpoint dependency change, follow the
checkpoint migration rule.
The interval's replay contract belongs to the agent startup authority above; its
operator verification protocol remains
[checkpoint interval canary](agents/checkpoint-interval-canary.md).

Peers authenticate with the shared cluster bearer token and the operator's CLI
and UI with a local bearer token
([reachability and credentials](data/reachability-and-credentials.md)).
After a credential leak follow [credential rotation](#credential-rotation).

Host, web and sidecar processes are launchd LaunchAgents. `host_deploy` renders
every unit spec (host, web and every installed managed sidecar) from one table
and installs the specs through `ProcessSupervisor`; it copies the release
entrypoints and reloads the installed units. External bridge jobs keep their
own plists. Persistent PTYs have separate custody. See
[host and web release lifecycle](#host-and-web-release-lifecycle).
CI provisions a separate isolated test surface; neither tests nor build
tooling may target a production home. See [CI](#ci-continuous-integration).

prod runtime and dev workspace are split at the filesystem level:

| Path | Role | Notes |
|---|---|---|
| `<host_home>/current` (default `~/.meiva/host/current`) | **prod** — the release the host and its sidecars run, a link to `<host_home>/releases/<release_id>` | not a git working tree; upgrades go through the agent-host deployer ([Updating a networked cluster](#updating-a-networked-cluster)) |
| `<development-checkout>/` | **dev clone** — root of worktree-driven development; dev worktrees live under `.worktrees/<task>/` (made by `scripts/setup-worktree.sh <task>`) or `.claude/worktrees/<task>/` (Claude Code's native worktree tool; complete it with `scripts/setup-worktree.sh` inside it) | freely checkout any branch, decoupled from prod |

### Worktree uv iron rule (Tasks #1572, #5638)

An editable install targets a virtualenv, not the shell's current directory.
Use the checkout's own real `.venv`, clear inherited `VIRTUAL_ENV`, and run
`guard_editable_venv.py` before dependency operations as described in
[development setup](dev-setup.md#development-in-a-worktree) and
[testing environment](testing.md#environment). The
[editable-install guard](../../cli/commands/docs/editable-install-guard.md)
owns exact-root validation and explicit repair; ordinary startup does not
permit changing another checkout's installation.

Before removing a worktree, establish that it has no live users and that no
needed stable virtualenv points at its source. Follow the
[contributor cleanup boundary](../contributing.md#submit-the-pr);
preserve the checkout if ownership cannot be established. The escaped defect
is recorded in [the editable-pointer incident](../postmortems/0006-an-editable-install-is-a-cross-checkout-pointer.md).

### Manual editable-install recovery

Use the [editable-install guard](../../cli/commands/docs/editable-install-guard.md)
from the affected stable checkout, then recheck both editable records before
removing a worktree. [Development setup](dev-setup.md#development-in-a-worktree)
owns environment isolation and dependency commands.

Runtime facts needed to choose the checkout and operation have component authorities:

| Question | Current authority |
|---|---|
| Which home a CLI may operate, and which checkout may operate it | [Paths](../../base/paths/docs/paths.md) |
| Which checkout supplies the CLI and Python installation | [Python installation](../../cli/docs/python-install.md) |
| External agent skill ownership and update | [Extension commands](../../cli/commands/extensions/docs/extensions.md) |
| Schedule source, provisioning and stored-script verification | [Schedules](../../schedules/README.md) |

Use the [deployment capability](../../meiva_builtins/skills/platform/meiva-guide/deploy/SKILL.md)
for a new unit and the [operations capability](../../meiva_builtins/skills/platform/meiva-guide/operations/SKILL.md)
for an existing cluster. Development preparation and a repository merge do not
authorize a runtime rollout.

## $MEIVA_HOME, installed packages, and node capabilities

The `$MEIVA_HOME` directory tree, the `meiva skill` / `meiva mcp` command surface, and the
capability -> service model are structure, not procedure. They live in the OKF
nodes of the packages that own the code:

| What | Node |
|---|---|
| `$MEIVA_HOME` layout, what derives from the home | `base/paths/docs/paths.md` |
| `meiva skill` / `mcp` verbs, MCP merge layers, secret channel | `cli/commands/extensions/docs/extensions.md` |
| machine name, capability set, `machines` table, spawn-target 400 invariant | `base/cluster/machine/docs/machine.md` |
| which services each capability contributes | `services/docs/services.md` |

Two operational consequences worth stating here:

- **Installs are per machine.** To install somewhere else, spawn an agent there
  (`meiva.agents.spawn(machine=...)`); nothing is pushed from the cluster.
- Per-host inventory (tailnet addresses, SSH key paths) is
  operator-specific and belongs in your own deployment notes, not here.

## Long-running processes: one service per session

Launchd owns the host process, the loopback web server and the managed sidecars;
`host_deploy` renders and installs their plists from its unit-spec table (an
installed sidecar plist marks the sidecars a host runs, and the renderer
replaces it), copies the release entrypoints, and reloads the installed units.
Their labels and logs are described under
[Is this process supervised, and by which home?](#is-this-process-supervised-and-by-which-home).
Persistent interactive shells use the
[PTY generation boundary](../../base/sessions/pty/docs/generation-boundary.md).
When stopping an older release, verify the actual native inventory as well as
the desired roster; configuration alone is not evidence of termination.

See [the service domain](../../services/docs/services.md) for the component
roster.


The Agent Host browser port preserves the browser `Host` while proxying to the
loopback Next.js server, so the frontend CSP derives the same host that its API
client uses. A TLS or reverse proxy in front of it must overwrite
`X-Forwarded-Host` and `X-Forwarded-Proto` with the public browser origin; the
host relays those headers only when present. Use lowercase `http` or `https`
for `X-Forwarded-Proto`; the frontend normalizes other casing before deriving
its CSP origin. The host also relays the frontend CSP and static
browser-security headers to the public response.

#### Optional HTTPS browser entries

See [single-origin browser entry](../../scripts/host_ops/docs/single-origin.md)
for the public entry and `--browser-origin <origin>` (one or several in the
Agent Host launch arguments).

### Backup and recovery posture

Recovery rests on SQLite copies of `state/host.db` and each `state/agents/<uuid>/agent.db`:
operator-made online-backup copies kept on other cluster Macs; an update takes none. There is no automated backup schedule, no
off-site copy managed by Meiva, and no point-in-time recovery. Never state a
recovery point newer than the last copy that passed a scratch restore. See
[disaster recovery](data/disaster-recovery.md).

Application service commands, admitted PATH and process ancestry belong to the
deployment's launchd plists and release entrypoints.
Enumerate persistent shells through
`meiva.shell.sessions.list()` (SDK; there is no CLI verb for it). Idle and paused agent identities remain durable even when
no active turn task is running; see [agent runtime](../../agent/docs/agent-runtime/agent-runtime.md).

PTY closure is best effort: known shell sessions close with bounded signals;
background or detached processes can remain. Known job leftovers are diagnostic.
Inspect residual processes and OS stalls before explicit operational action;
there is no automatic host-wide kill or reboot. See the
[closure decision](../decisions/runtime/processes/sessions/2026-10-07-pty-best-effort-closure.md).

### Emergency PTY allocation freeze

See [PTY allocation operations](../../base/sessions/pty/docs/operations.md) for
freeze, resume and marker repair, including the schedule-generation effect.

For a bounded host cleanup, keep the order explicit:

1. Stop or fence every reconciler that can create replacement sessions; this is
   required before freeze when the cleanup must be selective.
2. Freeze allocation and retain the returned generation token.
3. Snapshot the official PTY inventory and the durable desired state that will
   be rebuilt.
4. Terminate only the selected sessions through the identity-aware PTY API.
5. Verify that no later session start crossed the freeze boundary.
6. Rebuild the selected durable state.
7. Resume with the exact freeze token, then restore controllers one at a time;
   restore any capacity guard last.

### Shared browser (`browser` service)

See [component operations](../../services/desktop/browser/docs/operations.md).

### Deployment footprint & memory

Meiva keeps its state in SQLite (WAL) files, with LangGraph checkpoints in each
agent's `agent.db`, and a Next.js frontend. One agent-host daemon shares process-wide
infrastructure while per-agent model/runtime caches remain bounded.

- **Agent host** runs local agents as asyncio tasks with a concurrency limit.
  An idle identity has no active task. Model objects may remain in the bounded
  cache; eviction does not delete identity or checkpoint state. Disposable
  execution children and persistent PTY shells have separate resource costs.
  There is no runner-mode toggle or individual agent process to maintain.
- **No database server to size** — every host (and each dev worktree) opens its own
  SQLite files in-process, so the data plane adds no daemon and no per-cluster
  memory tax that compounds with fleet size.
- **Shared browser, not one Chrome per agent** — the `browser` service
  above owns ONE headed Chrome + ONE
  `chrome-devtools-mcp` upstream, multiplexed to every agent over a Unix
  socket, instead of spawning a browser (and its CDP collector buffers) per
  agent that touches `meiva.mcps.chrome.*`.
- **Lazy MCP connections** — the per-agent MCP daemon subprocess boots at
  agent start (its cold start is overlapped with the rest of boot — see
  warm-up above), but it does not eagerly connect to every configured MCP
  server: each server connection opens only on that tool's first call, and the
  tool schema itself is cached on disk for 24h so repeat discovery costs no
  round trip. [`docs/mcps/mcps.md`](../mcps/mcps.md).
- **Small per-agent connection budget** — each agent opens its own `agent.db` with a
  bounded number of SQLite connections, written through the agent host as the sole
  writer, so no connection pooler or network database sits in the path.

None of this claims memory stops mattering — it is the honest current floor.
The next limit is the rate and cost of model turns driven by actual work.

### Start / check / restart

The legacy cluster lifecycle CLI that initialized, started, checked, stopped,
restarted and destroyed a home (its `init`, `start`, `status`, `stop`, `restart`,
`converge` and `cluster` verbs) was retired, together with the health-probe and
boot-autostart jobs whose payloads ran those verbs. A host's agent host is now
staged and activated by the agent-host deployer; see
[Updating a networked cluster](#updating-a-networked-cluster).
`python -m scripts.host_ops.host_deploy status` prints a host's current and previous
host and web releases.

`host_deploy` renders every host, web and installed managed-sidecar plist from
one unit-spec table. The `browser` and `computer-mcp` specs always carry
`--machine-name <node>`; the `embeddinggemma` and `memory-indexer` specs always
carry `--credentials-file <absolute path>` (from `host.json` `credentials_file`)
and `--require-api-key`. A spec whose required input is missing fails prepare
and activation before any service restarts. The renderer replaces hand-written
sidecar plists; the final migration re-renders them.

### Updating a networked cluster

Hosts are deployed by the agent-host deployer in `scripts/host_ops/host_deploy/`.
One command, run on the controller (macmini), deploys every host named in the fleet deploy
config (`~/.meiva/fleet-deploy.json`) in parallel through each host's peer API, the
controller's own host included. No host is reached over ssh:

```bash
python -m scripts.host_ops.host_deploy fleet --ref <sha>
```

The fleet config holds `controller_home` and a `hosts` map. Each host can override its
`node_name`, `peer_url`, `drain_timeout_s`, `health_timeout_s`, `web_health_timeout_s` or
`force`. An optional `name` must match the map key. Each peer uses its own `host.json`
deploy settings and renders its installed units.

Every host prepares while serving. It fetches and builds the release, checks that the
host bootstrap and Agent registry can be read, and runs the staged release's
`host preflight` to derive and validate the host plist. Agent provider settings are checked
by the host runtime. An external Agent with an unavailable executable, workspace or
provider home stays offline and logs the cause. If any prepare fails, nothing switches.
Each host then switches `current` and reloads the installed release LaunchAgents
(Agent Host, Web, repo-backed sidecars and installed `io.meiva.bridge.*` jobs launched
through this host's `node_entry.py`) on every release, including a release with no
service source changes. The updater checks the host's expected commit, waits for the
sidecars to run, and verifies each bridge's new launchd PID and release interpreter
path. It checks that the bridge entry module imports without contacting the desktop
app or network. Web must return HTTP 200 from loopback `/login` (default
`http://127.0.0.1:8290/login`). It also verifies that the Web LaunchAgent owns that listener
and its working directory is the target release's `ui/web`. The public Cloudflare Access
redirect can answer before reaching the host.

Each host reports `active` or `failed` itself, and the controller reads that report. A
host that passes every check above prunes old releases locally and keeps `current` and
`previous`. **A failed update stops where it is.** Nothing in the repository restores the
previous release: no rollback, no commit window and no database backup. The command prints each
host's state (outcome, message, `current`, `previous`, the services restarted so far and the
service that failed), exits nonzero with **FLEET UPDATE INCOMPLETE**, and leaves `previous` and
the retained release directories as plain data. A host whose state cannot be read is reported
as unconfirmed; the updater keeps running there, so read it again with `status` and
`inspect <release>` on that host. The other hosts are not touched by a failure on one host, so the
fleet can be mixed-version until the operator repairs it.

Manual recovery is an out-of-repo procedure on the failed host: read
`state/deploy-runs/<release>.json`, point `current` back at the `previous` release,
restore `bin/*_entry.py` and the derived host plist (`state/deploy-runs/<previous>.host.plist`)
from that release, reload each unit with `launchctl bootout` and `bootstrap`, and restart the host
process (a failed update can leave the old host quiesced). A schema-changing release needs
the matching database copy taken before the update; see
[disaster recovery](data/disaster-recovery.md). When going back to a release from before the
attached-home bridge pairing change, also put back the bridge LaunchAgent plist saved before the
update: the current plist passes `--binding-id` and `--pairing-file`, which older bridge CLIs
reject.

**Do not re-prepare a SHA that is already running on any selected host.** The
prepare step replaces that release directory in place. Resolve a failed host before
attempting another update. If prepare runs out of space, free space outside the release tree
and try again.

Every release reloads sidecars, including `pty-sessions` where installed.
Open tool connections can be interrupted and PTY sessions end on update.
The controller's activation wait can expire before all serial unit reload
timeouts are exhausted. For a host configured with 120 seconds to drain,
180 seconds for host health and 30 seconds for Web, the controller budget is
390 seconds. Quiesce can report `drained=false` with HTTP 200 and the updater
can still proceed with activation.

The rollout runs in its own session and writes its relayed output to
`<controller_home>/state/deploy-runs/fleet-<UTC stamp>.log`. It survives the
controller's host restarting. A single host can use `host stage`
and `host activate`. A prepared fleet release uses the same
cutover and local acceptance on this path
(`python -m scripts.host_ops.host_deploy --help`). Merging a PR does not deploy it.

Use `meiva stop` to unload the local host job and wait for it to exit.
`meiva start` loads the installed job for the current release and checks the
host and browser health endpoints. Both commands leave sidecars running.

#### Rolling back before durable harness handoffs

When rolling back to `ed5521a3b3` or an earlier release with the same pin and turn-result
schema, stop the host and take SQLite backups before editing its state. Strip the new
JSON keys before starting the old release. Ordinary rows with a readable model pin
retain their stored bytes. Run this on `state/runtime-overrides.sqlite3` if present to
cover applied pins and queued restarts. The old pin reader also requires an explicit model. When a pin used
the harness default (JSON `model: null`), clear that pin so the old host can use its
configured model. A queued restart keeps its own explicit target model.

```sql
BEGIN IMMEDIATE;

UPDATE host_runtime_overrides
SET pin = json_remove(
    pin,
    '$.quota_transition.inbox_id', '$.quota_transition.wake',
    '$.pin.quota_transition.inbox_id', '$.pin.quota_transition.wake',
    '$.restart.transition.inbox_id', '$.restart.transition.wake'
)
WHERE json_type(pin, '$.quota_transition.inbox_id') IS NOT NULL
   OR json_type(pin, '$.quota_transition.wake') IS NOT NULL
   OR json_type(pin, '$.pin.quota_transition.inbox_id') IS NOT NULL
   OR json_type(pin, '$.pin.quota_transition.wake') IS NOT NULL
   OR json_type(pin, '$.restart.transition.inbox_id') IS NOT NULL
   OR json_type(pin, '$.restart.transition.wake') IS NOT NULL;

UPDATE host_runtime_overrides
SET pin = CASE
    WHEN json_type(pin, '$.model') = 'null' THEN NULL
    ELSE json_set(pin, '$.pin', NULL)
END
WHERE json_type(pin, '$.model') = 'null'
   OR json_type(pin, '$.pin.model') = 'null';

COMMIT;
```

Run this on each `state/agents/<uuid>/agent.db` that has a `host_turns` table. The SQL
removes the handoff ID from results that carry one and cleans up skill recommendation
and visibility flags in rows written by earlier builds. Current ordinary turn results
omit both flags. The visibility correction is queued in the settlement transaction,
and the host keeps skill recommendations in the live external session's state.

```sql
UPDATE host_turns
SET result_json = json_remove(
    result_json, '$.handoff_inbox_id', '$.recommended_skills', '$.invalid_visibility'
)
WHERE json_type(result_json, '$.handoff_inbox_id') IS NOT NULL
   OR json_type(result_json, '$.recommended_skills') IS NOT NULL
   OR json_type(result_json, '$.invalid_visibility') IS NOT NULL;
```

The inbox retains the predecessor's letter. The rolled-back release resumes its own
harness behavior using the remaining pin and turn data.

### Remote loops and deleting archives

`ssh` reads stdin and swallows the rest of a pipeline's input: in a `while read` loop or any
pipeline, use `ssh -n`. Before deleting anything archived (a backup, a workspace, a release),
verify the archive end to end: it opens, its contents match the source, and a restore path is
named. Prefer the least destructive option, and delete only what you have verified.

### Agent continuation after a provider error

One permanent provider rejection suppresses background wakes. Fix the provider
account or configuration, then send the affected agent a fresh message.
There is no balance-gated billing batch command or permanent-error restart loop.
Unknown code execution is never automatically replayed. Interrupted strong
cancel, compact or restart receipts may remain held and require inspection.

## Private-network deployment (phone / multi-device access)

Each host serves its API and web console on the single origin `:8280` (the
Agent Host browser port); the Next.js app binds loopback `:8290` only and is
reachable through that reverse proxy. Any device on the tailnet (the four Macs,
a phone) reaches the host at its tailnet address. The access model below is the
authoritative description of ports and trust boundary.

### Access model — tailnet reachability + authenticated peers

The cluster is a trusted personal group of four Macs on one Tailscale tailnet
(`macbook-air`, `macmini`, `company-air`, `company-mini`); the hosts and the user's
own devices (laptop, phone) are **one trust group**. Public ingress is outside
Meiva since #10182: a public HTTPS entry, when configured, is external
infrastructure (for example a tunnel or reverse proxy, with network tools kept
out of the repository). Reachability is not trust: peers authenticate with the
shared cluster bearer token and every operator route requires a bearer token
([reachability and credentials](data/reachability-and-credentials.md)). The user
opens the UI / API at a host's tailnet DNS name (prefer it over a raw `100.x` IP:
IPv6-only carrier networks NAT64-synthesize IPv4 literals and the request never
enters the tunnel):

- `http://<host>:8280` — host API and web console

The tailnet's WireGuard encryption carries every cross-host path, so there is no
separate transport-encryption declaration. Cookie-authenticated state changes
reject a present, non-allowlisted `Origin`; `--browser-origin` in the Agent Host
launch arguments admits browser origins.

## Credential rotation

Operator bearer tokens live in the host's private token file; rotate one by writing a new random
value (at least 32 bytes, mode `0600`) and restarting the host. A leaked shared cluster token is
rotated by writing the same new random value to every host's `cluster-token` file (mode `0600`)
and restarting each host; there is no signed membership to revoke (see
[reachability and credentials](data/reachability-and-credentials.md)).

**Provider API key rotation** — mint the new key in each console, then update its
`NAME=value` line in the host credentials file named by `host.json`
(`credentials_file`; mode `0600`, owned by the host user). The host reads that
file once at boot and the `embeddinggemma`/`memory-indexer` sidecars read it when
they start, so a running process keeps the old key until it restarts; restart
the sidecar too when it uses the rotated key:

| Credential name | Console |
|---|---|
| `ANTHROPIC_API_KEY` | console.anthropic.com -> API keys |
| `OPENAI_API_KEY` | platform.openai.com -> API keys |
| `GEMINI_API_KEY` | aistudio.google.com -> API keys |
| `DEEPSEEK_API_KEY` | platform.deepseek.com -> API keys |
| `GLM_API_KEY` | open.bigmodel.cn -> API keys |
| `MOONSHOT_API_KEY` | platform.moonshot.cn -> API keys |
| `MIMO_API_KEY` | this provider's own developer console |
| `DASHSCOPE_API_KEY` | bailian.console.aliyun.com -> API-KEY |
| `TYPESAFE_API_KEY` | TypeSafe console -> API keys (Jev decision models) |
| `LIQUID_API_KEY` | console.liquid.ai -> Dashboard -> API Keys (Liquid d1 decision models) |
| `BASETEN_API_KEY` | app.baseten.co -> Settings -> API keys (Baseten bison-1 decision model) |
| `NACE_API_KEY` | console.nace.ai -> API Keys (Nace Drex decision models) |
| `BRAVE_API_KEY` | api-dashboard.search.brave.com |
| `JINA_API_KEY` | jina.ai -> API keys |
| `MEIVA_EMBEDDINGGEMMA_API_KEY` | the operator-chosen bearer token for the EmbeddingGemma sidecar |

Not automated: each is a manual console visit, and several have no
programmatic rotation API at all.

## Code flow & Events

Events are local log lines: see
[base.telemetry](../../base/telemetry/README.md). Interrupt and control belong to [the agent graph](../../agent/graph/docs/graph.md).

### Exec run-directory hygiene

`run/exec/<agent>/` holds one request and one result file for each running exec.
The launching client deletes its exact request and result paths once the exec's
process group is closed. The agent host does not clear the shared tree at
startup: independent clients can still own live envelopes while it starts. Its
instance lock does not cover those clients.

An abruptly killed client can leave files behind. Allocating another request for
the same agent prunes result and atomic temporary files older than one hour; it
retains request evidence. Requests and unused agent directories have no
complete automatic collector. Manual recovery must first establish that no
client or run uses this home. Stopping the agent host does not prove the shared
tree is unused. Removing a live envelope fails its exec.



## Resource oversight

Resource oversight is the **cluster-operator agent's judgment**
(user ruling 2026-08-19), never a hardcoded limit in framework code: whether a
saturated box is a runaway or a PyTorch job doing exactly what it was asked
depends on machine specs and co-tenancy, which the kernel cannot know. The
same boundary is why `execute_code` has no compute budget (issue #45). The
operator reads error and warning volume in each host's log and host utilization
with the OS tools, identifies the consumer, then investigates, releases agent
runtime resources to shed load, or tells the user — and sometimes concludes the
machine is busy for a good reason and does nothing.

## Logging / diagnostics

Where to look when something went wrong, in this order (the
[troubleshooting skill](../../meiva_builtins/skills/platform/meiva-guide/troubleshooting/SKILL.md)
has the commands). Every surface is a file on the host that runs the agent or service.

| Question | Surface |
|---|---|
| what the host did, for one agent or one turn | `<host home>/logs/host.jsonl` on that host (`~/.meiva/host/logs/host.jsonl`): one JSON object per line, `ts` in UTC, filter by `agent`, `trace_id` or `level`; rotated at 20 MB, ten files, 14 days. Audit events are durable in each agent's `agent.db` |
| raw session stdout (shells / daemons / schedules) | `$MEIVA_HOME/logs/<session-name>.out.log` on that machine; local cleanup uses the family tiers below |
| what did daemon X do, including DEBUG | `$MEIVA_HOME/logs/<name>.log` on that machine (JSONL, rotated 100MB / 7 days; rotations are named by their start time, lines carry the machine's local time) |
| the old local event mirror | `$MEIVA_HOME/logs/events-*.jsonl` is no longer written, pruned or replayed; an operator can delete the leftover files by hand |
| why did a daemon vanish | its log file: a daemon logs the traceback of the failure that ended it before it exits |
| an agent's exec subprocesses | `$MEIVA_HOME/logs/agent-{N}.log` (every exec subprocess of the agent appends) |

### Is this process supervised, and by which home?

A pid does not say who will restart it, and a service that answers on its port can
be one launchd has never heard of. Read the installed launchd jobs rather than
the command line:

1. **Ask launchd.** Managed jobs are LaunchAgents installed under
   `~/Library/LaunchAgents/`: `io.meiva.host.<node>` (Agent Host),
   `io.meiva.web.<node>` (loopback web server),
   `io.meiva.host.<node>.sidecar.<kind>` (managed sidecars), and
   `io.meiva.bridge.*` (external bridge jobs). `launchctl print gui/<uid>/<label>`
   prints the loaded job's pid and program arguments; `launchctl list | grep io.meiva`
   names the loaded labels. Host plists launch
   `<host_home>/bin/node_entry.py --home <host_home> --config <config>`; web
   plists launch `<host_home>/bin/web_entry.py --home <host_home> --port <port>
   --gateway-port <port> --host <host>` (with optional `--node-bin`). Both
   resolve `<host_home>/current` at exec, so the plist arguments do not name the
   release. Identify the release with `readlink <host_home>/current` or
   `host_deploy status`.

   ```bash
   launchctl print "gui/$(id -u)/io.meiva.host.<node>" | grep -E 'pid =|program ='
   readlink ~/.meiva/host/current
   ```

2. **No claim: walk the parents.** A child of a managed job is not itself a
   launchd job, and launchd restarts jobs, not their grandchildren. Reaching a
   managed host, web or sidecar job is what makes a process supervised; reaching
   pid 1 below it means it left the tree.

   ```bash
   pid=<pid>; while ps -o pid=,ppid=,command= -p "$pid" >/dev/null 2>&1; do
     ps -o pid=,ppid=,command= -p "$pid" | cut -c1-110
     parent=$(ps -o ppid= -p "$pid" | tr -d ' ')
     [ -z "$parent" ] || [ "$parent" = 1 ] && break
     pid=$parent
   done
   ```

3. **Neither: nothing will restart it.** Then find what it belongs to instead of
   guessing from its name: `lsof -a -p <pid> -d cwd -Fn` gives the working
   directory, and `lsof -p <pid> | grep '\.meiva/'` the home it reads and writes.
   A `launchctl list` entry means launchd owns it, not the host runtime.

**Which observation settles it is a restart, not a reading.** A service started
by hand with `nohup` serves traffic exactly like the launchd job on that node
and no installed plist names its pid; only a `meiva stop`/`meiva start` or
`host_deploy` activation shows whether the launchd job restarts it. A
hand-started process is never adopted, and `meiva stop` does not stop it: it
unloads the launchd job and waits for that job's PID only. Find the hand-started
process's PID (`lsof -nP -iTCP:<port> -sTCP:LISTEN`) and terminate it explicitly
before `meiva start`.

### Local log rotation and retention

See [component operations](../../cli/commands/observability/docs/log-maintenance.md).

## Git hooks: pre-commit / pre-push

On development clones, prefer installing from the **main clone**, using its
stable `.venv`:

```bash
.venv/bin/pre-commit install --hook-type pre-commit --hook-type pre-push --hook-type commit-msg
```

When the main clone uses a protected runtime venv without pre-commit, use a
stable user-level runner instead; run the install command from the main clone:

```bash
env -u VIRTUAL_ENV uv tool install pre-commit
~/.local/bin/pre-commit install --hook-type pre-commit --hook-type pre-push --hook-type commit-msg
```

`git rebase --continue` never runs the commit hook, so a conflict resolved with the
markers left in is committed silently (2026-10-21, #6551/#5494) — and the stock
`check-merge-conflict` returns 0 unless the repository is *mid*-merge, so it never
saw it either. One rule, one gate: `check-committed-merge-conflict` is that same
hook with `--assume-in-merge`, declared for the push stage, so a tree carrying
markers cannot leave the machine however it was built.

Push with `scripts/hooks/push.sh` when the hook output can be large. OpenSSH sets
`O_NONBLOCK` on an inherited stdio pipe for the whole push, so
`git push 2>&1 | tail` makes pre-commit's captured output fail with
`BlockingIOError` and the push aborts after the hooks already ran; a regular file
never blocks, and the wrapper redirects there and retries once. Bypassing with
`--no-verify` is not a repair.

The configuration also makes plain `pre-commit install` install the configured stages.
Never install from an ephemeral worktree: all worktrees of a clone share
`git rev-parse --git-common-dir`'s `hooks/` directory, and pre-commit writes the
installing interpreter's absolute path into `INSTALL_PYTHON`. Deleting that
worktree leaves a dead pointer. `scripts/setup-worktree.sh` checks the shared
installation (`check_git_hooks.py --strict`: a problem stops the bootstrap) without rewriting hooks or `core.hooksPath`. Before deleting a
worktree, inspect the shared hooks' `INSTALL_PYTHON` values (pre-commit, pre-push and
commit-msg) and reinstall from the main clone if any points into the worktree.

The fast `check-git-hooks-install` commit hook checks the shared pre-commit, pre-push and
commit-msg hooks and reports every problem: a hook is missing, unmanaged,
non-executable, dispatches the wrong stage, is redirected by `core.hooksPath`, or
points at a missing/non-executable interpreter or a disposable `worktrees/` or
`.worktrees/` path. Executable Python paths in stable user-level uv tool
installations pass. It prints the repair commands and passes: v1 is warn-only so
hook rollout does not block commits; CI independently enforces the checks.
Review any `core.hooksPath` override before removing it and installing.

Local hooks are split by cost, and the split is the whole budget mechanism:
the commit stage should take at most about 5 seconds and the pre-push stage at
most about a minute on a typical change. Nothing enforces those numbers in code
(no timeout, no load probe, no skip); if a stage grows past them, a change moves
or speeds up the slow hook.

- **Commit stage** (`git commit`): the cheap per-file hooks only — the
  production-checkout refusal, ruff, ruff format, the whitespace/YAML/TOML/merge
  marker/large-file hygiene hooks and gitleaks.
- **Pre-push stage** (`git push`): the hooks scoped to the files the push
  changes. pre-commit hands each hook the push's changed files; the per-file
  Python and content lints take them (`--only FILE...`; the contract, and what
  widens a run to a full scan, is the
  [changed-files mode](../../scripts/lint/docs/changed-files-mode.md)), the
  code-generation freshness hooks run only when an input in their `files:`
  filter changed, `meizel-check-changed` judges the changed paths, ESLint lints
  the changed frontend files (`scripts/hooks/precommit-eslint.sh`), and pyright
  checks the branch's surviving changed `.py` paths
  (`scripts/hooks/prepush-pyright-files.sh`).
- **CI only** (the `manual` stage, which CI's structure job runs with
  `--hook-stage manual`): the whole-tree checks — full `meizel check`
  (`meizel-check-full`), `frontend-tsc`, `frontend-eslint-full`,
  `frontend-vitest`, `lint-tests-location-full`, the committed merge-marker scan,
  the hooks-install check, `lint-prepush-branch-diff` and the
  `prepush-branch-checks` dispatcher. CI also runs full basedpyright, ESLint,
  `tsc` and Vitest directly.

Run either stage explicitly with the worktree's own environment:

```bash
.venv/bin/pre-commit run --files <changed files>
.venv/bin/pre-commit run --hook-stage pre-push --from-ref origin/main --to-ref HEAD
```

`scripts/hooks/prepush-guard.sh` holds a separate lock for each heavy tool
(`pyright`, `tsc`, `eslint`, `vitest`) across all worktrees on the host, in
`/tmp/meiva-prepush-locks` (`MEIVA_PREPUSH_LOCK_DIR` overrides it; every checkout
on a host must use the same directory). `MEIVA_PREPUSH_LOCK_WAIT_SECONDS` bounds
how long a contended run waits for a lock. A missing tool or a lock it cannot
take prints **WARNING: PRE-PUSH SKIPPED** with the reason and exits 0; a local
skip is never evidence that the check ran, and CI re-runs every check.

## CI (Continuous Integration)

The [GitHub Actions overview](../../.github/README.md) owns workflow
composition, suite selection and hosted runners. The
[native test gate](../../.github/test-gate.md) owns result semantics;
[Testing](testing.md) owns scoped contributor checks.
Runtime operation and CI verification are separate: test and build processes
must not target a production home.

## Host and web release lifecycle

`host_deploy` stages, activates, reloads and prunes releases under
`<host_home>/releases/` and points `current` and `previous` at them. Prepare
replaces a matching release id in place, so never re-prepare a release that is
running or kept as `previous`. Launchd owns the running
processes: the Agent Host (`io.meiva.host.<node>`), the loopback web server
(`io.meiva.web.<node>`), the managed sidecars
(`io.meiva.host.<node>.sidecar.<kind>`) and external bridge jobs
(`io.meiva.bridge.*`). `host_deploy` renders and installs the host, web and
installed managed-sidecar plists through `ProcessSupervisor`. The native
evidence that matters is the loaded launchd
job and its listener: `launchctl print gui/<uid>/<label>` shows the loaded pid
and arguments, and `host_deploy status` prints current and previous releases.

`meiva stop` unloads the local host job and waits for it to exit; `meiva start`
loads the installed job for `current` and checks host and browser health. Both
leave sidecars running. A failed update stops where it is and leaves the host on
the release it reached; the repository has no rollback (manual recovery is in
[Updating a networked cluster](#updating-a-networked-cluster)).

There is no local branch-preview controller: validate a branch with CI and the
throwaway test clusters.
