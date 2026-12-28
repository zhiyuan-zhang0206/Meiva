# Runtime model

## Hosts, services, prod, and dev clone paths

Current topology and authority have component authorities:

| Topic | Authority |
|---|---|
| Peer reachability and credentials across the tailnet | [Reachability and credentials](data/reachability-and-credentials.md) |
| Backup and recovery of the SQLite databases | [Disaster recovery](data/disaster-recovery.md) |
| Host state (`state/host.db`, one `state/agents/<uuid>/agent.db` per agent) and what belongs in `host.json` | [Where Agent Host data lives](data/host-state-placement.md) |
| Agent checkpoint persistence and crash replay | [Agent Runtime](../../meiva_harness/agent/docs/agent-runtime/agent-runtime.md) |

Hosts are deployed through `meiva-root` with `meiva update` (see
[Updating a networked cluster](#updating-a-networked-cluster)). Use the
[deployment capability](../../.agents/skills/meiva-guide/deploy/SKILL.md) for the
installation sequence.

[Agent Runtime](../../meiva_harness/agent/docs/agent-runtime/agent-runtime.md)
owns checkpoint replay behavior.

Peers authenticate with the shared cluster bearer token and the user's CLI
and UI with a local bearer token
([reachability and credentials](data/reachability-and-credentials.md)).
After a credential leak follow [credential rotation](#credential-rotation).

Host, web and sidecar processes are launchd LaunchAgents. `host_deploy` renders
every unit spec (host, web and every configured sidecar) from the typed
`deploy` owner through one table and installs the specs through `ProcessSupervisor`;
it copies the release entrypoints and reloads the installed units. External
bridge jobs keep their own plists (rendered from the process table's
`EXTERNAL_BRIDGE` recipe and lifecycle). Persistent PTYs have separate custody. See
[host and web release lifecycle](#host-and-web-release-lifecycle).
CI provisions a separate isolated test surface; neither tests nor build
tooling may target a production home. See [CI](#ci-continuous-integration).

prod runtime and dev workspace are split at the filesystem level:

| Path | Role | Notes |
|---|---|---|
| `<host_home>/current` (default `~/.meiva/host/current`) | **prod** — the release the host and its sidecars run, a link to `<host_home>/releases/<release_id>` | not a git working tree; upgrades go through the agent-host deployer ([Updating a networked cluster](#updating-a-networked-cluster)) |
| `<development-checkout>/` | **dev clone** — root of worktree-driven development; dev worktrees live under `.worktrees/<task>/` (made by `scripts/setup-worktree.sh <task>`) or `.claude/worktrees/<task>/` (Claude Code's native worktree tool; complete it with `scripts/setup-worktree.sh` inside it) | freely checkout any branch, decoupled from prod |

### Worktree uv iron rule

An editable install targets a virtualenv, not the shell's current directory.
Use the checkout's own real `.venv`, clear inherited `VIRTUAL_ENV`, and run
`guard_editable_venv.py` before dependency operations as described in
[development setup](dev-setup.md#development-in-a-worktree) and
[testing environment](testing.md#environment). The
[editable-install guard](../../meiva_meta_harness/cli/commands/docs/editable-install-guard.md)
owns exact-root validation and explicit repair; ordinary startup does not
permit changing another checkout's installation.

Before removing a worktree, establish that it has no live users and that no
needed stable virtualenv points at its source. Follow the
[contributor cleanup boundary](../contributing.md#submit-the-pr);
preserve the checkout if ownership cannot be established. The escaped defect
is recorded in [the editable-pointer incident](../postmortems/0006-an-editable-install-is-a-cross-checkout-pointer.md).

### Manual editable-install recovery

Use the [editable-install guard](../../meiva_meta_harness/cli/commands/docs/editable-install-guard.md)
from the affected stable checkout, then recheck both editable records before
removing a worktree. [Development setup](dev-setup.md#development-in-a-worktree)
owns environment isolation and dependency commands.

Runtime facts needed to choose the checkout and operation have component authorities:

| Question | Current authority |
|---|---|
| Which home a CLI may operate, and which checkout may operate it | [Paths](../../base/paths/docs/paths.md) |
| Which checkout supplies the CLI and Python installation | [Python installation](../../meiva_meta_harness/cli/docs/python-install.md) |
| External agent skill ownership and update | [Extension commands](../../meiva_meta_harness/cli/commands/extensions/docs/extensions.md) |
| Schedule source, provisioning and stored-script verification | [Schedules](../../schedules/README.md) |

Use the [deployment capability](../../meiva_builtins/skills/platform/meiva-guide/deploy/SKILL.md)
for a new unit and the [operations capability](../../meiva_builtins/skills/platform/meiva-guide/operations/SKILL.md)
for an existing cluster. Development preparation and a repository merge do not
authorize a runtime rollout.

## $MEIVA_HOME and installed packages

The `$MEIVA_HOME` directory tree, the `meiva skill` / `meiva mcp` command surface, and the
background services are structure, not procedure. They live in the OKF
nodes of the packages that own the code:

| What | Node |
|---|---|
| `$MEIVA_HOME` layout, what derives from the home | `base/paths/docs/paths.md` |
| `meiva skill` / `mcp` verbs, MCP merge layers, secret channel | `meiva_meta_harness/cli/commands/extensions/docs/extensions.md` |
| machine name | `base/cluster/docs/machine.md` |
| which background services a host runs | `meiva_meta_harness/docs/services/services.md` |

Two operational consequences worth stating here:

- **Installs are per machine.** To install somewhere else, spawn an agent there
  (`meiva.agents.spawn(machine=...)`); nothing is pushed from the cluster.
- Per-host inventory (tailnet addresses, SSH key paths) is
  user-specific and belongs in your own deployment notes, not here.

## Long-running processes: one service per session

Launchd owns the host process, the loopback web server and the managed sidecars;
`host_deploy` renders and installs their plists from its unit-spec table
(`deploy.sidecars` in `host.json` says which sidecars a host runs), copies the
release entrypoints, and reloads the units.
Their labels and logs are described under
[Is this process supervised, and by which home?](#is-this-process-supervised-and-by-which-home).
Persistent interactive shells are held by the
[PTY sessions service](../../meiva/support/sessions/pty/docs/pty_sessions/pty_sessions.md).
See [the service domain](../../meiva_meta_harness/docs/services/services.md) for the component
roster.


The web server forwards `/api` to the Agent Host browser port and names the browser's `Host` in
`X-Forwarded-Host`, so the Host knows which address the page was opened at
([who has to sign in](data/reachability-and-credentials.md#a-browser-on-this-computer-needs-no-login)).
A TLS or reverse proxy in front passes `Host` unchanged and overwrites `X-Forwarded-Proto` with the
public scheme. Use lowercase `http` or `https`; the frontend normalizes other casing before
deriving its CSP origin.

#### Optional HTTPS browser entries

See [single-origin browser entry](../../scripts/host_ops/docs/single-origin.md)
for public names and `--browser-origin <origin>` (one or several in the
Agent Host launch arguments).

### Backup and recovery posture

Recovery rests on user-made SQLite backups kept on other cluster Macs. Back up
`state/host.db` and each agent's `agent.db`, `meiva_harness.db` and `model_calls.db` as described
in the recovery matrix. An update takes no backup. There is no automated backup schedule, no
off-site copy managed by Meiva, and no point-in-time recovery. Never state a
recovery point newer than the last copy that passed a scratch restore. See
[disaster recovery](data/disaster-recovery.md).

Application service commands, admitted PATH and process ancestry belong to the
deployment's launchd plists and release entrypoints.
Enumerate persistent shells through
`meiva.shell.sessions.list()` (SDK; there is no CLI verb for it). Idle and paused agent identities remain durable even when
no active turn task is running; see [agent runtime](../../meiva_harness/agent/docs/agent-runtime/agent-runtime.md).

PTY closure is best effort: known shell sessions close with bounded signals;
background or detached processes can remain. Known job leftovers are diagnostic.
Inspect residual processes and OS stalls before explicit operational action;
there is no automatic host-wide kill or reboot. See the
[closure decision](../decisions/runtime/processes/sessions/2026-10-07-pty-best-effort-closure.md).

### PTY cleanup

There is no host-wide PTY allocation freeze or session generation. For a
bounded cleanup, stop every controller that can create replacement sessions,
snapshot the official PTY inventory and the durable desired state that will be
rebuilt, terminate only the selected sessions through the identity-aware PTY
API, rebuild that state, then restore controllers.

### Shared browser (`browser` service)

See [component operations](../../meiva_meta_harness/desktop/browser/docs/operations.md).

### Deployment footprint & memory

Meiva keeps its state in SQLite (WAL) files, with LangGraph checkpoints in each
agent's `meiva_harness.db`, and a Next.js frontend. One agent-host daemon shares process-wide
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
- **Lazy MCP connections** — the machine's one MCP daemon (the `mcp-daemon`
  sidecar) does not eagerly connect to every configured MCP
  server: each server connection opens only on that tool's first call, and the
  tool schema itself is cached on disk for 24h so repeat discovery costs no
  round trip. [`docs/mcps/mcps.md`](../mcps/mcps.md).
- **Small per-agent connection budget** — each agent opens its own `agent.db` with a
  bounded number of SQLite connections, written through the agent host as the sole
  writer, so no connection pooler or network database sits in the path.

None of this claims memory stops mattering — it is the honest current floor.
The next limit is the rate and cost of model turns driven by actual work.

### Start / check / restart

A host is updated through `meiva-root` (`meiva update`); see
[Updating a networked cluster](#updating-a-networked-cluster).

`host_deploy` renders every host, web and configured sidecar plist from
the typed `deploy` section of `host.json` and one unit-spec table. Each unit's
complete argv and closed environment come from the deploy owner and the process
owner (`base/host/env/processes.py`); lifecycle keys come from
`base/host/env/process_lifecycle.py`. `deploy.host` owns the host browser
origins, session database and TLS paths; `deploy.env` owns the host-level proxy
variables applied to every unit; `deploy.sidecars.<kind>` owns each sidecar's
launch values and optional interpreter. `deploy.meiva_home` sets the Meiva data root for managed units
and defaults to `<user_home>/.meiva`. The plist carries `HOME` for the account,
`MEIVA_NODE_HOME` for Host state and PTY, and `MEIVA_HOME` for shared tools and data.
The `browser` and `computer-mcp` specs carry `--machine-name <node>`; the
`memory-indexer` and `memory-search` specs carry `--credentials-file <absolute
path>` (from `host.json` `credentials_file`) and `--require-api-key` only when
`GEMINI_API_KEY` is present in that file. Prepare validates every
interpreter, reads the credentials file through the strict reader, parses every
rendered argv with the daemon's own parser, and fails before activation; no
installed plist's arguments or environment are carried forward. The renderer
replaces hand-written sidecar plists.

`deploy.sidecars` decides which sidecars a Host runs. `browser`, `computer-mcp`,
`mcp-daemon` and `pty-sessions` run unless their entry is `null`;
`memory-indexer` and `memory-search` run only with an entry. Each activation
installs and starts the configured ones, and stops and removes any other
`meiva.host.<node>.sidecar.<kind>` unit of this Host. It also removes a sidecar
whose module the release does not contain. It touches no other LaunchAgent.

### Fleet aliases

Every host holds the whole alias table. A new alias needs every host in `host.json` to answer; while
one is off or asleep the Host log names it, and new Agents show without an alias. There is no
command: see [fleet aliases](../../meiva_meta_harness/agent_host/lifecycle/docs/host-registry.md#fleet-aliases).

`meiva fleet status` and the sidebar Status popover show the release each host runs and say when they
differ. Nothing updates by itself.

### Updating a networked cluster

#### Zero-SSH control plane via `meiva-root`

Each host runs a small resident `meiva-root` supervisor daemon on
`deploy.root_port` (default `18283`), authenticated with
`Authorization: Bearer <host_home>/meiva.token`. On macOS, install it once per
machine from a Terminal inside the logged-in Aqua GUI session (never over SSH,
which runs in the `Background` domain):

```bash
meiva root install
meiva root status
```

The unit runs `<host_home>/current/rust-bin/meiva-host-root`, so it follows the selected
release when restarted. For an empty host home, build the binary and install it with
`meiva root install --root-bin <absolute-binary-path>` as in
[Quickstart, Step 4](../../QUICKSTART.md#step-4-deploy-the-host-as-a-service). The checkout's
Python environment runs the first staging subprocess. Reinstall from `current` after the
first update.

After a successful activation of a commit other than the one the root loaded, the
root sends its reply, finishes requests in flight and exits, and launchd starts it
again from `current`. It can be unreachable for a few seconds. A failed activation
leaves it running. `meiva fleet status` shows each root's loaded commit as `root=`;
compare it with `release=rel-<commit>`.

Once `meiva-root` is running on each host, all lifecycle and rollout commands
talk strictly over HTTP with zero SSH:

```bash
# This host by default; --hosts or --all for others (works while running or stopped).
# Addresses come from host.json peer.endpoints with deploy.root_port.
meiva stop [--hosts node1,node2 | --all] [--force] [--timeout-s 120] [--skip-bridges] [--json]
meiva start [--hosts node1,node2 | --all] [--timeout-s 180] [--skip-bridges] [--json]
meiva update [--hosts node1,node2 | --all] [--repo PATH] --ref REF [--stage-only | --activate-only] [--force] [--skip-bridges] [--timeout-s 180] [--json]
meiva fleet status [--hosts node1,node2] [--json]
```

`meiva update` builds one deterministic release archive locally (with
`.meiva-release.json` at tar root), streams it to every selected host's
`POST /root/v1/stage` in parallel, aborts cleanly without activating any host if
any stage fails, and activates remote hosts in parallel before the local host.
Because `meiva-root` stays alive while the Agent Host is stopped, `meiva update`
works both during normal operation and after `meiva stop`. To stop every host
before the new release starts, run `meiva stop` with the same host selection
first. For a two-step rollout without rebuilding while Hosts are stopped, run
`meiva update --all --stage-only --repo PATH --ref <sha>` while Hosts keep
serving, optionally run `meiva stop --all`, then run
`meiva update --all --activate-only --ref <sha>` (or `--ref rel-<10hex>`).
`--stage-only` and `--activate-only` are mutually exclusive. With
`--activate-only`, `--repo` is optional when `--ref` is a full 40-char commit
SHA or `rel-<10hex>`, and packing, uploading, and `/root/v1/stage` are skipped
completely; if `--repo` is supplied, `--ref` is resolved via `git rev-parse`
without packing or staging. Because `/root/v1/activate` carries only
`release_id`, each Host checks that `releases/<release_id>` exists with a
valid `.meiva-release.json` and fails closed with `Staged release not found`
when it does not.

#### What an update checks, and what a failure leaves

Stage runs while the Host keeps serving. A build that fails, that of Web
or the Bridges included, ends the update here, with nothing stopped or switched. Stage
refuses a release that `current` or `previous` selects, clears leftover `deploy-staging`
entries (keeping the uploaded archive), and requires `deploy.min_free_mb` of free disk. It then builds the
release, checks that the Host bootstrap and Agent registry can be read, and runs
the staged release's `host preflight`, which makes the definition of every service from `host.json`
and checks it. When the Host's own cannot be made, the update ends here.
Agent provider settings are checked by the Host runtime. An external Agent with
an unavailable executable, workspace or provider home stays offline and logs the
cause. Preflight commands have 60 s and uv/pnpm build stages have 1800 s. An
update is staged and activated by the code `meiva-root` loaded before it, so a new
safeguard applies from the following update. The service definitions, the launch scripts in `bin/`
and the choice of sidecars are the new release's own, made by its code, and apply with it.

Activation has the release make its definitions once more, from `host.json` as it is then, and changes
nothing if the Host's cannot be made, or if a label belongs to a service that is not of this Host home.
It drains running turns, stops the Host, switches `current` once the Host is gone, removes the services
`host.json` no longer names, starts the new Host and installs and reloads the others (Web and repo-backed
sidecars) on every release, including a release with no service source changes. A sidecar or Web whose
definition cannot be made stays as it is and is listed as degraded. Open tool connections can be
interrupted and PTY sessions end on update. The update fails only when the Host's
core does not serve the expected commit on its control port, or when the Agents here have
databases and the release opens none of them. Everything beside the
core is checked too, and what does not work is listed as **degraded** while the update
succeeds: side services of the Host, Agents it left out, Web, sidecars and bridges
([why](../decisions/runtime/processes/startup/2026-12-24-only-the-core-can-fail-a-host.md)).
Web works when it returns HTTP 200 from loopback
`/login` (default `http://127.0.0.1:8290/login`), the Web LaunchAgent owns
that listener, and its working directory is the target release's `ui/web`.
Quiesce can report `drained=false` with HTTP 200 and activation can still proceed.
The [Bridge](../../meiva_meta_harness/external_bridge/README.md) LaunchAgent is
installed once per machine by `meiva bridge install`.

Each Host writes its activation status to
`state/deploy-runs/<release>.json`. Superseded Host releases, shared pools,
Bridge releases, Harness releases, and leftover `deploy-staging` entries are
pruned online during `stage` (after building, before returning), so activation
never blocks on recursive directory deletion. Stage prune always protects
`current`, `previous` (including its harness commit SHA from
`.meiva-release.json` and bridge release), the newly staged release, and any
release referenced by an installed bridge plist. Prune failures are logged as
warnings and recorded under `prune` without failing `stage`. **A failed update stops where it is.** Nothing in the repository restores
the previous release: no rollback, no commit window and no database backup. A
failed remote Host skips the local activation, so the fleet can be mixed-version
until the user repairs it. The command exits nonzero and prints each Host's
result; `--json` adds the release pointers. An `activate_failed` result can also
mean that the reply was lost or the CLI's wait expired while `meiva-root` kept
working. Read `meiva fleet status` and the Host's deploy-run record before acting.

#### Local deploy timing and downtime metrics

Each Host records local timing and downtime facts in `state/deploy-runs/` and
`meiva-root` INFO logs without changing the `/root/v1/*` wire contract:

- `state/deploy-runs/<release>.json`:
  - `stage_timings`: `extract_s`, optional `harness_s`, optional `web_pools_s`,
    `host_s`, optional `bridges_s`, `prune_s`, and `total_s` (seconds, 3 decimals), written by
    stage and preserved across activation.
  - `prune`: `{status, removed}` (with optional `errors` when a cleanup step failed),
    written by stage and preserved across activation; `removed` covers `releases`,
    `shared_pools`, `bridges`, `harness`, and `staging`. `prune_pending` is `false`.
  - `timings`: executed activation phases — optional `quiesce_s`,
    `stop_host_s`, `switch_release_s`, `start_host_s`, `start_beside_s`, optional
    `bridges_s`, and `total_s` (seconds, 3 decimals).
  - `quiesce`: present when quiesce ran or `--force` was set — `forced`,
    `drained`, and `remaining_turns`.
  - `downtime`: single-step activation metrics (`was_stopped_before_activate`,
    `host_downtime_s`, `service_downtime_s`, `turn_freeze_s`), plus cross-step
    metrics when `last-stop.json` was present (`pre_activate_gap_s`,
    `offline_window_s`, `offline_to_services_ready_s`, and optional
    `end_to_end_turn_freeze_s`).
- `state/deploy-runs/last-stop.json`: written atomically when `meiva stop`
  finishes stopping the Host (`stopped_at`, optional `quiesce_started_at`,
  `quiesce_s`, `quiesce_drained`, `quiesce_remaining_turns`, `stop_total_s`,
  `previous_release`). Consumed by the next `meiva start` or `meiva update`
  activation and deleted once the Host is healthy. Corrupt files or timestamps
  in the future log a warning and are ignored without failing the operation.
- `state/deploy-runs/last-start.json`: written best-effort by `meiva start`
  with start phase timings and any cross-step `downtime` derived from
  `last-stop.json`.

A machine's root carries out its own update, so **the first update to a release with
these checks is still judged by the old ones**: every service has to work, and nothing is listed as
degraded. Accept that update by the old checks. `meiva fleet status` shows the commit
of each root; rely on `degraded` for a machine only once its root is on the new commit.

Run `meiva` from the newest release in the fleet: an older CLI refuses a reply with a
field it does not know, and reports a Host that serves as `unreachable` or failed.

`meiva update --ref <commit>` refuses a commit that `current` or `previous` selects. To
go back to the content of the release before, commit that content again (a revert) and
update to the new commit.

Going back to the release from before an update is by hand, and has to be prepared before the update
([manual recovery](#manual-recovery)).

If stage runs out of space, free space outside the
release tree and try again.

Merging a PR does not deploy it.

### Manual recovery

This goes back to the release from before an update. No command does it. Before the update, on each Host:

- Note the release that is active: `readlink <host_home>/current`. The `previous` link is no substitute:
  until an update has switched `current`, it names a release before that one. Without a note, read
  `state/deploy-runs/<release>.json`: the release to go back to is its `previous` if its `current` is the
  new release, and its `current` otherwise.
- Copy `<host_home>/bin/`, `host.json` and the installed definitions of this Host. Labels can be chosen in
  `host.json`, and a definition of someone else can mention these scripts. This lists the definitions of
  this Host, by the rule that the root uses:

   ```bash
   home=$(cd <host_home> && pwd -P); cd ~/Library/LaunchAgents
   for f in *.plist; do
     says=$(for key in ProgramArguments.1 ProgramArguments.2 ProgramArguments.3 Label; do
       plutil -extract $key raw -o - "$f"
     done 2>/dev/null | tr '\n' ' ')
     case $says in
       "$home/bin/node_entry.py --home $home ${f%.plist} ") echo "$f" ;;
       "$home/bin/web_entry.py --home $home ${f%.plist} ") echo "$f" ;;
     esac
   done
   ```

- Before a release that changes a schema, take the matching database copy
  ([disaster recovery](data/disaster-recovery.md)). `state/runtime-overrides.sqlite3` needs none.

To go back, on each Host in this order:

1. `meiva stop --force`: a failed update can leave some services of either release running. The command does
   not wait for turns to end, but it returns only when every process is gone. launchd kills one that does
   not end within 30 s. Go on only when the command has stopped them all.
2. If the release to go back to is from before
   [releases make their own services](../decisions/runtime/hosts/2026-12-25-the-release-that-runs-makes-its-services.md):
   it starts what is installed, and that is by now what the newer release made. Remove the definitions that
   the command above lists now, and no others. Then put the copies of the definitions, of
   `<host_home>/bin/` and of `host.json` back.
3. If it is from before
   [one waiting change per Agent](../decisions/agents/graph/2026-12-24-one-waiting-change-per-agent.md):
   it refuses version 2 of `state/runtime-overrides.sqlite3`. Taking the file back to version 1 gives up
   the setting changes that wait for the end of a turn, and the older release tells nobody, so list them
   first:

   ```bash
   cd <host_home>/state
   sqlite3 -bail -json runtime-overrides.sqlite3 "ATTACH 'host.db' AS h;" "
   SELECT f.alias AS number, c.agent,
     CASE WHEN NOT json_valid(c.change) THEN 'cannot be read'
          ELSE coalesce(c.change ->> '$.target', 'its birth settings') END AS changes_to,
     iif(json_valid(c.change), c.change ->> '$.message', NULL) AS letter,
     c.refused
   FROM host_runtime_changes c LEFT JOIN h.fleet_aliases f ON f.agent_uuid = c.agent
   ORDER BY f.alias;"
   ```

   No output means that none waits. One with a reason in `refused` would not have been applied either. Then:

   ```bash
   sqlite3 -bail runtime-overrides.sqlite3 \
     "BEGIN IMMEDIATE; DROP TABLE host_runtime_changes; PRAGMA user_version = 1; COMMIT;"
   ```

   "no such table" from either means that the file is still at version 1 and nothing is to be done. What the
   Agents run on and their messages stay, and the next update migrates the file again.
4. If the update changed another schema, put the database copy back.
5. Point `<host_home>/current` at the release to go back to, if it is not there still, and
   `<MEIVA_HOME>/harness/current` at the matching harness release.
6. Restart the root from it: `launchctl kickstart -k gui/<uid>/meiva.root.<node>`. A release from
   before the decision in step 2 can be started by its own root only; a newer one refuses and changes
   nothing.
7. In every `meiva.bridge.*` plist, point the interpreter back at
   `<MEIVA_HOME>/bridge/releases/<that release>/.venv/bin/python`, then `launchctl bootout` and `bootstrap`
   it. Only an update does this by itself, and a Bridge cannot talk to a Host of another release.
8. `meiva start` with the CLI of that release. If the release makes its own services, this installs its
   definitions and launch scripts and removes the sidecars it does not contain.

Use `meiva stop` to stop the local host, sidecars, web, and optional bridges
via `meiva-root` while keeping `meiva-root` running. `meiva start` starts them
back through `meiva-root` and verifies health endpoints.

### Changing `host.json`

Edit the file, then run `meiva stop` and `meiva start`. Every start has the active release make the
service definitions from `host.json` as it is then
([why](../decisions/runtime/hosts/2026-12-25-the-release-that-runs-makes-its-services.md)).

- A file that cannot be read, or that gives no Host that could run, fails the start with the reason.
  It names the fields and what is wrong with them, never their values. Services that run go on as they
  are, and `meiva stop` and `meiva fleet status` still work.
- `meiva start` leaves a running service alone. If one runs with other settings than `host.json` has
  now or from another release than the active one, or the Host was already asked to stop, the start
  changes nothing, names it and asks for `meiva stop` first. After an update that was interrupted,
  `meiva stop` and `meiva start` therefore lead to the active release.
- Do not edit the file while a start or an update runs. An update that finds an edit before it stops
  anything goes no further. After the Host has started, an edit since the beginning fails the update or
  the start, because the Host may have read something else than its services were made from. `meiva stop`
  and `meiva start` apply the file as it is then.
- A stop, a start and an update touch only services whose installed definition runs a launch script of
  this Host home. A label in `host.json` that any other service has is refused. Without
  `deploy.web_label`, the web server is the one of this Host home that is installed as
  `meiva.web.<node>`, if there is one.
- `deploy.root_port`, `peer.host` and `deploy.env` also belong to the root itself, whose own definition
  only `meiva root install` writes: run that too after changing one of them.
- After a reboot launchd loads the installed definitions, so an edit without a stop and a start does
  not reach them.

### Installing Meiva Harness locally

Set `meiva_harness_executable` in the Host bootstrap to the absolute
`<effective MEIVA_HOME>/harness/current/bin/meiva-harness` path. `meiva update`
builds the MH wheel, checks that it reports the release's commit and switches the
`harness/current` selector for Hosts that configure it. Retain prior MH releases
until sessions using them have exited. The harness owns
`<effective MEIVA_HOME>/harness/state/agents/<uuid>/meiva_harness.db`.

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

Each host serves its API on loopback `:8280` (the Agent Host browser port) and its web
console from the Next.js app on loopback `:8290`. Another host reaches it at its peer
listener (`peer` in `host.json`); a browser elsewhere comes through a configured HTTPS
name that leads to the web server. The access model below is the
authoritative description of ports and trust boundary.

### Access model — tailnet reachability + authenticated peers

The cluster is a trusted personal group of hosts on one Tailscale tailnet; the hosts
and the user's own devices (laptop, phone) are **one trust group**. Public ingress is outside
Meiva: a public HTTPS entry, when configured, is external
infrastructure (for example a tunnel or reverse proxy, with network tools kept
out of the repository). Reachability is not trust: peers authenticate with the
shared cluster bearer token, and every user route requires a bearer token or a
session, except from the host itself
([reachability and credentials](data/reachability-and-credentials.md)). From another
device the user opens:

- `https://<name>` — the web page, through a proxy that forwards to the web server.
  The Host refuses a name that is neither its own local address nor configured.

The tailnet's WireGuard encryption carries every cross-host path, so there is no
separate transport-encryption declaration. Cookie-authenticated state changes
reject a present, non-allowlisted `Origin`. The Host admits its own local addresses;
`--browser-origin` in the Agent Host launch arguments admits an HTTPS origin, which
signs in.

## Credential rotation

All operator, browser, CLI, peer, and shared-service bearer tokens live in the single unified
`<host_home>/meiva.token` file (mode `0600`, 32–256 URL-safe chars). Rotate it by writing the
same new random value to every host's `meiva.token` file and restarting each host (and shared
`memory-search` if enabled); there is no signed membership to revoke (see
[reachability and credentials](data/reachability-and-credentials.md)).

**Provider API key rotation** — mint the new key in each console, then update its
`NAME=value` line in the host credentials file named by `host.json`
(`credentials_file`; mode `0600`, owned by the host user). The host reads that
file once at boot and the `memory-indexer`/`memory-search` sidecars read it when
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

Not automated: each is a manual console visit, and several have no
programmatic rotation API at all.

## Code flow & Events

Events are local log lines: see
[base.telemetry](../../base/telemetry/README.md). Interrupt and control belong to [the agent graph](../../meiva_harness/agent/graph/docs/graph.md).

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

Resource oversight is the **cluster-user agent's judgment**, never a hardcoded limit in framework code: whether a
saturated box is a runaway or a PyTorch job doing exactly what it was asked
depends on machine specs and co-tenancy, which the kernel cannot know. The
same boundary is why `execute_code` has no compute budget. The
user reads error and warning volume in each host's log and host utilization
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
| why did a daemon vanish | its log file: a daemon logs the traceback of the failure that ended it before it exits |
| an agent's exec subprocesses | `$MEIVA_HOME/logs/agent-{N}.log` (every exec subprocess of the agent appends) |

### Is this process supervised, and by which home?

A pid does not say who will restart it, and a service that answers on its port can
be one launchd has never heard of. Read the installed launchd jobs rather than
the command line:

1. **Ask launchd.** Managed jobs are LaunchAgents installed under
   `~/Library/LaunchAgents/`: `meiva.host.<node>` (Agent Host),
   `meiva.web.<node>` (loopback web server),
   `meiva.host.<node>.sidecar.<kind>` (managed sidecars), and
   `meiva.bridge.*` (external bridge jobs). `launchctl print gui/<uid>/<label>`
   prints the loaded job's pid and program arguments; `launchctl list | grep 'meiva\.'`
   names the loaded labels. Host plists launch
   `<host_home>/bin/node_entry.py --home <host_home> --config <config>`; web
   plists launch `<host_home>/bin/web_entry.py --home <host_home> --port <port>
   --gateway-port <port> --host <host>` (with optional `--node-bin`). Both
   resolve `<host_home>/current` at exec, so the plist arguments do not name the
   release. Identify the release with `readlink <host_home>/current` or
   `deploy_tools status`.

   ```bash
   launchctl print "gui/$(id -u)/meiva.host.<node>" | grep -E 'pid =|program ='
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

See [component operations](../../meiva_meta_harness/cli/commands/observability/docs/log-maintenance.md).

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
markers left in is committed silently — and the stock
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
  (`meizel-check-full`; CI runs it in its own `locality` job, on every PR), `frontend-tsc`, `frontend-eslint-full`,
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
processes: the Agent Host (`meiva.host.<node>`), the loopback web server
(`meiva.web.<node>`), the managed sidecars
(`meiva.host.<node>.sidecar.<kind>`) and external bridge jobs
(`meiva.bridge.*`). `host_deploy` renders and installs the host, web and
configured sidecar plists through `ProcessSupervisor`. The native
evidence that matters is the loaded launchd
job and its listener: `launchctl print gui/<uid>/<label>` shows the loaded pid
and arguments, and `deploy_tools status` prints current and previous releases.

`meiva stop` stops the local host, sidecars, web, and optional bridges through
`meiva-root` while keeping `meiva-root` alive; `meiva start` starts them back
through `meiva-root` and verifies health. A failed update stops where it is and leaves the host on
the release it reached; the repository has no rollback ([manual recovery](#manual-recovery)).

There is no local branch-preview controller: validate a branch with CI and the
throwaway test clusters.
