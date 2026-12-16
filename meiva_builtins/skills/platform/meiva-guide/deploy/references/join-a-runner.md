# Join a runner

The runner join this reference described (a capability bundle issued on the
gateway, then a home initialization and first start on the runner) belonged to
the legacy PostgreSQL/Redis cluster lifecycle CLI, which was retired. Its verbs no
longer exist in `meiva`, so there is no runner join to perform; do not look for a
replacement verb.

A host now runs the agent host (a per-agent SQLite `agent.db`, `/api` on :8280),
deployed by the agent-host deployer from the repository root:

```bash
python -m scripts.host_ops.host_deploy --help
```

`host stage`, `host activate` and `host rollback` deploy one host; `adopt` adopts
a legacy layout and renders its LaunchAgents; `fleet` deploys across the hosts
named in the fleet deploy config (`~/.meiva/fleet-deploy.json` by default). Read
`scripts/host_ops/host_deploy/cli.py` for each subcommand's flags. Acquire the
checkout's dependencies as described in [the deployment guide](../SKILL.md)
first.
