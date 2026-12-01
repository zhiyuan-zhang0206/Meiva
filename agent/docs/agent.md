# Agent

## What it is

Overview of the Agent subsystem.

## Terminology (domain ubiquitous language)

> DDD ubiquitous language: the same word means the same thing in code / docs / PRs / conversations. These definitions
> are defined here as the authoritative terminology; check here before adding new terms.

- **Agent** — a durable conversation and execution identity. The hosted runner admits turns under
  its `agent_id` and drives either the Native graph or an external harness. An idle agent has no
  active hosted turn. A fork retains its own identity and execution ownership.

### Lifecycle verbs

See the [cross-process contract](../../base/docs/agents-contract.md).

- **spawn** creates the identity. An empty spawn stays idle until its first input arrives.
  A spawn with a prompt commits that input before dispatching its wake.
- **fork** creates an identity with inherited history and an inbox marker for the new lineage.
- **restart** replaces the runtime under the same identity at a turn boundary.
- **release** reclaims the runtime, shells, and schedules that opted into owner release.
  A subsequent input can wake the agent.
- **Historical inputs** — the inbox and timeline can still read stored heartbeat, terminate and
  resurrect rows. Stored legacy terminal status projects to idle on current read surfaces.

## Sub-concepts

- [Agent Runtime](agent-runtime/agent-runtime.md)
- [Cross Cutting](cross-cutting.md)
- [Db](../db/docs/db.md)
- [Env Vars](env-vars.md)
- [Infra](infra.md)
- [Runtime Ownership](../ownership/README.md)
- [Lifecycle](lifecycle.md)
- [Loop](loop.md)
- [Mcp Daemon](mcp-daemon.md)
- [Messages](../messages/docs/messages.md)
- [Observe](observe.md)
- [Process Lifecycle](process-lifecycle/process-lifecycle.md)
- [Startup](../startup/docs/startup.md)
- [State](state.md)
- [State Checkpoint Storage](state-checkpoint-storage.md)
- [Sessions](sessions.md)
- [Agent Graph](../graph/docs/graph.md)
- [Hooks](../hooks/docs/hooks.md)
