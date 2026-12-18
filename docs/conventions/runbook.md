# Runtime model

## Clusters, units, prod, and dev clone paths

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
operator verification and rollback protocol remains
[checkpoint interval canary](agents/checkpoint-interval-canary.md).

Peers authenticate with Ed25519 signatures and the operator's CLI and UI with a
bearer token ([reachability and credentials](data/reachability-and-credentials.md)).
After a credential leak follow
[credential rotation](#credential-rotation).
A peer's enrolment is not automatically replaced on compromise; do not infer a
rotation procedure from an older design.

Application services belong to one root per home, while persistent PTYs have
separate custody; see [root-owned lifecycle](#root-owned-application-lifecycle).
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

Service registration belongs to [the service domain](../../services/docs/services.md);
native custody and generation-bound readiness belong to
Meiva Root.
Persistent interactive shells use the
[PTY generation boundary](../../base/sessions/pty/docs/generation-boundary.md).
When stopping an older release, verify the actual native inventory as well as
the desired roster; configuration alone is not evidence of termination.

See the checked service roster for the
registered services and their probes.


The gate preserves the browser `Host` while proxying to the loopback frontend,
so the frontend CSP derives the same host that its API client uses. A TLS or
reverse proxy before the gate must overwrite `X-Forwarded-Host` and
`X-Forwarded-Proto` with the public browser origin; the gate relays those
headers only when present. Use lowercase `http` or `https` for
`X-Forwarded-Proto`; the frontend normalizes other casing before deriving its
CSP origin. The gate also relays the frontend CSP and static browser-security
headers to the public response.

#### Optional HTTPS browser entries (HTTP/2)

See Gate entry operations
for the optional HTTPS/HTTP2 entries (`MEIVA_BROWSER_ORIGINS`, one or several), rollback and browser acceptance.

### Backup and recovery posture

Recovery rests on SQLite copies of `state/host.db` and each `state/agents/<uuid>/agent.db`:
the pre-activation backup `host activate` takes, plus operator-made online-backup
copies kept on other cluster Macs. There is no automated backup schedule, no
off-site copy managed by Meiva, and no point-in-time recovery. Never state a
recovery point newer than the last copy that passed a scratch restore. See
[disaster recovery](data/disaster-recovery.md).

Application service commands, admitted PATH and process ancestry belong to
root supervision.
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
- **Shared browser, not one Chrome per agent** — the `browser` /
  `browser-mcp` services above own ONE headed Chrome + ONE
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
staged, activated and rolled back by the agent-host deployer; see
[Updating a networked cluster](#updating-a-networked-cluster).
`python -m scripts.host_ops.host_deploy status` prints a host's current and previous
host and web releases.

### Updating a networked cluster

Hosts are deployed by the agent-host deployer in `scripts/host_ops/host_deploy/`
(`python -m scripts.host_ops.host_deploy --help`): `host stage` / `host activate` /
`host rollback` on one host, `fleet` across the hosts named in the fleet deploy config. Merging a PR
does not deploy it.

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

Each host serves its API on `:8280`; the Next.js app binds loopback only and is
reachable **only through the fleet UI gate** — the root-owned entry on `:3000`,
which itself binds all interfaces and proxies the app (`services/entrypoints/gate`).
Any device on the tailnet (the four Macs, a phone) reaches them at the host's
tailnet address. The access model below is the authoritative description of ports
and trust boundary.

### Access model — tailnet reachability + authenticated peers

The cluster is a trusted personal group of four Macs on one Tailscale tailnet
(`macbook-air`, `macmini`, `company-air`, `company-mini`); the hosts and the user's
own devices (laptop, phone) are **one trust group**. There is no public ingress —
but reachability is not trust: peers authenticate with Ed25519 signatures and every
operator route requires a bearer token
([reachability and credentials](data/reachability-and-credentials.md)). The user
opens the UI / API at a host's tailnet DNS name (prefer it over a raw `100.x` IP:
IPv6-only carrier networks NAT64-synthesize IPv4 literals and the request never
enters the tunnel):

- `http://<host>:8280` — host API
- `http://<host>:3000` — frontend

The tailnet's WireGuard encryption carries every cross-host path, so there is no
separate transport-encryption declaration. Cookie-authenticated state changes
reject a present, non-allowlisted `Origin`; `MEIVA_BROWSER_ORIGINS` adds browser
origins.

## Credential rotation

Operator bearer tokens live in the host's private token file; rotate one by writing a new random
value (at least 32 bytes, mode `0600`) and restarting the host. A leaked host or operator key
is revoked through signed membership and re-enrolled (see
[reachability and credentials](data/reachability-and-credentials.md)).

## Host credential files

The Agent Host reads its credentials from files in `~/.meiva/host/credentials/` (the host home's
`credentials/` directory) once at start. The names are fixed: `CLAUDE_CODE_OAUTH_TOKEN` and the
API key variable of each built-in chat provider (`ANTHROPIC_API_KEY`, `OPENAI_API_KEY`,
`GEMINI_API_KEY`, `DEEPSEEK_API_KEY`, `DASHSCOPE_API_KEY`, `GLM_API_KEY`, `MOONSHOT_API_KEY`,
`MIMO_API_KEY`). The design is in
[the decision](../decisions/runtime/hosts/2026-12-18-credential-files.md).

**Add or rotate a credential.** On the host, create the directory once with
`umask 077; mkdir -p ~/.meiva/host/credentials; chmod 700 ~/.meiva/host/credentials`. Write the
value plus one newline to `~/.meiva/host/credentials/<NAME>` from a file or a password manager,
never on a command line, then `chmod 600` it. Restart the host so it rereads the directory
(`launchctl kickstart -k gui/$(id -u)/io.meiva.host.<node>`); nothing watches the files.

A host that refuses to start names the file or variable and the reason in
`logs/agent-host.err.log`. It refuses an unknown name, a file that is not a regular 0600 file of
the host user (a symlink included), an empty value, a value over 4 KiB or with more than one
line, a directory that is not 0700, and a credential that has a file **and** is set in the host's
launch environment (remove it from the service plist). Adding a provider key turns on Native
model calls for the agents that take their credential from the host: that is a decision, not
housekeeping.

**Provider API key rotation** — mint the new key in each console, then set it in
the home's `$MEIVA_HOME/.env` (for a Native agent on an Agent Host, in the host's
[credential file](#host-credential-files) instead). Each process reads its source when it boots,
so a process that is already running keeps the old key until it restarts:

| `.env` key | Console |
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
| `WANDB_API_KEY` | wandb.ai -> Settings -> API keys |
| `MEIVA_CF_API_TOKEN` | Cloudflare dashboard -> My Profile -> API Tokens |

Not automated: each is a manual console visit, and several have no
programmatic rotation API at all.

## Code flow & Events

Event names and payloads belong to
[the event contract](../../base/telemetry/events/docs/events.md); events are OTLP log
records in Loki, inspected as the
[event-stream reference](../../meiva_builtins/skills/platform/meiva-guide/troubleshooting/references/event-stream.md)
describes. Interrupt and control belong to [the agent graph](../../agent/graph/docs/graph.md).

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



## Observability / Tracing

See [component operations](../../cli/commands/observability/docs/operations.md).

### The operator's SRE loop

Resource oversight is the **cluster-operator agent's judgment over LGTM data**
(user ruling 2026-08-19), never a hardcoded limit in framework code: whether a
saturated box is a runaway or a PyTorch job doing exactly what it was asked
depends on machine specs and co-tenancy, which the kernel cannot know. The
same boundary is why `execute_code` has no compute budget (issue #45).

What the operator watches, and where it reads:

Infrastructure views and alerts group `job="meiva-infra"` series by the Meiva
roster `machine_name`; `host` remains the OS hostname for physical diagnosis.

| Axis | Read | Alert |
|---|---|---|
| LLM / API / turn latency p95-p99 | Grafana `meiva-ops-main`, Prometheus `meiva_*` histograms | R4 (LLM p95) |
| Error and warning volume | Loki event stream | R1, R6 |
| Delivery and event-pipeline health | Loki | R2, R5 |
| Host CPU / memory / load | Grafana `meiva-ops-main` ("Host" section), `job="meiva-infra"` | R8, R9 |
| Per-volume disk | same, `system_filesystem_utilization_ratio` | R10 (and R7, its trace-recording consequence) |

The response is judgment, not a runbook branch: identify the consumer, then
investigate, release agent runtime resources to shed load, or tell the user — and
sometimes conclude the machine is busy for a good reason and do nothing. The
thresholds live in `deploy/lgtm/config/grafana/provisioning/alerting/rules.yml`
(the converge-rendered source template — converge copies it verbatim into
`$MEIVA_HOME/lgtm/native/config/provisioning/`) as deployment-tunable rule
config; a box whose normal state trips a rule wants its threshold edited
there, not a special case in code.

## Logging / diagnostics

Where to look when something went wrong, in this order (the
[troubleshooting skill](../../meiva_builtins/skills/platform/meiva-guide/troubleshooting/SKILL.md)
has the commands). Observability first: it covers every machine at once; local files only
answer what it cannot.

| Question | Surface |
|---|---|
| the whole INFO stream of one agent or machine, any machine | Loki (7 days, no DEBUG): `{agent_id=..}`, `{machine=..}`, then `\| trace_id=".."`; reachable from every machine through the station's Grafana datasource proxy. Audit events are durable in each agent's `agent.db` |
| what a traced stretch did, its timing and cross-service hops | Tempo, by `trace_id` or `span.meiva.agent_id`; Claude Code / Codex native spans carry `resource.meiva.agent_id` |
| raw session stdout (host / shells / daemons / schedules) | Loki: shell logs → `filelog/sessions`; host/daemon/schedule logs → `filelog/services`. Banner-only agent main stdout is excluded. All filelog receivers derive Loki `service_name` from the filename and persist offsets. Loki retains 7 days; scheduled local cleanup uses the family tiers below. See `deploy/lgtm/README.md`. |
| what did daemon X do, including DEBUG, or a daemon that died before it shipped | `$MEIVA_HOME/logs/<name>.log` on that machine (JSONL, rotated 100MB / 7 days; rotations are named by their start time, lines carry the machine's local time, events and Loki are UTC) |
| the old local event mirror | `$MEIVA_HOME/logs/events-*.jsonl` is no longer written, pruned or replayed (events are in Loki only); an operator can delete the leftover files by hand |
| why did a daemon vanish | its log file: a daemon logs the traceback of the failure that ended it before it exits |
| an agent's exec subprocesses | `$MEIVA_HOME/logs/agent-{N}.log` (every exec subprocess of the agent appends) |

### Is this process supervised, and by which home?

A pid does not say who will restart it, and a service that answers on its port can
be one the supervisor has never heard of. Read the supervisor's records rather
than the command line:

1. **Ask the home's units.** Every unit a root runs has
   `$MEIVA_HOME/run/meiva-root/units/<unit>.json`, whose `pid`, `generation` and
   `birth` move on each start:

   ```bash
   grep -lE '"pid": *<pid>\b' "$MEIVA_HOME"/run/meiva-root/units/*.json
   ```

   A file names it: that unit is supervised by this home's root. Confirm the file is
   current with `ps -p <pid>` — a dead generation's record outlives its process.

2. **No claim: walk the parents.** A child of a supervised unit is not itself a
   unit, and the root restarts units, not their grandchildren. Reaching the root
   is what makes a process supervised; reaching pid 1 below the root means it
   left the tree.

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
   directory, `lsof -p <pid> | grep '\.meiva/'` the home it reads and writes, and
   a `launchctl list` entry means launchd owns it, not Meiva.

**Which observation settles it is a restart, not a reading.** On 2026-11-02 a
Grafana started by hand with `nohup` served traffic exactly like the supervised
one on that node: the lifecycle CLI's status (since retired) reported the unit skipped, no unit file named
its pid, and the endpoint answered normally. Only after the root adopted it did a
`TERM` come back under a new pid; a hand-started process stays dead.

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

A commit hook's cost follows the change, not the repository. The per-file
Python and content lints take the changed files (`--only FILE...`; the contract,
and what widens the run to a full scan, is the
[changed-files mode](../../scripts/lint/docs/changed-files-mode.md)). The
code-generation freshness hooks, whose check needs the whole project, run only
when one of the inputs in their `files:` filter changed. ESLint lints the changed
frontend files (`scripts/hooks/precommit-eslint.sh`) and the whole project when the
lint setup itself changed. A hook that scans the whole repository on every
commit regardless of the diff is a design error, not a price of the check; CI's
`pre-commit run --all-files` is the full scan of every hook and the merge gate.
Pre-push refreshes `origin/main` once for the branch-check group in
`scripts/hooks/prepush-base.sh`. The checks share the merge base and evaluate
the contribution `merge-base(origin/main, HEAD)..HEAD`. A failed refresh uses
the local tracking ref with a warning. A missing ref or merge base leaves the
scope unknown and the affected checks report their existing errors or
conservative fallbacks. Frontend hooks always enter the selector, so deletions
and renames cannot disappear behind pre-commit's file filter. Upstream-only UI
changes inherited by rebase invoke no frontend tool.

Preflight and pre-push share a successful full Meizel report when the checkout
is clean and the tree and toolchain match. Scoped preflight checks still leave
the full graph for push to verify. Push reuse also requires the actual pushed
commit to be the checkout's HEAD.

`frontend-tsc` retains project typecheck and route generation for owned frontend
changes. `frontend-eslint-full` keeps its ID for CI compatibility but now checks
only surviving branch code paths through the existing warning gate. CI checks
whole-project lint effects. `frontend-vitest` runs changed tests and dependency-
related runtime source paths, plus known filesystem consumers (source-policy scan,
CSS/layout, messages, package binding, backend login HTML, event fixtures, plugin
vocabularies and app-UI locales). This is useful affected verification, not a
claim that an import graph proves dynamic or filesystem closure. Deleted inputs
and global configuration report the remaining CI-only verification explicitly;
no full-suite fallback runs locally. Empty related collection fails, including
Vitest's otherwise passing default for `related`. Diagnose a missing consumer
and run explicit affected tests; do not turn on `passWithNoTests` to certify
an empty collection.

Pyright checks the branch's surviving changed `.py` paths only
(`scripts/hooks/prepush-pyright-files.sh`); full-repository pyright and test suites
remain CI-only. Tool availability/load/lock skips still report missing evidence
through the existing guard; they are not proof that a check ran.
Other local hooks default to pre-commit; upstream hooks may also declare
pre-push hygiene checks. Run either stage explicitly with the worktree's own
environment:

```bash
.venv/bin/pre-commit run --all-files
.venv/bin/pre-commit run --all-files --hook-stage pre-push
```

The [testing guide](testing.md) describes explicit local test paths. The
[historical Vitest placement decision](../decisions/engineering/tooling/2026-09-24-vitest-prepush-selection.md)
retains its measurements and selection limitations; its full-local-suite policy
is superseded by the current scoped-local rule.

Three more pre-push-only hooks close gaps: two that `git rebase` / `cherry-pick` /
`merge` leave open (they never invoke the pre-commit hook for the commits they
create), and one that a per-file verdict cannot see:

- `lint-prepush-branch-diff` re-runs the whole pre-commit stage, filters and
  all, over `git merge-base origin/main HEAD`..`HEAD` instead of whatever two
  endpoints pre-commit's own push-time selection would use — so a
  conflict-resolution or cherry-picked commit gets checked before it can
  reach `git push` unchecked. The commit-stage hooks judge only the files they
  are handed, so this costs about what one commit over the same files costs;
  that is why it takes no load threshold and no lock (a load-dependent skip
  would leave rebased commits unchecked at random). Missing scope is an error;
  missing `.venv/bin/pre-commit` still reports unverified local execution.
- `meizel-check-full` runs the whole `python -m meizel check` when the branch touches any `.py` or
  `meizel.toml` path, deleted ones included (`scripts/hooks/prepush-meizel.sh`). Other `.sh`, `.toml`,
  `.yaml` and `.yml` changes run `check --changed` with the actual branch paths, including deleted
  paths and both sides of renames. This keeps global role-list freshness and copy checks without
  scanning the whole Python fact graph for metadata-only changes. The commit-time
  `meizel-check-changed` judges staged facts, every manifest and global role lists. A full push
  also finds the effect of a manifest edit on unchanged facts and stale graph declarations;
  CI runs the whole check too. An unknown contribution range fails before either mode runs.
- `lint-tests-location-full` runs the tests-location check over every tracked
  top-level test at every push, unwrapped (paths only, under 0.1 s, so there is nothing
  to skip). A deleted or renamed test is never passed to the commit-time
  `lint-tests-location`, so its stale registry entry is found here; CI's structure job
  checks everything too.

`scripts/hooks/prepush-guard.sh` holds a separate lock for each of `pyright`,
`tsc`, `eslint` (the whole-project run), and `vitest` across all worktrees on the host.
The lock is `fcntl.flock(2)` on the fd bash opens via `exec 9<lock_file`, run
from a fresh `python3 -c` subprocess per attempt — not the `flock(1)` binary,
which stock macOS does not ship — bound to the *open file description* fd 9
refers to, so it stays held after that python3 process exits, until the
guarded command (exec'd in the same shell process, inheriting fd 9) itself
finishes. A wait-with-timeout is `LOCK_NB` polled in a loop, since `fcntl` has
no built-in timed blocking wait. Locks live in `/tmp/meiva-prepush-locks`,
independent of clone, user, and `TMPDIR`; never delete live lock files.
`MEIVA_PREPUSH_LOCK_DIR` may override this for tests or a host policy, but every
checkout on that host must use the same local directory. Missing
tools/dependencies, unavailable load probes, excessive load, or a lock
timeout print **WARNING: PRE-PUSH SKIPPED** with the tool and reason, then
exit 0. Hook verbosity makes these successful skips visible. Install frontend
dependencies with `(cd ui/web && pnpm install --frozen-lockfile)`; Python dependencies use
`env -u VIRTUAL_ENV uv sync` after the worktree venv preflight above.

`MEIVA_PREPUSH_LOCK_WAIT_SECONDS` bounds how long a contended push waits for a
tool's lock before it skips; waiting prints the tool name.
`MEIVA_PREPUSH_MAX_LOAD_PER_CORE` is the one-minute load average per logical CPU
above which a heavy tool skips rather than add work to a sustained CPU queue;
load is checked before and after acquiring the lock. Both exist for the heavy
tools only: a hook light enough to run every time takes neither (the nested
branch-diff run), because a skip that depends on host load makes a check present
on some pushes and absent on others. The tool's actual failure status propagates
unchanged; a local skip is never
evidence that the check ran. CI bypasses the wrapper: `backend-static` runs
`uv run pyright` (full repository — CI is where the complete strict pass
lives); `frontend` runs `pnpm exec next typegen`, `pnpm exec tsc --noEmit`, `pnpm run lint`
and `pnpm exec vitest run --config tests/vitest.config.mts --coverage`. These independent runners retain
enforcement; the structural CI job already skips the four duplicate hooks.

## CI (Continuous Integration)

The [GitHub Actions overview](../../.github/README.md) owns workflow
composition, suite selection and hosted runners. The
[native test gate](../../.github/test-gate.md) owns result semantics;
[Testing](testing.md) owns scoped contributor checks.
Runtime operation and CI verification are separate: test and build processes
must not target a production home.

## Root-owned application lifecycle

Meiva Root and
native closure
own launch generations, platform ancestry, readiness and stop custody. Consult these authorities before changing a running generation;
missing native evidence cannot establish readiness or exit.

Root framework tests under `services/supervision/meiva_root/tests/test_meiva_root_*` exercise supervision,
custody, IPC and readiness; an isolated native cluster is still required to verify
platform ancestry and actual application execution. There is no local branch-preview
controller: validate a branch with CI and the throwaway test clusters. The Linux
verification container (`scripts/verify/container.py`; see
[verification boundaries](../../future/infra/engineering/verification-boundaries.md)) still
drives the init and start verbs of the retired legacy cluster lifecycle CLI, so it does not
run against the current tree.

### Replacing a root, and the serving-receipt posture

- **Never `launchctl kickstart -k` the permissions helper.** Replacing it strands
  the root it spawned: the new helper neither adopts a foreign root nor seeds
  another while that root holds the instance lock, every agent host below it
  observes the broken chain and exits for a respawn that cannot come, and the
  legacy lifecycle CLI's start refused with `root is outside this home's signed-helper custody`.
  On 2026-10-17 this cost macmini six minutes with 26 agents and no host. A root
  from the release carrying `HELPER_CHAIN_BROKEN_EXIT_CODE` retires itself after
  two broken ancestry readings so the keeper reseeds it; until that release is
  deployed the recovery is manual: shut the stranded root down through its own
  control socket and let the keeper reseed.
- **A root the keeper reseeds publishes no serving receipt**, so the host stays in
  the `startup` posture: the roster shows `paused yes` while every agent keeps
  working, `start_serving.is_serving()` is false, and schedule relaunches are
  refused (`schedule_recovery_gated` after the configured window; each refusal is
  a `schedule_launch_refused` event). The retired legacy cluster lifecycle CLI's
  start was what published the receipt.
- **`paused yes` in the roster is not always an operator pause.** It is the first
  true clause of `no_state` / `startup`; the
  operator latch that fences spawns is `machines.paused_at`, and a `startup`
  verdict leaves it empty. Read
  `paused_reason` from `GET /api/cluster/status` before treating it as a pause.
