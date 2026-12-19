# Infrastructure

## What it is

The agent host's infrastructure is local to one machine and one host home. The
Agent Host process runs local agents and owns durable SQLite state
(`state/host.db` and one `state/agents/<uuid>/agent.db` per agent); launchd
runs the host, web unit and managed sidecars. There is no database server or
cache service to run.

## Core Responsibilities

- **Persistence**: the host registry, schedules, inbox and outbox in
  `state/host.db`; turns, checkpoints and per-agent state in each agent's
  `agent.db`.
- **MCP protocol**: the shared per-machine MCP daemon
  (`meiva/mcps/_daemon.py`) and the launchd sidecars for browser and computer
  use.
- **Host services**: the Agent Host
  (`services/agent_runner/agent_host/`) and the sidecars listed in
  `services/agent_runner/host_deploy/plist.py:SIDECAR_MODULES`.
- **Scheduling**: `HostScheduleEngine` runs node and agent schedules inside the
  host.
- **Observability**: local structured logs, including
  `<host home>/logs/host.jsonl`; see
  [Logging / diagnostics](../../docs/conventions/runbook.md#logging--diagnostics).

## Key Dependencies

- [Agent Turn Loop](loop.md) — the Agent Host owns local turns and per-agent storage
- [Language Model Provider Layer](../../base/lm/docs/lm/lm.md) — the LLM invocation chain and usage logging
- [Runbook](../../docs/conventions/runbook.md) — host deployment, launchd units and logs

## Entry Points

- `meiva/mcps/_daemon.py` — shared per-machine MCP daemon
- `services/agent_runner/agent_host/invocation/host_runtime/__main__.py` — Agent Host entry
- `services/agent_runner/host_deploy/plist.py` — launchd unit rendering and sidecar modules

## Notes

- The Agent Host is the only writer of its SQLite databases; see
  [Where Agent Host data lives](../../docs/conventions/data/host-state-placement.md).
- The macOS permissions helper is kept alive by its own launchd job; see
  [Permissions Helper — macOS Desktop Automation Daemon](../../services/docs/agent_runner_side/permissions-helper/permissions-helper.md).
