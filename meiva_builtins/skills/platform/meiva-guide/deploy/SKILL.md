---
name: deploy
description: "Sets up a Meiva agent host on a new machine and deploys, updates or rolls it back. Use for initial deployment, environment prerequisites, or host deployment."
---

# Deploy a Meiva agent host

Each machine runs an agent host: `services/agent_runner/agent_host/`, configured by its
host home's `host.json` (legacy fallback: node.json), with `state/host.db` and one SQLite
`agent.db` per agent. The process is `services.agent_runner.agent_host` (`invocation.host_runtime`).
Hosts are deployed by the cutover, `python -m scripts.host_ops.host_deploy.cutover_bootstrap`,
run from the source checkout.

The `docs/conventions/runbook.md` in the Meiva source checkout describes the runtime contract.
Use [secrets](references/secrets.md) for credential handling.
Use [harness distribution](references/harness-distribution.md) to put the external
coding CLIs on another machine — the vendor install, the state that can be copied,
and the logins that must be signed in per machine.

## Acquire dependencies

Use macOS or Linux. The cutover installs hosts as macOS LaunchAgents.

Install Git and uv first. Clone a deploy checkout. The host never runs from it: the
cutover ships a release out of it into `<host_home>/releases/<release_id>`, and the host
runs from `<host_home>/current`.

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

Create the host home (the default is `~/.meiva/host`) and its `host.json`:
the node name, its signed membership, its agents and their workspaces, the harness
executables, the local API port and the private operator token file. The
`services/agent_runner/agent_host/lifecycle/docs/host-local.md` in the source checkout
gives the minimal shape, how each signed field is produced, the foreground run command,
and how to create a new local agent. Secret values belong in private files or
environment input, not shell history, command arguments, or logs.

## Deploy, update and roll back

The cutover deploys a commit to the hosts named in a fleet deploy config (`--config`). A host
with an `ssh_target` is reached over SSH; one without it is this machine. A minimal config:

```json
{"hosts": {"mini": {
  "host_home": "/Users/me/.meiva/host", "host_label": "io.meiva.host.mini",
  "python_bin": "/opt/homebrew/bin/python3.12", "uv_bin": "/opt/homebrew/bin/uv",
  "node_bin": "/opt/homebrew/bin/node", "pnpm_bin": "/opt/homebrew/bin/pnpm"}}}
```

`scripts/host_ops/host_deploy/fleet_config.py` in the source checkout lists the optional keys
(`ssh_target`, `web_label`, ports, timeouts, `single_origin`) and the `services` block. Run it:

```bash
.venv/bin/python -m scripts.host_ops.host_deploy.cutover_bootstrap \
  --config <fleet.json> --repo ~/Meiva --ref <commit>            # dry run: the JSON plan
.venv/bin/python -m scripts.host_ops.host_deploy.cutover_bootstrap \
  --config <fleet.json> --repo ~/Meiva --ref <commit> --apply    # deploy
```

Without `--apply` it only reads the targets and prints the plan; `--targets` limits a run to
some of the config's hosts. With `--apply` it stages the release on every target, drains each
running host, copies its `host.db`, flips `current`, reloads the changed LaunchAgents and
health-checks them; a target whose health check fails is restored to its previous release,
plists and config. A rollback is a cutover to the earlier commit. The cutover section of
`services/agent_runner/agent_host/lifecycle/docs/host-local.md` in the source checkout gives
the details.

A new machine has no host LaunchAgent for the cutover to derive from. Print its first one
with `.venv/bin/python -m scripts.host_ops.host_deploy host render-plist --home <host_home>
--label <host label> --python-bin <python>` (each extra host flag as `--extra-arg=<flag>`),
save it as `~/Library/LaunchAgents/<host label>.plist` without loading it, add the host to
the fleet deploy config and run the cutover.

`python -m scripts.host_ops.host_deploy` also holds the host-home maintenance verbs:
`status` shows the current and previous releases, `host prune` lists old releases to remove
and removes them only with `--apply`, and `host token-file migrate` / `finalize` rename a
pre-rename host-local token file (the cutover runs `migrate`; see "Cutover steps" in
`services/agent_runner/agent_host/lifecycle/docs/host-registry.md` in the source checkout).

Merging a PR does not deploy it. Explicit user instructions and user-authorized
maintenance or hotfix windows take precedence over generic cautions; a one-off operation
the user authorized needs no PR or CI roundtrip.

## Dev worktrees

A worktree owns no host. Acquire dependencies into its own real `.venv` and
verify with selected tests and CI (`docs/conventions/dev-setup.md#development-in-a-worktree` in the Meiva source checkout).

## Verify the result

Check the JSON report the cutover prints (no `refused` targets, every target `ok`) and
`.venv/bin/python -m scripts.host_ops.host_deploy status`, which shows the host home's
current and previous releases. Request a small agent task only
after the host is healthy. Passing a package installation or a mocked test is not
evidence that a host is serving.
