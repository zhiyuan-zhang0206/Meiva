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
  `:18280`, healthz on `:18281`, the peer listener on `:18282`, web UI on `:8290`).
  It is configured by `host.json`; all state is SQLite.
- The **host home** (default `~/.meiva/host`) is the cutover's layout:
  `releases/`, the `current` and `previous` release links, `host.json` (the host
  startup configuration), `state/` (`host.db`, `agents/<uuid>/agent.db`,
  `deploy-runs/`) and `logs/` (`agent-host.err.log`). The agent host runs as a launchd
  LaunchAgent whose plist the cutover derives from the target release.
- A **machine** is a named box. Every agent records the machine it lives on
  (the machine column of `meiva agents ls`); when a task needs a capability your
  box lacks, spawn a peer on a machine that has it.


## Deploy / Inspect / Roll back

Hosts are deployed by the cutover, `python -m scripts.host_ops.host_deploy.cutover_bootstrap`,
run from a source checkout against the fleet deploy config (`--config`). Without `--apply` it
is a dry run that prints the JSON plan; `--targets` limits it to some of the config's hosts and
`--ref` picks the commit. A rollback is a cutover to the earlier commit. The cutover section of
`services/agent_runner/agent_host/lifecycle/docs/host-local.md` in the Meiva source checkout
describes what it stages, drains, backs up, reloads and health-checks.

```bash
python -m scripts.host_ops.host_deploy.cutover_bootstrap --config <fleet.json> --repo <checkout> --ref <commit>
              # dry run: each host's plan, plist changes and launchd's stale loaded arguments
python -m scripts.host_ops.host_deploy.cutover_bootstrap --config <fleet.json> --repo <checkout> --ref <commit> --apply
              # stage, drain, copy host.db, flip `current`, reload and health-check; a failed
              # health check restores the previous release, its plists and its config
python -m scripts.host_ops.host_deploy status
              # the host home's layout: current and previous release, installed releases
python -m scripts.host_ops.host_deploy host prune --keep 5
              # releases beyond the newest 5 (a dry run; --apply deletes them)
```

For what a planned restart does to running turns, and for recovery, use the shared
`docs/conventions/operations/graceful-maintenance.md` in the Meiva source checkout.

**Bring-up ordering is strict.** Agent processes are never started directly —
they are always created through the agent host (`meiva.agents.spawn` and the
frontend both go through it). So **the host must be up before agents are
spawned**; a spawn issued before it is up has nowhere to land.

## Update and recover

Hosts are deployed by the cutover (`scripts/host_ops/host_deploy/cutover_bootstrap.py`).
Explicit user instructions and
user-authorized maintenance or hotfix windows take precedence over the generic
cautions below; a one-off operation the user authorized needs no PR or CI roundtrip.

The `status` command and `meiva agents ls` provide observations, not permission
to update a host.

## Update safety discipline

- **Merge is not runtime health.** Unless the user directs otherwise, use a fixed
  target, verified recovery evidence and user authorization for production.
  Verify the selected service roster and representative agent progress after
  activation. Skipped checks are not successful checks.
- **Retain executing code.** Never change the checkout, interpreter or libraries
  underneath a serving process: cut over to a new release, which restarts the host
  onto it.
- **Recover by rerunning the step.** After a failure, fix the cause and rerun the
  failed step; a cutover whose health check fails has already restored the
  previous release. Unknown custody or a host whose last activation did not finish
  needs diagnosis, not raw signals or hand-edited state.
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
