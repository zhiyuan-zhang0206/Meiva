---
name: ops
description: "Operates Meiva agent hosts and runtime sessions. Use when deploying, updating, rolling back, releasing, or inspecting a host."
---

# Meiva Ops — Host Deployment & Maintenance

This sub-skill covers the operational verbs: deploying, updating, rolling back
and inspecting an agent host, and understanding its runtime layout.

## Host / Machine Model

Hold this mental model once and the commands stop looking arbitrary.

- The **agent host** (`services/agent_runner/agent_host/`) is what runs in
  production on a machine: it runs that machine's agents, keeps each agent's
  state in its own SQLite `agent.db`, and serves `/api/*` on `:8280` (peer RPC on
  `:18280`, healthz on `:18281`, signed peer deploy on `:18282`, web UI on `:8290`).
  It is configured by `host.json`; all state is SQLite.
- The **host home** (default `~/.meiva/host`) is the deployer's layout:
  `releases/`, the `current` and `previous` release links, `host.json` (the host
  startup configuration), `state/` (`host.db`, `agents/<uuid>/agent.db`,
  `deploy-runs/`) and `logs/` (`host.jsonl`, the host's log, and `agent-host.err.log`, its crash
  output). The agent host runs as a launchd
  LaunchAgent whose plist the deployer renders.
- A **machine** is a named box. Every agent records the machine it lives on
  (the machine column of `meiva agents ls`); when a task needs a capability your
  box lacks, spawn a peer on a machine that has it.


## Start, stop, deploy, inspect and roll back

Run `meiva stop` to unload the local host job and wait for its exit. Run
`meiva start` to load the installed job for the current release and wait for
the host and browser health checks. Sidecars stay running.

Hosts are deployed by the agent-host deployer, `python -m scripts.host_ops.host_deploy`
(flags in `scripts/host_ops/host_deploy/cli.py`). Its `host` commands act on one
host's home (`--home`, default `~/.meiva/host`); `fleet` rolls a release across the
hosts named in the fleet deploy config. Every command prints its result as JSON.

```bash
python -m scripts.host_ops.host_deploy status
              # the host home's layout: current and previous release, installed releases
python -m scripts.host_ops.host_deploy host stage --source <checkout> --sha <sha>
              # stage a release (the checkout needs its own .venv) and run its preflight;
              # prints the release id
python -m scripts.host_ops.host_deploy host activate --release <id>
              # wait until no turn is running (--drain-timeout-s, default 120; --force skips),
              # back up host.json and the state databases, point `current` at the release,
              # restart the LaunchAgent and health-check it; a failed health check restores
              # the previous release
python -m scripts.host_ops.host_deploy host rollback
              # point `current` back at `previous`, restart and health-check
python -m scripts.host_ops.host_deploy host prune --keep 5
              # releases beyond the newest 5 (a dry run; --apply deletes them)
python -m scripts.host_ops.host_deploy fleet --ref <sha>
              # run on the controller: deploy the ref to every host in
              # ~/.meiva/fleet-deploy.json in parallel over the peer API; nothing switches
              # unless every host prepares, and all hosts roll back unless all are healthy
python -m scripts.host_ops.host_deploy inspect <release_id>
              # per-stage timing of a recorded release (--json for the raw record)
```

The `web` commands (`web stage|activate|rollback|prune|render-plist`) do the same
for the Next.js web UI.

For what a planned restart does to running turns, and for recovery, use the shared
`docs/conventions/operations/graceful-maintenance.md` in the Meiva source checkout.

**Bring-up ordering is strict.** Agent processes are never started directly —
they are always created through the agent host (`meiva.agents.spawn` and the
frontend both go through it). So **the host must be up before agents are
spawned**; a spawn issued before it is up has nowhere to land.

## Update and recover

Hosts are deployed by the agent-host deployer (`scripts/host_ops/host_deploy/`,
`python -m scripts.host_ops.host_deploy --help`). Explicit user instructions and
user-authorized maintenance or hotfix windows take precedence over the generic
cautions below; a one-off operation the user authorized needs no PR or CI roundtrip.

The deployer's `status` and `meiva agents ls` provide observations, not permission
to update a host.

## Update safety discipline

- **Merge is not runtime health.** Unless the user directs otherwise, deploy a
  fixed SHA with user authorization for production. The `fleet` result per host
  is the verdict.
- **Retain executing code.** Never change the checkout, interpreter or libraries
  underneath a serving process: stage a new release and activate it, which
  restarts the host onto it.
- **Recover by rerunning.** After a failure, fix the cause and rerun `fleet`; a host
  whose health check fails has already rolled itself back. Otherwise point `current`
  back at `previous` with `host rollback`. Do not use raw signals or hand-edited state.
- **Inspect the running implementation first.** A new mechanism cannot protect
  the deployment that introduces it. Respect any explicit CI-only or
  no-local-run constraint.

## Resource Oversight

Read [resource diagnosis](references/resources.md) when investigating host or
host pressure. Identify the consumer and compare deployment thresholds
before acting; readings alone do not authorize a production change.

## Sessions

Read [sessions](references/sessions.md) when inspecting session names, logs,
environment forwarding, or shell survival. Shell sessions can continue between turns. A release
closes the targeted agent's sessions.
