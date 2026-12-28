---
name: deploy
description: "Sets up a Meiva agent host on a new machine and deploys or updates it. Use for initial deployment, environment prerequisites, or host deployment."
---

# Deploy a Meiva agent host

Each machine runs an agent host: `meiva_meta_harness/agent_host/`, configured by its
host home's `host.json`, with `state/host.db` and one SQLite
`agent.db` per agent. The process is `meiva_meta_harness.agent_host` (`invocation.host_runtime`).
Hosts are updated by `meiva update` (every Host: `meiva update --all`), run from the source
checkout.

The `docs/conventions/runbook.md` in the Meiva source checkout describes the runtime contract.
Use [secrets](references/secrets.md) for credential handling.
Use [harness distribution](references/harness-distribution.md) to put the external
coding CLIs on another machine — the vendor install, the state that can be copied,
and the logins that must be signed in per machine.

## Acquire dependencies

Use macOS or Linux. The deployer installs hosts as macOS LaunchAgents; on Linux, run the host
process under your own supervisor (`QUICKSTART.md`, Step 4).

Install Git and uv first. Clone a deploy checkout. The host never runs from it:
`meiva update` copies a release out of it into `<host_home>/releases/<release_id>`, and
the host runs from `<host_home>/current`.

```bash
git clone https://github.com/zhiyuan-zhang0206/Meiva.git ~/Meiva
cd ~/Meiva
uv python install
env -u VIRTUAL_ENV uv run --no-project --python 3.12 python meiva_meta_harness/cli/python_install.py \
  --locked --inexact
```

The dependency tool installs the canonical locked Python graph into the
checkout's `.venv`, created on the Python minor series `.python-version` specifies (the
series `uv python install` fetches there). It provisions no storage and
starts no service. Package-manager mirrors are configured separately; see
[mirrors](references/mirrors-cn.md).

## Configure the host

Create the host home (the deployer's default is `~/.meiva/host`) and its closed bootstrap `host.json`:
the node name, its cluster and peer endpoints, the harness executables, the local API port and
the private user token file. The Agent registry lives in `state/host.db`; seed it on a fresh
node with the registry seed command or the offline birth command. `QUICKSTART.md` in the source
checkout gives the minimal `host.json` shape, the foreground run command, and how to create a new
local agent. Secret values belong in private files or
environment input, not shell history, command arguments, or logs.

## Deploy and update

Deploy every Host with one command from a source checkout that contains the target
commit. Each Host needs its resident `meiva-root` (`meiva root install`, run once from a
logged-in Terminal):

```bash
meiva update --all --repo <checkout> --ref <sha>
```

It reads the Host addresses from this Host's `host.json` `peer.endpoints`, builds one
release archive and sends it to each `meiva-root` (`deploy.root_port`, default `18283`),
with no ssh. `--hosts` names the Hosts instead of `--all`, `--repo` selects another checkout,
and without either flag the command updates the local Host only. The phases are not user steps:

1. **Stage.** Every Host stages the release while it keeps serving. Stage checks free
   disk, reads the Host bootstrap and Agent registry and validates the derived Host plist.
   The runtime validates Agent provider settings. An external Agent with unavailable launch
   files stays offline and reports the cause in the Host log. If any Host fails to stage,
   nothing switches.
2. **Activate.** Remote Hosts activate in parallel, then the local Host. Each switches
   `current` to the release, restarts its services and checks each one. A Host that passes
   prunes old releases. A Host that fails stays where it stopped: nothing is restored.

Read the per-Host result the command prints (`--json` adds `current`, `previous` and the
restarted services). Merging a PR does not deploy it.

If a Host did not end `ok` the command exits nonzero and the Host stays as it stopped. The
repository has no rollback code or command; to return a Host to `previous`, follow the
manual recovery in the runbook (outside the repository). `meiva fleet status` shows each
Host's health and release.

To bootstrap a new Host, build `meiva-host-root` with Cargo as shown in
[`QUICKSTART.md`, Step 4](../../../../../QUICKSTART.md#step-4-deploy-the-host-as-a-service).
From the checkout's CLI, run `meiva root install --root-bin <absolute-binary-path>` and
`meiva update`. Run `meiva root install` again after the first update so the root unit runs
the binary under `current`. The first stage runs in the installer's Python environment. Later
stages use the selected release's environment. The host reads the Agent registry from
`state/host.db`. Seed a fresh Host with the registry seed or offline birth command.

Explicit user instructions and user-authorized maintenance or hotfix windows take
precedence over generic cautions; a one-off operation the user authorized needs no PR or
CI roundtrip.

## Dev worktrees

A worktree owns no host. Acquire dependencies into its own real `.venv` and
verify with selected tests and CI (`docs/conventions/dev-setup.md#development-in-a-worktree` in the Meiva source checkout).

## Verify the result

The `meiva update --all` result is the verdict: every host `active` means every host passed
its health check on the new release. `meiva fleet status` shows each host's release and says when
hosts run different ones.
