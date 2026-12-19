---
name: deploy
description: "Sets up a Meiva agent host on a new machine and deploys or updates it. Use for initial deployment, environment prerequisites, or host deployment."
---

# Deploy a Meiva agent host

Each machine runs an agent host: `services/agent_runner/agent_host/`, configured by its
host home's `host.json`, with `state/host.db` and one SQLite
`agent.db` per agent. The process is `services.agent_runner.agent_host` (`invocation.host_runtime`).
Hosts are deployed by `python -m scripts.host_ops.host_deploy` (`fleet`, `host`, `status`,
`inspect`), run from the source checkout.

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

Create the host home (the deployer's default is `~/.meiva/host`) and its closed bootstrap `host.json`:
the node name, its cluster and peer endpoints, the harness executables, the local API port and
the private operator token file. The Agent registry lives in `state/host.db`; seed it on a fresh
node with the registry seed command or the offline birth command. The
`services/agent_runner/agent_host/lifecycle/docs/host-local.md` in the source checkout
gives the minimal `host.json` shape, the foreground run command,
and how to create a new local agent. Secret values belong in private files or
environment input, not shell history, command arguments, or logs.

## Deploy and update

Deploy every host with one command, run on the controller (macmini) from a source
checkout that contains the target commit:

```bash
.venv/bin/python -m scripts.host_ops.host_deploy fleet --ref <sha>
```

It reads the fleet deploy config (`--config`, default `~/.meiva/fleet-deploy.json`) and
deploys all hosts named there in parallel through each host's peer API (`:18282`), with
no ssh. The config holds `controller_home` and a `hosts` map with peer addresses and update
timeouts. Each peer reads its build settings from its own `host.json` and restarts services
based on its installed units. The phases are not operator steps:

1. **Prepare.** Every host stages the release while it keeps serving. Prepare reads the host
   bootstrap and Agent registry and validates the derived host plist. The runtime validates
   Agent provider settings. An external Agent with unavailable launch files stays offline
   and reports the cause in the Host log. If any host fails to prepare, nothing switches.
2. **Activate.** Every host switches `current` to the release, restarts its services and
   checks each one. A host that passes prunes old releases locally. A host that fails stays
   where it stopped: nothing is restored.

Read the per-host state the command prints (outcome, `current`, `previous`, services
restarted, failed service). The update runs in its own session and logs to `<controller_home>/state/deploy-runs/fleet-<UTC stamp>.log`,
which the command relays. Merging a PR does not deploy it.

If a host did not end `ok` the command exits nonzero and the host stays as it stopped. The
repository has no rollback code or command; to return a host to `previous`, follow the
manual recovery in the runbook (outside the repository). `status`
shows a host's current and previous releases; `inspect <release_id>` shows the per-stage
timing of a release; `host prune` lists old releases to remove and removes them only with
`--apply`.

`fleet --help` and `host --help` own the flags. The single-host commands `host stage`
(`--source <checkout>`), `host activate --release <release_id>`, `host render-plist` and
`host token-file migrate|finalize` remain for one host; see "Cutover steps" in
`services/agent_runner/agent_host/lifecycle/docs/host-registry.md` in the source checkout
for the token-file steps. No deploy command writes `state/host.db`: the host reads its seeded
Agent registry from host.db, and a fresh node seeds it with the registry seed or offline birth
command.

Explicit user instructions and user-authorized maintenance or hotfix windows take
precedence over generic cautions; a one-off operation the user authorized needs no PR or
CI roundtrip.

## Dev worktrees

A worktree owns no host. Acquire dependencies into its own real `.venv` and
verify with selected tests and CI (`docs/conventions/dev-setup.md#development-in-a-worktree` in the Meiva source checkout).

## Verify the result

The `fleet` result is the verdict: every host `ok` means every host passed its health
check on the new release. `status` on a host shows its current and previous releases.
