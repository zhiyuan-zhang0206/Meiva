# Meiva Multi-Harness Runtime

Meiva Multi-Harness Runtime (MMHR) runs one Host per machine. It owns the agent
registry, inbox, projected conversations, schedules, browser HTTP, external
MCP and peer RPC. It supervises Meiva Harness, Claude Code, Codex and
Antigravity sessions and projects their events into Host storage. All four
sessions use the Agent Runtime Protocol (ARP). Meiva Harness speaks ARP
natively over JSONL. External adapters translate their CLI traffic into the
same events and verify terminal evidence against provider records.

- [Host and sidecar services](docs/services/services.md)
- [Host SQLite schemas](storage/schemas/)
- [Meiva Harness](../meiva_harness/README.md)
- [Shared harness contracts](../base/api_contracts/harness/)
- [Shared conversation contracts](../base/api_contracts/conversation/) and [Host contracts](../base/api_contracts/host/)
- [Host Local API and Fleet](fleet/README.md)

For source development, `python -m meiva_meta_harness.deploy_tools.composition.host_runtime`
starts the Host, `python -m meiva_meta_harness.cli` starts the user CLI and
`python -m meiva_meta_harness.deploy_tools host preflight` has a release make and check the
definitions of its services from `host.json`; `meiva-root` runs it in staging, activation and every start.
The source installation contains both applications. The Host launches Meiva
Harness through the JSONL process boundary.

## Deployment

A Host runs the locked `meiva-meta-harness` and `meiva-sdk` wheels from a
release-local virtualenv under `$MEIVA_NODE_HOME/releases/<release>/.venv`.
Deployment stages the Git worktree for builds and installs the runtime at
its final path before switching `current`. The built-in Meiva Harness has
its own release selector, persistent state, and optional indexer unit.
See the [deployment runbook](../docs/conventions/runbook.md#updating-a-networked-cluster).
