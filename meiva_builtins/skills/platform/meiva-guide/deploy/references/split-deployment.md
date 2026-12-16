# Split deployment

A split cluster had a gateway that owned the application schema and its
PostgreSQL/Redis data plane, joined by one or more runners that fetched their
connection facts through authenticated bootstrap. The legacy cluster lifecycle
CLI's init and start verbs set it up. That CLI was retired, so there is no
gateway init, first start or runner join to perform.

## Deploying several hosts

Each host now runs the agent host (`services/agent_runner/agent_host/`, one
SQLite `agent.db` per agent, `/api` on port 8280) and is deployed by the
agent-host deployer (`python -m scripts.host_ops.host_deploy --help`). To roll
out across several hosts, use its `fleet` subcommand:

```bash
python -m scripts.host_ops.host_deploy fleet --dry-run
python -m scripts.host_ops.host_deploy fleet --targets <host-name>
```

`fleet` deploys the backend and the web UI to the hosts listed in its config
file (`--config`, default `~/.meiva/fleet-deploy.json`) at `--ref` (default
`origin/main`), over the peer transport or SSH (`--transport peer|ssh|auto`).
`--backend-only` or `--web-only` narrows it to one half. On a single host,
`python -m scripts.host_ops.host_deploy status` prints the current and
previous host and web releases and every staged release directory.

## Verify reachability

On macOS, `meiva firewall status` audits the host and diffs the allowlist
manifest against the Application Firewall, and `meiva firewall sync` applies the
manifest. A listener working on loopback is not proof it is reachable from
another host.
