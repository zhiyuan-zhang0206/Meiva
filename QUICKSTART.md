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
| macOS or Linux | On Linux you keep the host process running yourself (Step 4). |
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

A host keeps everything in one directory, the host home. These commands create it with a private
access token, a model key, the smallest `host.json` that can create an agent, and an empty database.
Put your key in first. If a command fails, the ones after it do not run:

```bash
export NODE_HOME="$HOME/.meiva/host"
(
  set -eu
  umask 077
  token=$(.venv/bin/python -c 'import secrets; print(secrets.token_hex(32))')
  mkdir -p "$NODE_HOME"
  echo "$token" > "$NODE_HOME/meiva.token"
  echo 'ANTHROPIC_API_KEY=<your key>' > "$NODE_HOME/credentials"
  cat > "$NODE_HOME/host.json" <<EOF
{
  "node": "my-host",
  "cluster": "my-cluster",
  "enable_sdk": true,
  "credentials_file": "credentials",
  "meiva_harness_executable": "$PWD/.venv/bin/meiva-harness",
  "deploy": {
    "python_bin": "$PWD/.venv/bin/python",
    "uv_bin": "$(command -v uv)",
    "host_label": "meiva.agent-host",
    "browser_port": 8280,
    "host": {"browser_session_db": "$NODE_HOME/state/node-browser-sessions.sqlite3"}
  }
}
EOF
  .venv/bin/python -m meiva_meta_harness.agent_host.invocation.host_runtime.registry.seed \
    --home "$NODE_HOME" --config "$NODE_HOME/host.json"
)
```

| Field | Meaning |
|---|---|
| `node` | This host's name |
| `cluster` | The name shared by all your hosts |
| `enable_sdk` | Lets the host create agents and gives agents the `meiva` SDK |
| `credentials_file` | Model keys, one `NAME=value` per line, relative to the host home ([names](meiva_builtins/skills/platform/meiva-guide/deploy/references/secrets.md)) |
| `meiva_harness_executable` | Runs agents on Meiva's own harness. To use a signed-in CLI, set `claude`, `codex` or `antigravity` to its absolute path |
| `deploy` | How this home's host runs. `meiva agents` reads `browser_port` here to find the host; Step 4 uses the rest |

`host.json` rejects unknown fields. The full list is `NodeConfig` in
[config.py](meiva_meta_harness/agent_host/invocation/host_runtime/config.py).

---

## Step 3: Run it and create your first agent

Start the host. It stays in the foreground and logs to `$NODE_HOME/logs/host.jsonl`:

```bash
.venv/bin/python -m meiva_meta_harness.deploy_tools.composition.host_runtime \
  --home "$NODE_HOME" --config "$NODE_HOME/host.json" --browser-port 8280
```

In a second terminal, from the checkout, create an agent and send it a message:

```bash
export NODE_HOME="$HOME/.meiva/host"
curl -sS http://127.0.0.1:8280/api/agents \
  -H "Authorization: Bearer $(cat "$NODE_HOME/meiva.token")" \
  -H 'Content-Type: application/json' \
  -d '{"machine": "my-host", "harness": "meiva", "model": "claude-opus-5-6", "reasoning_effort": "high", "label": "first agent"}'
.venv/bin/meiva agents ls
.venv/bin/meiva agents send --new-operation <agent uuid> "Hello"
```

If creation fails, the reply says why, and so does the log. The answer takes a few seconds. This prints only what the agent answered:

```bash
.venv/bin/meiva agents timeline <agent uuid> | .venv/bin/python -c '
import json, sys
for item in json.load(sys.stdin)["items"]:
    if item["kind"] == "assistant_message":
        print(item["payload"])'
```

### Web page (optional)

This setup has no web page: the browser port, on `127.0.0.1` only, serves the API and MCP. The
page is a second server, on port 8290, that forwards `/api` to the Host. It needs Node.js 22 and pnpm; `corepack enable` provides pnpm. Build and start it from the
checkout:

```bash
export NODE_HOME="$HOME/.meiva/host"
port=$(.venv/bin/python -c 'import json, sys; print(json.load(open(sys.argv[1]))["deploy"]["browser_port"])' "$NODE_HOME/host.json") &&
  export MEIVA_NODE_GATEWAY_URL="http://127.0.0.1:$port" &&
  cd ui/web && pnpm install --frozen-lockfile && pnpm run build && pnpm exec next start -H 127.0.0.1 -p 8290
```

`MEIVA_NODE_GATEWAY_URL` is the Host address the page forwards to. The build records it: without
it every `/api` request answers 404, and after changing `browser_port` you have to build again.

Then restart the host with `--browser-origin http://127.0.0.1:8290 --browser-origin
http://localhost:8290` added to its command, and open <http://127.0.0.1:8290>. A browser on the
host itself needs no password
([who has to sign in](docs/conventions/data/reachability-and-credentials.md#a-browser-on-this-computer-needs-no-login)).

---

## Step 4: Deploy the host as a service

**On Linux, run the host yourself.** Only macOS LaunchAgents are managed. Keep the Step 3 command
running under your own supervisor, such as a systemd unit or a container.

Hosts that run for good are deployed through `meiva-root`, the resident supervisor. The node
home needs the `deploy` section of `host.json` (Step 2) and the private `meiva.token` file
(mode `0600`).
On macOS run these from a Terminal inside the logged-in GUI session, from the checkout:

```bash
export MEIVA_NODE_HOME="$NODE_HOME"
.venv/bin/meiva root install --python "$PWD/.venv/bin/python"  # first install only
.venv/bin/meiva update --repo "$PWD" --ref HEAD                 # stage and activate HEAD
.venv/bin/meiva root install                                   # run the root from the release
.venv/bin/meiva root status
```

`meiva update` stages a release from the named commit (`HEAD` here), points `current` at it, starts the
Host services and waits for their health checks. If a check fails the Host stays where it
stopped and the command exits nonzero. The last `meiva root install` moves `meiva-root` off the
checkout's interpreter, so later updates also update the root.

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
│  <node-home>/host.json  ←──  Host config       │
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

### How to update

Run `meiva update --repo <checkout> --ref <sha>` (every Host: add `--all`) with a checkout that
contains the new commit. A failed update stays where it stopped, so repair it by hand; see
[the runbook](docs/conventions/runbook.md#updating-a-networked-cluster). Never `git pull` by hand
on a production checkout.

---

## Getting help

- Read the [full documentation](docs/conventions)
- File a [GitHub Issue](https://github.com/zhiyuan-zhang0206/Meiva/issues)
