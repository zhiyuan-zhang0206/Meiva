# Meiva Quickstart

From a fresh checkout to a running agent host.

Meiva is a **code-execution** multi-agent system. Agents act by writing Python code —
they can spawn each other, communicate, and self-upgrade. Each machine runs an agent
host, which keeps every agent's state in its own SQLite `agent.db`; the `meiva` command
operates a host's agents, schedules, extensions, logs and jobs.

---

## Prerequisites

| You need | Details |
|----------|---------|
| macOS or Linux | The agent-host deployer (Step 4) installs hosts as macOS LaunchAgents. |
| Model credentials | An API key such as Anthropic (`ANTHROPIC_API_KEY`), DeepSeek (`DEEPSEEK_API_KEY`) or OpenAI (`OPENAI_API_KEY`), or a signed-in Claude Code / Codex CLI for agents on those harnesses |
| Git and uv | For cloning the repo and installing its locked Python dependencies |
| A terminal | All commands in this guide run in a terminal |

---

## Step 1: Clone and install

```bash
# Clone a checkout; the host runs from releases staged out of it, never from the checkout
git clone https://github.com/zhiyuan-zhang0206/Meiva.git ~/Meiva && cd ~/Meiva

# Install dependencies + the `meiva` CLI; nothing is started
uv sync
```

`uv sync` installs the locked Python dependencies into `.venv` (fetching Python
3.12 through uv when needed) and the `meiva` CLI as `.venv/bin/meiva`. It installs
no host packages and starts no process.

---

## Step 2: Configure the agent host

An agent host is configured by one file, `<node-home>/node.json`: the node name, its
signed membership, its agents and their workspaces, the harness executables, the local
API port and the private operator token file. The deployer's default node home is
`~/.meiva/host`. [Host-local agent host](services/agent_runner/agent_host/lifecycle/docs/host-local.md#startup-configuration)
gives the minimal shape of a fresh single-node configuration and how each field is
produced.

> For provider configuration, see [`.env.example`](.env.example) and the
> [secrets reference](meiva_builtins/skills/platform/meiva-guide/deploy/references/secrets.md).

---

## Step 3: Run it and create your first agent

From the checkout, with the node home in `NODE_HOME`:

```bash
MEIVA_HOME="$NODE_HOME" uv run --frozen --no-sync python \
  -m services.agent_runner.agent_host.invocation.host_runtime \
  --home "$NODE_HOME" --config "$NODE_HOME/node.json"
```

A signed node configuration may begin with an empty `agents` list; allocate a new
agent while the host is stopped, as
[creating a new local Agent](services/agent_runner/agent_host/lifecycle/docs/host-local.md#creating-a-new-local-agent)
describes. The next start verifies it and activates it.

---

## Step 4: Deploy the host as a service

Hosts that run for good are deployed by the agent-host deployer, run from the checkout:

```bash
.venv/bin/python -m scripts.host_ops.host_deploy --help
.venv/bin/python -m scripts.host_ops.host_deploy host render-plist   # print the host's LaunchAgent plist
.venv/bin/python -m scripts.host_ops.host_deploy host stage --source ~/Meiva
.venv/bin/python -m scripts.host_ops.host_deploy host activate --release <release_id>
.venv/bin/python -m scripts.host_ops.host_deploy status
```

`host stage` prints the staged release as JSON (its `release_id`). `host activate` points
`current` at that release, restarts the host service and waits for its health probe;
if the probe fails the host stays on the new release and the command exits nonzero.
`status` shows the host home's current and previous releases and the staged ones. The `web` subcommands (`web render-plist`,
`web stage`, `web activate`, `web prune`) do the same for the web UI.

---

## What just happened?

```
┌── Your machine ──────────────────────────────┐
│                                                │
│  Agent host   ←──  Runs the node's agents      │
│  agent.db     ←──  One SQLite store per agent  │
│                                                │
│  ~/Meiva/  ←──  Checkout (git repo)            │
│  <node-home>/current  ←──  Running release     │
│  <node-home>/node.json  ←──  Host config       │
└────────────────────────────────────────────────┘
```

---

## Next steps

- **[Deploy guide](meiva_builtins/skills/platform/meiva-guide/deploy/SKILL.md)** — Host deployment and updates, package mirrors
- **[Architecture overview](docs/README.md)** — Understanding components and data flow
- **[Dev environment setup](docs/conventions/dev-setup.md)** — If you want to contribute
- **[Skill system](docs/skills/skills.md)** — What agents can do

---

## FAQ

### `meiva: command not found`

`uv sync` installs the CLI into the checkout's virtualenv. Run it as
`.venv/bin/meiva` from the checkout, or put that directory on PATH:

```bash
export PATH="$HOME/Meiva/.venv/bin:$PATH"
# To make it permanent, add the line to ~/.bashrc or ~/.zshrc
```

### Model API errors

Verify the API key you configured is correct, and for Claude Code or Codex agents that
the CLI is signed in on this machine.

### Where did the start and stop verbs go?

The legacy PostgreSQL/Redis cluster lifecycle CLI (its init, start, stop, restart,
status and cluster verbs) was retired. Hosts are run and deployed as described above.

### How to update

Hosts are deployed by the agent-host deployer (`python -m scripts.host_ops.host_deploy --help`):
`host stage` and `host activate` for a new release; a failed update stays where it stopped, so
repair it by hand; see [the runbook](docs/conventions/runbook.md#updating-a-networked-cluster). Never
`git pull` by hand on a production checkout.

---

## Getting help

- Read the [full documentation](docs/conventions)
- File a [GitHub Issue](https://github.com/zhiyuan-zhang0206/Meiva/issues)
