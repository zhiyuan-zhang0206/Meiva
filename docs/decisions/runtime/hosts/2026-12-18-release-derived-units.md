# Release-derived launchd units: one renderer, stable plists, cutover as the only deploy

## Context

Station 1 of [the five-station architecture](../../2026-12-17-five-station-post-pg-architecture.md)
makes `host_deploy` the only deploy path. After #10119 and #10139, the cutover
(`scripts/host_ops/host_deploy/cutover_bootstrap.py`) is the only path in use: every recovery point
on company-air since 2026-12-17 16:07 is a `cutover-rel-*`. A unit on a host is still not derived
from the release, though. Line numbers below are on `origin/main` `a80aad0662`.

- **Values are carried, not derived.** A sidecar's arguments and environment are copied from its
  installed plist (`cutover_bootstrap.py:349-353`). The host plist is re-derived from the installed
  one (`plist.py:112-151`, `services/agent_runner/host_deploy/plist.py:234-279`). A value that once
  entered a plist stays there. Because launchd keeps the arguments it loaded, any changed plist needs
  `bootout` and `bootstrap` (#10119).
- **Six plist generators.** They are the cutover, `single_origin.py` (cloudflared), `tailscale_keeper.py`,
  the external bridge CLI (`services/external_bridge/core/launchd.py:146`), the permissions helper
  (`services/desktop/permissions_helper/lifecycle.py:382`) and `scripts/host_ops/metaharness_observability.py`.
  The keeper runs `current/.venv/bin/python` directly (`tailscale_keeper.py:88-92`). The cutover never
  restarts bridges, so after a deploy the antigravity bridge on macbook-air keeps running old code.
- **Every deploy restarts every unit.** The cutover boots the host out and back in
  (`cutover_bootstrap.py:122-129`) and reloads or `kickstart -k`s every sidecar and web
  (`:537`, `:172-174`), even when the report says `changed: false`.
- **Every deploy sends the full tree.** The cutover passes `base_release_id=None` (`:693`). Release
  commits have no parent (`git_store.py:1-7`), so even a based bundle is full. Measured on
  `e13ba8595d → a80aad0662`, a bundle with and without `^base` was 13,684,377 bytes either way.
  `git pack-objects --revs --thin` with the target's current source tree as the negative produced
  454,792 bytes, and `index-pack --stdin --fix-thin` applied it to a store holding only the old
  release in 0.02 s (`git fsck` clean).
- **Every host builds the same thing.** Each host runs `uv sync` for each release (`:503-506`) and its
  own `next build` (`:508-511`; `shared_pools.py:228-271`). That is 10–16 s on each of four hosts. One
  web build is 52 MB, of which 18 MB has no maps and compresses to 6.7 MB, and 304 of its 450 files
  match the previous build. Measured controller-to-host ssh throughput: macbook-air 7.6 MB/s,
  company-air 1.6 MB/s, company-mini 1.2 MB/s. Shipping the build therefore saves CPU on production
  hosts, not wall time.
- **The run is blind and fragile.** The outcome JSON holds only `ok`, `release_id` and `detail`
  (`:110`). A remote cutover script runs attached to its ssh session (`:609`), so a dropped connection
  kills it partway through the switch. The drain runs from the controller before the script starts
  (`:582`), and quiesce is one-way (`host_runtime/quiesce.py:28-31`). A connection lost between the two
  leaves a host that claims no turns until it restarts. Nothing prevents two cutovers from running at
  once.
- **Nothing is cleaned up.** Hosts keep 18–27 releases. The `releases/` directory is 10 GB on macmini
  and 13 GB on macbook-air. The macbook-air `deploy.git` is 305 MiB in 21 full packs. Staging adds
  346 MB and backups 234 MB on company-air.
- **The existing restart rules are wrong.** `affected_services` (`services/.../plist.py:623-660`) is
  deleted by #10139. Its watch lists miss real imports: browser, browser-mcp and computer-mcp import
  `services/desktop/sidecar_launch.py`, computer-mcp imports `services/desktop/remote/`, and
  memory-search imports `services/pidfile.py` (measured import closures). Restarting is not free: the
  pty-sessions daemon closes every live session when it stops (`pty_sessions/daemon.py:1-6`). Over
  company-air's 22 release pairs, the old prefix rules restart pty-sessions 16 times, package
  prefixes derived from its import closure 13 times, and its exact file closure 10 times.
- **`com.meiva.*` is not ours to sweep.** Agents create their own LaunchAgents there: besides the
  permissions helper, 21 on macmini and 12 on company-mini. Deploy-owned labels are
  `io.meiva.host.<node>[.*]`, `io.meiva.web.<node>` and `io.meiva.bridge.*`.

The installed launch facts also differ per host. Examples are the host `--browser-origin` and
`--external-mcp-issuer-url` flags, `--web-upstream-port` (macmini and macbook-air only), OTLP
endpoints (4318, or 4319 on macbook-air), the sidecar set (company-air has no computer-mcp or
pty-sessions) and a Claude OAuth token in macmini's host plist environment. Those facts have to move
somewhere explicit.

## Decision

### Units are rendered by the release they run, from declared inputs

- **The release owns the unit table.** `scripts/host_ops/host_deploy/units.py` declares the kinds
  `host`, `web`, `browser`, `browser-mcp`, `computer-mcp`, `pty-sessions`, `cloudflared`,
  `tailscale-keeper` and `bridge` (one unit per instance). For each kind it gives a release-relative
  launch spec (argv, env, working directory, referenced files), the launchd keys and the watch
  prefixes of its restart rule. Memory, collector and LGTM kinds are not added now; the table is
  where they go.
- **Per-host inputs live in the fleet configuration.** Its host entries
  ([host configuration topology](2026-12-18-host-config-topology.md)) get typed unit inputs: the
  sidecar set, extra host flags, the OTLP endpoint, cloudflared, bridges, the keeper and an explicit
  `retire_labels` list. The renderer validates them; host flags are parsed with the release's own
  `build_arg_parser`. An installed plist is never read back as input.
- **Units carry no secrets.** Credentials are the host's own 0600 files in `<host home>/credentials/`
  ([host credential files](2026-12-18-credential-files.md)). The migration writes macmini's
  `CLAUDE_CODE_OAUTH_TOKEN` there, checked by comparing hashes, and the rendered host unit no longer
  carries it. No path copies an installed plist's environment forward.
- **The target renders with the staged release.** Staging runs `<R>/.venv/bin/python -m
  scripts.host_ops.host_deploy.units render` into `<R>/.meiva-units.d/<inputs digest>/`. The switch
  points the `<R>/.meiva-units` link at it. Pointing `current` at an older release brings back that
  release's own units; a fleet configuration change on the same release is a new digest and a link
  flip, never an in-place rewrite.

### Stable plists and one launcher

- **Every plist is the same launcher.** Its arguments are `<toolchain python> -I <H>/bin/node_entry.py
  --unit <name> [--instance <id>]` with the table's launchd keys. A plist changes only when a unit
  is added or removed or a launchd key changes. Labels keep their current names.
- **`node_entry.py` stays a stdlib exec shim.** It resolves `<H>/current/.meiva-units/units.json`,
  and execs. It reads no secrets and keeps no records. During the transition it also accepts
  the old `--home/--config` and `--module … --` forms; S3c deletes them.

### Restart rule

A unit restarts when its rendered spec digest differs from the one last applied
(`state/units-applied.json`), or when `git diff --name-only` between the release it runs and `R`
touches its watch prefixes. The release a Python unit runs is read from its process argv
(`releases/<rid>`); a unit with no process counts as affected. `uv.lock`, `pyproject.toml` and
`node_entry.py` are in every Python unit's prefixes. The **host always restarts**, because the drain
that precedes it is one-way. The keeper is a `StartInterval` job that picks up `current` on each run
and is never restarted. A test computes each Python kind's static import closure with the CI
selector's import facts (`scripts/ci/test_impact.py`, 0.3 s in a prototype) and fails when the
closure leaves the kind's prefixes. Restarts of one switch run concurrently. A KeepAlive unit gets
`launchctl kill SIGTERM`, a wait for a new pid, then `kickstart -k`
(`services/agent_runner/host_deploy/launchd.py:25-62`); a changed plist gets bootout and bootstrap.

### The switch

One stdlib-only target program, `scripts/host_ops/host_deploy/target.py`, has `stage` and `switch`
subcommands. The controller pipes its own copy to `<toolchain python> -I -` over ssh, or runs it
locally. Each subcommand takes `fcntl.flock(LOCK_EX | LOCK_NB)` on `<H>/state/deploy.lock`, so a
second deploy fails fast. `stage` writes the staged marker last; `switch` refuses a release without
one and re-stages a worktree that has none. `switch` detaches into its own session and writes
`state/deploy/<attempt>/status.json` after every stage. In order, it:

1. Creates the attempt record with `O_EXCL`: from release, `previous`, target, inputs digest, and a
   snapshot of managed plists, entrypoints, links and config. A re-run of the same attempt reuses
   it. An unfinished attempt to another target makes `switch` refuse; the fix is to re-run that
   attempt's ref.
2. Backs up `host.db` once per attempt and verifies the copy with `quick_check`.
3. Installs the staged `host.json` changes against their planned sha, then the cluster token, the
   token-file migration, `bin/` entrypoints and the `meiva` link, as today.
4. Flips `<R>/.meiva-units`, then `current`; `previous` becomes the from release only when it differs
   from `R`.
5. Writes changed plists atomically and installs them. Retires labels that the previous applied set
   installed and `R` does not define, plus the host's `retire_labels`: backup, delete the file,
   bootout. Other labels in the deploy-owned namespaces are reported as `orphans`.
6. Drains the host, then restarts the host and every affected unit concurrently. From the drain on,
   every exit path restarts the host.
7. Checks readiness until `health_timeout_s`: the existing probes (`cutover_bootstrap.py:176-180`:
   sidecar `/healthz`, the host `/healthz` carrying the sha, web `/login` 200), every Python unit's
   argv on `R` or unaffected, and every restarted pid unchanged for 5 s.
8. On failure, restores the snapshot and converges to it by the same rule. `host.db` is not restored;
   migrations are expand-contract. The outcome reports `rolled_back` and `rollback_ready`.
9. Writes the outcome JSON: `ok`, stage timings, refused-connection milliseconds per listening port
   (a connect probe every 100 ms from before the drain to readiness), the installed, restarted and
   retired units, and `orphans`. Then runs cleanup.

### Staging, transfer, pools and cleanup

- **Transfer.** The controller reads the target's `current/.meiva-release.json` and sends
  `pack-objects --revs --thin` with that source tree as the negative. The target runs `index-pack
  --stdin --fix-thin` and `update-ref`; if that fails, the controller sends a full pack.
- **The venv** is pooled under `shared/venvs/<sha256(pyproject.toml, uv.lock)>`; the release `.venv`
  links to it. The project is not installed into it (`--no-install-project`, `:504-506`), so releases can
  share it. **node_modules** stays pooled by its pnpm inputs.
- **Bytecode** is compiled into the release (0.7 s for 1,679 files, niced, `-j 2`). Rendering and the
  `env -i … -I` entrypoint check are the preflight.
- **Cleanup** runs after an ok switch: keep the 5 newest releases plus `current`, `previous` and every
  release a live process runs; `worktree remove --force`, `update-ref -d`, `worktree prune`,
  `gc --auto`; drop unused pool entries and the staging directory; keep 5 `host.db` backups.
- **Web is built once,** last. The controller builds `.next` per `ui/web` tree digest and ships it
  without `cache/` or maps to a host whose current release has another digest. The target checks its
  sha256, unpacks it through a temporary directory and rename, and rewrites the two files that hold
  absolute paths (`required-server-files.json` and `.js`). Otherwise it clones `.next` from its
  current release. The per-host `next build` and `shared/web-builds` are then deleted.

### One command, canary first

`python -m scripts.host_ops.host_deploy deploy --ref <sha>` stages every target in parallel, switches
the canary (the first fleet host that is not the controller's own) and waits, then switches the rest
in parallel, starting the controller's own host last. It stops after a failed canary. While it
stages and switches the canary, it waits for the target commit's required checks on `main`
(`gh api` check runs). The fleet step starts on green with no human gate; a failed or missing
check fails it fast, and the canary stays on the new release and is reported. It prints one
JSON with per-host `pack`, `transfer`, `materialize`, `venv`, `web`, `preflight`, `drain`, `switch`
and `ready` timings. It is re-entrant: a target whose last outcome is ok for this ref and inputs is
reported, not touched, so a re-run is also the status after a controller loses its own process tree.
The dry run renders every target and prints each unit's launch difference (argv, env, working
directory).

### Migration preserves behavior

The operator writes each host's unit inputs from the installed plists. The first apply goes ahead
only when the dry-run difference is the plist form and listed dead values, such as `MEIVA_NODE_CHAT`,
which has no reader. The front door on company-air and company-mini, dropping the `:3000` origins,
the merged browser (`browser --mcp-socket`) and launchd `Sockets` come later as separate steps.

### Later and out of scope

- **launchd `Sockets` for `:8280`** come only after a probe on a macOS CI runner shows that
  connections queue across a restart. The host would adopt the socket through
  `launch_activate_socket` (ctypes) and uvicorn's `fd=`, which 0.52.4 accepts.
- **macOS only.** `switch` is the launchd supervisor; this replaces the `ProcessSupervisor` line of the
  five-station decision. systemd and the OCI mode wait until a Linux host exists.
- **The permissions helper and the observability jobs stay outside the table.** The helper waits for
  its TCC ancestry decision. Observability follows C1 (no central telemetry): the LGTM and collector
  jobs are deleted, not migrated, by C1's own slices.

## Acceptance

| Metric | How it is measured | Expected |
|---|---|---|
| commit→live ≤ 8 min | merge time to the last host's `ready` | Deploy wall ≤ 2 min with no operator wait; CI duration is Station 5's |
| deploy machine time ≤ 60 s | sum of deploy stages except `drain` | `drain` keeps today's 120 s bound and reports the turns it interrupted |
| refused window per host | `refused_ms` per port in the outcome | Measured in S1; `Sockets` only if it pays |
| plist generators 6 → 1 | generator code paths | 6 → 3 here; → 2 when C1 deletes the observability generator; the helper is decided apart |
| 0 units on old code | readiness argv check | Enforced; a violation fails the switch |
| 0 legacy or orphan labels | `orphans` plus `retire_labels` | 0 outside the deferred observability labels |

## Alternatives rejected

- **Keep deriving from installed plists.** This carries every past value forever, and it is the cause
  of #10119.
- **Render on the controller with the controller's code.** A rollback would then render with the wrong
  code.
- **Restart every unit on every deploy.** pty-sessions would end live sessions on 22 of 22 deploys, web
  would drop the UI and cloudflared the public tunnel for no change.
- **Generated per-unit file lists, or closures computed on the target.** The lists churn on every
  import change; target-side closures need dev tooling on production hosts.
- **Run records written by `node_entry`.** The process argv already says which release runs.
- **`git bundle`, `git push` or `git fetch` for transfer.** With parentless release commits, the edge
  negotiation sends the full tree (measured). Rebuilding the base release commit gives 52 KB, but it
  depends on bit-for-bit determinism for no visible gain.
- **Sweep the `io.meiva.*` and `com.meiva.*` namespaces.** It would remove agent-owned and observability
  jobs.
- **A shell cutover template, or transient `io.meiva.deploy.*` jobs for detaching.** The first is
  untestable; the second is the machinery #10139 deleted.

## Consequences

- **Interruption states.**
  - An ssh drop or a dead controller during `stage` changes nothing that serves; the re-run restages.
  - During `switch`, the detached program finishes alone; the re-run reports its outcome.
  - A target that crashes mid-switch boots its atomically written plists, which exec `current`. The
    re-run resumes the attempt, restarts the host and converges.
  - A switch that dies after the drain leaves its host quiesced until that re-run; `status.json`
    shows `drained`.
  - A failed readiness rolls back that host alone. A failed rollback reports `rollback_ready: false`
    and needs the manual fix in the runbook.
  - After a partial wave the fleet runs adjacent releases, as a rollout does today, until the operator
    fixes forward and re-runs `deploy`.
- **The rollback floor is the first units release.** `deploy` refuses older targets; fix forward. The
  first migration's own failed readiness restores the old-form snapshot.
- **Old orchestrators.** A checkout before S3b refuses a migrated host at plan time, before any drain:
  `derive_host_plist` requires the `node_entry --home --config` form
  (`services/.../plist.py:254-256`). The old cutover can still deploy the S3b release itself;
  `node_entry` keeps the old forms, and the migration happens at the next `deploy`. The runbook says
  to deploy only from a checkout at or after S3b.
- **A fleet configuration edit takes effect at the next deploy.** New inputs land expand-first.
- **Releases keep running across deploys.** An unaffected unit runs from an older release directory
  with identical watched files; cleanup keeps that release while the process lives.
- **Slices.** Each one leaves production working.
  - **S0:** the operator removes `controller_home`, `backup_host_db` and `web_health_timeout_s` from
    the controller's fleet configuration; old code accepts their absence. Then merge #10139. It
    deletes `affected_services`, `ensure_shared_venv`, `deploy_timings` and the bundle base; S1–S2
    bring those capabilities back in cutover form.
  - **S1:** the deploy-run timing contract, stage timings, the refused probe,
    the thin pack, and the canary with the CI wait, in the current cutover.
  - **S2:** the venv pool and cleanup.
  - **S3:** `units.py`, the closure test, `node_entry --unit`, `target.py`, target rendering, the fleet
    unit inputs and `deploy`. This is the migration on all four hosts.
  - **S4**, once S3 is live everywhere: delete `single_origin.py`, `tailscale_keeper.py`, the bridge
    `--install-launchd`, `web_entry.py`, the old `node_entry` forms, the plist carry-over code,
    `sidecar_units.py`, `host render-plist`, and the unused LGTM and memory takeover paths in
    `fleet_services.py`. Memory returns as a `units.py` kind with Station 4's memory work. A new host is a `deploy` with no installed units.
  - **S5:** the single web build.
  - **S6:** the separate behavior steps, one at a time, then `Sockets` if the probe passes.
