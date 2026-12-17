---
name: deploy
description: "Sets up a Meiva agent host on a new machine and deploys, updates or rolls it back. Use for initial deployment, environment prerequisites, or host deployment."
---

# Deploy a Meiva agent host

Each machine runs an agent host: `services/agent_runner/agent_host/`, configured by its
host home's `host.json` (legacy fallback: node.json), with `state/host.db` and one SQLite
`agent.db` per agent. The process is `services.agent_runner.agent_host` (`invocation.host_runtime`).
Hosts are deployed by `python -m scripts.host_ops.host_deploy` (`inspect`, `host`, `web`,
`fleet --transport peer`), run from the source checkout.

The `docs/conventions/runbook.md` in the Meiva source checkout describes the runtime contract.
Use [secrets](references/secrets.md) for credential handling.
Use [harness distribution](references/harness-distribution.md) to put the external
coding CLIs on another machine — the vendor install, the state that can be copied,
and the logins that must be signed in per machine.

## Acquire dependencies

Use macOS or Linux. The deployer installs hosts as macOS LaunchAgents.

Install Git and uv first. Clone a deploy checkout. The host never runs from it:
`host stage` copies a release out of it into `<host_home>/releases/<release_id>`, and
the host runs from `<host_home>/current`.

```bash
git clone https://github.com/zhiyuan-zhang0206/Meiva.git ~/Meiva
cd ~/Meiva
uv python install
env -u VIRTUAL_ENV uv run --no-project --python 3.12 python cli/python_install.py \
  --locked --inexact
```

The dependency tool installs the canonical locked Python graph into the
checkout's `.venv`, created on the exact version `.python-version` pins (the
same version `uv python install` fetches there). It provisions no storage and
starts no service. Package-manager mirrors are configured separately; see
[mirrors](references/mirrors-cn.md).

## Configure the host

Create the host home (the deployer's default is `~/.meiva/host`) and its `host.json`:
the node name, its signed membership, its agents and their workspaces, the harness
executables, the local API port and the private operator token file. The
`services/agent_runner/agent_host/lifecycle/docs/host-local.md` in the source checkout
gives the minimal shape, how each signed field is produced, the foreground run command,
and how to create a new local agent. Secret values belong in private files or
environment input, not shell history, command arguments, or logs.

## Deploy, update and roll back

From the checkout, `.venv/bin/python -m scripts.host_ops.host_deploy --help` lists the
subcommands; each one's `--help` owns its flags.

- `host render-plist` prints the host's LaunchAgent plist.
- `host stage --source <checkout>` stages a release under the host home and prints the
  result as JSON, including its `release_id`.
- `host activate --release <release_id>` points `current` at that release, restarts
  the host service and waits for its health probe; a failed probe rolls back to the
  prior release.
- `host rollback` returns `current` to the previous release; `host prune` lists old
  releases to remove and removes them only with `--apply`.
- `host registry shrink` rewrites `host.json` to its node bootstrap once the Agent registry
  lives in `state/host.db`; `host registry export` writes the full legacy files back before
  rolling back to a release that predates the registry. `host registry import` runs the
  import every host start already runs; the cutover runs it before activation (see "Cutover steps" in
  `services/agent_runner/agent_host/lifecycle/docs/host-registry.md` in the source checkout).
- `host token-file migrate` copies a pre-rename host-local token file to its current name before
  activation; `host token-file finalize` removes the old file after the health check, alongside
  `host registry shrink` (same "Cutover steps").
- `web render-plist`, `web stage`, `web activate`, `web rollback` and `web prune` do the
  same for the web UI.
- `adopt --node <name>` adopts a legacy layout and renders the LaunchAgents; it is a
  dry run unless given `--apply`.
- `fleet --transport peer` deploys the backend and/or the web UI across the hosts named in
  the fleet deploy config (`--config`, default `~/.meiva/fleet-deploy.json`) over signed
  peer deploy (`:18282`); `--dry-run` plans without deploying.
- `inspect <release_id>` shows the per-stage timing recorded for a release.

Merging a PR does not deploy it. Explicit user instructions and user-authorized
maintenance or hotfix windows take precedence over generic cautions; a one-off operation
the user authorized needs no PR or CI roundtrip.

## Dev worktrees

A worktree owns no host. Acquire dependencies into its own real `.venv` and
verify with selected tests and CI (`docs/conventions/dev-setup.md#development-in-a-worktree` in the Meiva source checkout).

## Verify the result

Check the JSON each deployer command prints (`status` of `active` after
`host activate`) and `.venv/bin/python -m scripts.host_ops.host_deploy status`, which
shows the host home's current and previous releases. Request a small agent task only
after the host is healthy. Passing a package installation or a mocked test is not
evidence that a host is serving.
